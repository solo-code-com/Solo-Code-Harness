#!/usr/bin/env python3
"""Closed-loop log miner for `.solocode/` operational telemetry.

Reads usage JSONL logs, routing decisions, and optional failure-ledger data
without modifying any source file. Computes run volume, latency (avg & p95),
token & cache hit ratios, estimated USD cost from `model-pricing.json`,
error/cascade hotspots, static context bloat, and concrete optimization
recommendations.

Stdlib-only (SPEC §4).

Usage:
    python tools/log_miner.py
    python tools/log_miner.py --json out.json
    python tools/log_miner.py --root /path/to/repo --json -
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

USAGE_FILES = (
    "opencode-usage.jsonl",
    "antigravity-usage.jsonl",
    "kilo-usage.jsonl",
    "model-api-usage.jsonl",
    "jev-decide-usage.jsonl",
    "codex-delegate-usage.jsonl",
)

_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[tT ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:[zZ]|[+-]\d{2}:?\d{2})?"
)
_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_QUOTED_STR_RE = re.compile(r'"[^"]{16,}"')


def est_tokens(chars: int) -> int:
    """Rough token estimate used for static context sizing (chars / 4)."""
    if chars <= 0:
        return 0
    return math.ceil(chars / 4)


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile for a non-empty list of floats (0..100)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = math.ceil((pct / 100.0) * len(ordered)) - 1
    idx = max(0, min(len(ordered) - 1, idx))
    return float(ordered[idx])


def _safe_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(0, int(value))


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    fval = float(value)
    if math.isnan(fval) or math.isinf(fval) or fval < 0:
        return None
    return fval


def normalize_error(raw: Any) -> str:
    """Fold volatile timestamps, UUIDs, addresses, and long strings into a signature."""
    text = str(raw or "").strip().splitlines()[0] if str(raw or "").strip() else ""
    if not text:
        return "unknown_error"
    text = _ISO_TS_RE.sub("<ts>", text)
    text = _UUID_RE.sub("<uuid>", text)
    text = _HEX_ADDR_RE.sub("<hex>", text)
    text = _QUOTED_STR_RE.sub('"<str>"', text)
    text = re.sub(r"\s+", " ", text)
    return text[:140]


def load_pricing(pricing_path: Path | None = None) -> dict[str, dict[str, float]]:
    """Load per-1M-token prices from `tools/config/model-pricing.json`.

    Returns `{model_id: {"input": float, "cached_input": float, "output": float}}`.
    Promo entries use their promo rates when present (falling back to standard).
    """
    path = pricing_path or (ROOT / "tools" / "config" / "model-pricing.json")
    try:
        if path.is_file():
            raw = path.read_text(encoding="utf-8")
        elif pricing_path is None:
            from tools import _common

            raw = _common.read_package_config("model-pricing.json")
        else:
            return {}
        payload = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    models = payload.get("models")
    if not isinstance(models, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for model_id, entry in models.items():
        if not isinstance(model_id, str) or not isinstance(entry, dict):
            continue
        inp = _safe_float(entry.get("input"))
        cinp = _safe_float(entry.get("cached_input"))
        outp = _safe_float(entry.get("output"))
        promo = entry.get("promo")
        std = entry.get("standard")
        if inp is None and isinstance(promo, dict):
            inp = _safe_float(promo.get("cloud_input"))
            if inp is None:
                inp = _safe_float(promo.get("input"))
        if cinp is None and isinstance(promo, dict):
            cinp = _safe_float(promo.get("cached_input"))
        if outp is None and isinstance(promo, dict):
            outp = _safe_float(promo.get("output"))
        if inp is None and isinstance(std, dict):
            inp = _safe_float(std.get("input"))
        if cinp is None and isinstance(std, dict):
            cinp = _safe_float(std.get("cached_input"))
        if outp is None and isinstance(std, dict):
            outp = _safe_float(std.get("output"))
        if inp is None and outp is None:
            continue
        out[model_id] = {
            "input": inp or 0.0,
            "cached_input": cinp if cinp is not None else (inp or 0.0),
            "output": outp or 0.0,
        }
    return out


def match_price(
    model: str, pricing: dict[str, dict[str, float]]
) -> dict[str, float] | None:
    """Resolve `provider/model` or bare `model` against the pricing map."""
    if not model:
        return None
    if model in pricing:
        return pricing[model]
    tail = model.rsplit("/", 1)[-1]
    if tail in pricing:
        return pricing[tail]
    for key, price in pricing.items():
        if key in model or tail == key:
            return price
    return None


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    cache_read_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    pricing: dict[str, dict[str, float]],
) -> float | None:
    """Estimate USD cost using per-1M-token rates, or None if model is unpriced."""
    price = match_price(model, pricing)
    if price is None:
        return None
    total_out = output_tokens + reasoning_tokens
    cost = (
        (input_tokens / 1_000_000.0) * price["input"]
        + (cache_read_tokens / 1_000_000.0) * price["cached_input"]
        + (total_out / 1_000_000.0) * price["output"]
    )
    return cost


def _extract_tokens(row: dict[str, Any]) -> tuple[int, int, int, int, int]:
    """Return (input, output, reasoning, cache_read, cache_write) from any log shape."""
    usage = row.get("usage")
    inp = out = reas = cread = cwrite = 0
    if isinstance(usage, dict):
        inp = _safe_int(usage.get("input") or usage.get("input_tokens"))
        out = _safe_int(usage.get("output") or usage.get("output_tokens"))
        reas = _safe_int(usage.get("reasoning") or usage.get("thinking_tokens"))
        cache = usage.get("cache")
        if isinstance(cache, dict):
            cread = _safe_int(cache.get("read"))
            cwrite = _safe_int(cache.get("write"))
        else:
            cread = _safe_int(
                usage.get("cache_read_tokens") or usage.get("cached_input_tokens")
            )
            cwrite = _safe_int(usage.get("cache_write_tokens"))
    else:
        inp = _safe_int(row.get("input_tokens") or row.get("prompt_tokens"))
        out = _safe_int(row.get("output_tokens") or row.get("completion_tokens"))
        reas = _safe_int(row.get("reasoning_tokens") or row.get("thinking_tokens"))
        cread = _safe_int(row.get("cache_read_tokens"))
        cwrite = _safe_int(row.get("cache_write_tokens"))
    return inp, out, reas, cread, cwrite


def _extract_error(row: dict[str, Any]) -> str | None:
    err = row.get("error")
    if err:
        return normalize_error(err)
    if row.get("ok") is False:
        return "ok=false"
    exit_code = row.get("exit")
    if (
        isinstance(exit_code, int)
        and not isinstance(exit_code, bool)
        and exit_code != 0
    ):
        return f"exit_code_{exit_code}"
    return None


def _is_cascade_event(row: dict[str, Any]) -> bool:
    phase = str(row.get("phase") or "").lower()
    arm = str(row.get("arm") or "").lower()
    err = str(row.get("error") or "").lower()
    return (
        "cascade" in phase
        or "fallback" in phase
        or "cascade" in arm
        or "fallback" in err
        or "rate limit" in err
        or "429" in err
    )


def _read_jsonl(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read valid JSON object rows from a JSONL file and count malformed rows."""
    rows: list[dict[str, Any]] = []
    malformed = 0
    if not path.is_file():
        return rows, malformed
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows, 1
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(obj, dict):
            malformed += 1
            continue
        rows.append(obj)
    return rows, malformed


def _engine_from_filename(name: str) -> str:
    if name.endswith("-usage.jsonl"):
        return name[: -len("-usage.jsonl")]
    return name.removesuffix(".jsonl")


def discover_usage_files(solocode_dir: Path) -> list[Path]:
    """Return known usage JSONL files plus any extra `*-usage.jsonl` in `.solocode/`."""
    seen: set[str] = set()
    files: list[Path] = []
    for name in USAGE_FILES:
        candidate = solocode_dir / name
        if candidate.is_file():
            files.append(candidate)
            seen.add(name)
    if solocode_dir.is_dir():
        for candidate in sorted(solocode_dir.glob("*-usage.jsonl")):
            if candidate.name not in seen and candidate.is_file():
                files.append(candidate)
                seen.add(candidate.name)
    return files


def audit_static_context(root: Path) -> dict[str, Any]:
    """Measure chars and estimated tokens of always-loaded context sources."""
    items: list[dict[str, Any]] = []

    def _add(label: str, chars: int, source: str) -> None:
        items.append(
            {
                "name": label,
                "source": source,
                "chars": chars,
                "est_tokens": est_tokens(chars),
            }
        )

    agents_md = root / "AGENTS.md"
    if agents_md.is_file():
        text = agents_md.read_text(encoding="utf-8", errors="replace")
        _add("AGENTS.md", len(text), "AGENTS.md")

    instr_dir = root / ".kilo" / "instruction"
    if instr_dir.is_dir():
        for path in sorted(instr_dir.glob("*.md")):
            text = path.read_text(encoding="utf-8", errors="replace")
            _add(path.name, len(text), path.relative_to(root).as_posix())

    try:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from tools import _delegate_core, context_pack

        _add(
            "STRICT_GUARDRAIL",
            len(_delegate_core.STRICT_GUARDRAIL),
            "tools/_delegate_core.py",
        )
        _add(
            "EVIDENCE_BOUNDARY",
            len(_delegate_core.EVIDENCE_BOUNDARY),
            "tools/_delegate_core.py",
        )
        sample_pack = context_pack.pack(
            branch="main",
            sha="0000000",
            targets=[
                {
                    "path": "tools/context_pack.py",
                    "lines": [1, 40],
                    "intent": "audit",
                }
            ],
        )
        rendered = context_pack.render_handoff(sample_pack)
        _add("context_pack.render_handoff", len(rendered), "tools/context_pack.py")
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return {
            "items": sorted(items, key=lambda item: item["chars"], reverse=True),
            "total_chars": sum(item["chars"] for item in items),
            "total_est_tokens": est_tokens(sum(item["chars"] for item in items)),
        }

    items.sort(key=lambda item: item["chars"], reverse=True)
    total_chars = sum(item["chars"] for item in items)
    return {
        "items": items,
        "total_chars": total_chars,
        "total_est_tokens": est_tokens(total_chars),
    }


def _read_failure_ledger_summary(root: Path) -> dict[str, Any] | None:
    """Optionally summarize failure_ledger if `.solocode/shared-state.db` exists."""
    db_path = root / ".solocode" / "shared-state.db"
    if not db_path.is_file():
        return None
    try:
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from tools import failure_ledger

        if hasattr(failure_ledger, "collect"):
            report = failure_ledger.collect(root)
            if isinstance(report, dict):
                return {
                    "total_failures": int(report.get("total_failures", 0) or 0),
                    "total_sessions": int(report.get("total_sessions", 0) or 0),
                }
    except Exception:  # noqa: BLE001 - failure ledger integration is optional
        return None
    return None


def _parse_iso_timestamp(value: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp into UTC datetime, or return None."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _installed_skills(root: Path) -> list[dict[str, Any]]:
    """Load installed skill ids and sizes from skill-index.json or .kilo/skill/."""
    skills: dict[str, dict[str, Any]] = {}
    index_path = root / ".kilo" / "skill-index.json"
    if index_path.is_file():
        try:
            data = json.loads(index_path.read_text(encoding="utf-8", errors="replace"))
            entries = data.get("skills", []) if isinstance(data, dict) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                sid = str(entry.get("id") or "").strip()
                if not sid:
                    continue
                skill_md = root / ".kilo" / "skill" / sid / "SKILL.md"
                if skill_md.is_file():
                    chars = len(skill_md.read_text(encoding="utf-8", errors="replace"))
                else:
                    chars = len(str(entry.get("description") or ""))
                skills[sid] = {
                    "id": sid,
                    "chars": chars,
                    "est_tokens": est_tokens(chars),
                }
        except (OSError, json.JSONDecodeError):
            pass

    if not skills:
        skill_dir = root / ".kilo" / "skill"
        if skill_dir.is_dir():
            for path in sorted(skill_dir.glob("*/SKILL.md")):
                sid = path.parent.name
                chars = len(path.read_text(encoding="utf-8", errors="replace"))
                skills[sid] = {
                    "id": sid,
                    "chars": chars,
                    "est_tokens": est_tokens(chars),
                }
    return [skills[k] for k in sorted(skills)]


def audit_skill_ablation(
    root: Path = ROOT,
    stale_days: int = 60,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Audit installed skill usage vs token size from local telemetry (read-only)."""
    import datetime as _dt

    installed = _installed_skills(root)
    known_ids = {s["id"] for s in installed}
    cutoff = (now or _dt.datetime.now(_dt.timezone.utc)) - _dt.timedelta(
        days=stale_days
    )

    counts: Counter[str] = Counter()
    last_seen: dict[str, _dt.datetime] = {}
    observed_runs = 0

    telemetry_files: list[Path] = []
    solocode_dir = root / ".solocode"
    if solocode_dir.is_dir():
        telemetry_files.extend(discover_usage_files(solocode_dir))
        route_log = solocode_dir / "route-decisions.jsonl"
        if route_log.is_file():
            telemetry_files.append(route_log)
    gov_log = root / ".kilo" / "logs" / "governance-events.jsonl"
    if gov_log.is_file():
        telemetry_files.append(gov_log)

    for path in telemetry_files:
        rows, _bad = _read_jsonl(path)
        for row in rows:
            observed_runs += 1
            ts = _parse_iso_timestamp(
                row.get("timestamp") or row.get("ts") or row.get("at")
            )
            if ts is not None and ts < cutoff:
                continue
            mentioned: set[str] = set()
            for key in ("skill", "skill_id"):
                val = row.get(key)
                if isinstance(val, str) and val in known_ids:
                    mentioned.add(val)
            for key in ("skills", "recommended_skills", "selected_skills"):
                vals = row.get(key)
                if isinstance(vals, list):
                    for v in vals:
                        if isinstance(v, str) and v in known_ids:
                            mentioned.add(v)
                        elif (
                            isinstance(v, dict) and str(v.get("id") or "") in known_ids
                        ):
                            mentioned.add(str(v["id"]))
            if not mentioned:
                blob = json.dumps(row, ensure_ascii=False)
                for sid in known_ids:
                    if sid in blob:
                        mentioned.add(sid)
            for sid in mentioned:
                counts[sid] += 1
                if ts is not None and (sid not in last_seen or ts > last_seen[sid]):
                    last_seen[sid] = ts

    active: list[dict[str, Any]] = []
    unused: list[dict[str, Any]] = []
    for item in installed:
        sid = item["id"]
        uses = counts.get(sid, 0)
        entry = {
            **item,
            "uses": uses,
            "last_seen": last_seen[sid].isoformat() if sid in last_seen else None,
        }
        if uses > 0:
            active.append(entry)
        else:
            unused.append(entry)

    heavy_unused = sorted(
        (u for u in unused if u["est_tokens"] >= 1000),
        key=lambda u: (-u["est_tokens"], u["id"]),
    )
    return {
        "stale_days": stale_days,
        "total_skills": len(installed),
        "observed_runs": observed_runs,
        "active": active,
        "unused": unused,
        "heavy_unused": heavy_unused,
    }


def _build_recommendations(report: dict[str, Any]) -> list[dict[str, str]]:
    """Produce data-backed optimization recommendations from the mined stats."""
    recs: list[dict[str, str]] = []
    ctx = report.get("static_context", {})
    items = ctx.get("items", [])
    if items:
        top = items[0]
        recs.append(
            {
                "category": "context_bloat",
                "target": str(top["name"]),
                "evidence": (
                    f"{top['chars']} chars (~{top['est_tokens']} tokens); "
                    f"total audited context is {ctx.get('total_chars', 0)} chars"
                ),
                "action": "Trim boilerplate or lazy-load sections not needed on every run.",
            }
        )
    for item in items:
        if (
            item["name"] in ("STRICT_GUARDRAIL", "context_pack.render_handoff")
            and item["chars"] >= 400
        ):
            recs.append(
                {
                    "category": "prompt_prefix",
                    "target": str(item["name"]),
                    "evidence": (
                        f"{item['chars']} chars (~{item['est_tokens']} tokens) injected per delegation"
                    ),
                    "action": "Compact repeated prose while preserving all constraints and paths.",
                }
            )

    by_model = report.get("by_model", {})
    for model, stats in sorted(
        by_model.items(), key=lambda kv: kv[1].get("errors", 0), reverse=True
    )[:3]:
        runs = stats.get("runs", 0)
        errors = stats.get("errors", 0)
        if runs >= 5 and errors > 0 and (errors / runs) >= 0.15:
            recs.append(
                {
                    "category": "routing_waste",
                    "target": model,
                    "evidence": f"{errors}/{runs} runs failed ({100.0 * errors / runs:.1f}%)",
                    "action": "Demote or add circuit-break before retrying this model in cascade.",
                }
            )

    tokens = report.get("tokens", {})
    ratio = tokens.get("cache_hit_ratio", 0.0)
    if tokens.get("input", 0) + tokens.get("cache_read", 0) >= 10_000 and ratio < 0.30:
        recs.append(
            {
                "category": "cache_efficiency",
                "target": "prompt_prefix",
                "evidence": f"cache_hit_ratio={ratio:.2%} across {report.get('total_runs', 0)} runs",
                "action": "Keep static system/guardrail prefixes stable and compact for higher KV cache hits.",
            }
        )

    ablation = report.get("skill_ablation", {})
    heavy_unused = ablation.get("heavy_unused", [])
    if ablation.get("observed_runs", 0) > 0 and heavy_unused:
        top_heavy = heavy_unused[0]
        recs.append(
            {
                "category": "skill-ablation",
                "target": str(top_heavy["id"]),
                "evidence": (
                    f"{len(heavy_unused)} heavy unused skill(s) (>=1000 est_tokens) over "
                    f"{ablation['observed_runs']} observed runs; top `{top_heavy['id']}` = "
                    f"{top_heavy['est_tokens']} est_tokens"
                ),
                "action": "Review heavy unused skills for pruning or lazy-loading (P7: never auto-delete).",
            }
        )
    return recs


def mine(root: Path = ROOT) -> dict[str, Any]:
    """Mine all operational logs under `root/.solocode/` and return a report dict."""
    solocode_dir = root / ".solocode"
    root_pricing = root / "tools" / "config" / "model-pricing.json"
    pricing = load_pricing(root_pricing if root_pricing.is_file() else None)

    total_runs = 0
    malformed_rows = 0
    total_errors = 0
    total_cascades = 0
    logged_cost_usd = 0.0
    estimated_cost_usd = 0.0
    unpriced_runs = 0

    all_latencies: list[float] = []
    prompt_chars_list: list[int] = []

    tot_in = tot_out = tot_reas = tot_cread = tot_cwrite = 0

    by_engine: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"runs": 0, "errors": 0, "cascades": 0, "latencies": []}
    )
    by_model: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "runs": 0,
            "errors": 0,
            "cascades": 0,
            "input": 0,
            "output": 0,
            "reasoning": 0,
            "cache_read": 0,
            "est_cost_usd": 0.0,
        }
    )
    by_agent: Counter[str] = Counter()
    error_sigs: Counter[str] = Counter()
    sources: dict[str, dict[str, int]] = {}

    for path in discover_usage_files(solocode_dir):
        engine = _engine_from_filename(path.name)
        rows, bad = _read_jsonl(path)
        malformed_rows += bad
        sources[path.name] = {"rows": len(rows), "malformed": bad}

        for row in rows:
            total_runs += 1
            model = str(row.get("model") or "unknown")
            agent = row.get("agent")
            if isinstance(agent, str) and agent.strip():
                by_agent[agent.strip()] += 1

            elapsed = _safe_float(row.get("elapsed_s"))
            if elapsed is None:
                elapsed = _safe_float(row.get("latency_s"))
            if elapsed is not None:
                all_latencies.append(elapsed)
                by_engine[engine]["latencies"].append(elapsed)

            pchars = _safe_int(row.get("prompt_chars") or row.get("state_chars"))
            if pchars > 0:
                prompt_chars_list.append(pchars)

            inp, out, reas, cread, cwrite = _extract_tokens(row)
            tot_in += inp
            tot_out += out
            tot_reas += reas
            tot_cread += cread
            tot_cwrite += cwrite

            mstat = by_model[model]
            mstat["runs"] += 1
            mstat["input"] += inp
            mstat["output"] += out
            mstat["reasoning"] += reas
            mstat["cache_read"] += cread

            estat = by_engine[engine]
            estat["runs"] += 1

            raw_cost = _safe_float(row.get("cost"))
            if raw_cost is not None:
                logged_cost_usd += raw_cost
            est = estimate_cost_usd(model, inp, cread, out, reas, pricing)
            if est is not None:
                estimated_cost_usd += est
                mstat["est_cost_usd"] += est
            elif (inp + out + reas + cread) > 0:
                unpriced_runs += 1

            err_sig = _extract_error(row)
            if err_sig is not None:
                total_errors += 1
                estat["errors"] += 1
                mstat["errors"] += 1
                error_sigs[err_sig] += 1

            if _is_cascade_event(row):
                total_cascades += 1
                estat["cascades"] += 1
                mstat["cascades"] += 1

    route_path = solocode_dir / "route-decisions.jsonl"
    route_rows, route_bad = _read_jsonl(route_path)
    malformed_rows += route_bad
    route_task_types: Counter[str] = Counter()
    route_models: Counter[str] = Counter()
    for row in route_rows:
        route_task_types[str(row.get("task_type") or "unknown")] += 1
        route_models[str(row.get("model") or "unknown")] += 1

    cache_denom = tot_in + tot_cread
    cache_hit_ratio = (tot_cread / cache_denom) if cache_denom > 0 else 0.0

    engine_summary: dict[str, dict[str, Any]] = {}
    for engine, stats in sorted(by_engine.items()):
        lats = stats["latencies"]
        engine_summary[engine] = {
            "runs": stats["runs"],
            "errors": stats["errors"],
            "error_rate": round(stats["errors"] / stats["runs"], 4)
            if stats["runs"]
            else 0.0,
            "cascades": stats["cascades"],
            "avg_s": round(sum(lats) / len(lats), 2) if lats else 0.0,
            "p95_s": round(percentile(lats, 95.0), 2) if lats else 0.0,
        }

    model_summary: dict[str, dict[str, Any]] = {}
    for model, stats in sorted(
        by_model.items(), key=lambda kv: kv[1]["runs"], reverse=True
    ):
        model_summary[model] = {
            "runs": stats["runs"],
            "errors": stats["errors"],
            "error_rate": round(stats["errors"] / stats["runs"], 4)
            if stats["runs"]
            else 0.0,
            "cascades": stats["cascades"],
            "input": stats["input"],
            "output": stats["output"],
            "reasoning": stats["reasoning"],
            "cache_read": stats["cache_read"],
            "est_cost_usd": round(stats["est_cost_usd"], 4),
        }

    report: dict[str, Any] = {
        "total_runs": total_runs,
        "malformed_rows": malformed_rows,
        "total_errors": total_errors,
        "error_rate": round(total_errors / total_runs, 4) if total_runs else 0.0,
        "total_cascades": total_cascades,
        "latency": {
            "avg_s": round(sum(all_latencies) / len(all_latencies), 2)
            if all_latencies
            else 0.0,
            "p95_s": round(percentile(all_latencies, 95.0), 2)
            if all_latencies
            else 0.0,
        },
        "prompt_chars": {
            "avg": round(sum(prompt_chars_list) / len(prompt_chars_list), 1)
            if prompt_chars_list
            else 0.0,
            "p95": round(percentile([float(x) for x in prompt_chars_list], 95.0), 1)
            if prompt_chars_list
            else 0.0,
        },
        "tokens": {
            "input": tot_in,
            "output": tot_out,
            "reasoning": tot_reas,
            "cache_read": tot_cread,
            "cache_write": tot_cwrite,
            "cache_hit_ratio": round(cache_hit_ratio, 4),
            "logged_cost_usd": round(logged_cost_usd, 4),
            "estimated_cost_usd": round(estimated_cost_usd, 4),
            "unpriced_runs": unpriced_runs,
        },
        "sources": sources,
        "by_engine": engine_summary,
        "by_model": model_summary,
        "by_agent": dict(by_agent.most_common(10)),
        "top_errors": [
            {"signature": sig, "count": cnt} for sig, cnt in error_sigs.most_common(10)
        ],
        "route_decisions": {
            "total": len(route_rows),
            "malformed": route_bad,
            "by_task_type": dict(route_task_types),
            "by_model": dict(route_models),
        },
        "failure_ledger": _read_failure_ledger_summary(root),
        "static_context": audit_static_context(root),
        "skill_ablation": audit_skill_ablation(root),
    }
    report["recommendations"] = _build_recommendations(report)
    return report


def format_markdown(report: dict[str, Any]) -> str:
    """Render a compact Markdown summary of a mined report."""
    tok = report["tokens"]
    lat = report["latency"]
    lines = [
        "# Log Miner Report",
        "",
        f"- **Total runs:** {report['total_runs']} (malformed rows skipped: {report['malformed_rows']})",
        f"- **Errors:** {report['total_errors']} ({report['error_rate']:.1%}) | **Cascade/fallback signals:** {report['total_cascades']}",
        f"- **Latency:** avg `{lat['avg_s']}s`, p95 `{lat['p95_s']}s`",
        f"- **Prompt chars:** avg `{report['prompt_chars']['avg']}`, p95 `{report['prompt_chars']['p95']}`",
        f"- **Tokens:** in={tok['input']:,}, out={tok['output']:,}, reasoning={tok['reasoning']:,}, cache_read={tok['cache_read']:,}",
        f"- **Cache hit ratio:** {tok['cache_hit_ratio']:.2%} | **Est. cost (priced models):** `${tok['estimated_cost_usd']:.4f}` | **Logged cost:** `${tok['logged_cost_usd']:.4f}`",
        "",
        "## By Engine",
        "",
        "| Engine | Runs | Errors | Error% | Cascades | Avg s | P95 s |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for engine, stats in report["by_engine"].items():
        lines.append(
            f"| {engine} | {stats['runs']} | {stats['errors']} | "
            f"{stats['error_rate']:.1%} | {stats['cascades']} | "
            f"{stats['avg_s']} | {stats['p95_s']} |"
        )
    if report["top_errors"]:
        lines.extend(
            ["", "## Top Error Signatures", "", "| Count | Signature |", "|---:|---|"]
        )
        for entry in report["top_errors"][:10]:
            sig = str(entry["signature"]).replace("|", "\\|")
            lines.append(f"| {entry['count']} | `{sig}` |")

    ctx_items = report.get("static_context", {}).get("items", [])
    if ctx_items:
        lines.extend(
            [
                "",
                "## Static Context Audit",
                "",
                "| Name | Chars | Est. Tokens |",
                "|---|---:|---:|",
            ]
        )
        for item in ctx_items[:10]:
            lines.append(
                f"| `{item['name']}` | {item['chars']} | {item['est_tokens']} |"
            )

    heavy_unused = report.get("skill_ablation", {}).get("heavy_unused", [])
    if heavy_unused:
        lines.extend(
            [
                "",
                "## Skill Ablation",
                "",
                "| Skill | Chars | Est. Tokens | Uses |",
                "|---|---:|---:|---:|",
            ]
        )
        for item in heavy_unused[:10]:
            lines.append(
                f"| `{item['id']}` | {item['chars']} | {item['est_tokens']} | {item['uses']} |"
            )

    recs = report.get("recommendations", [])
    if recs:
        lines.extend(["", "## Recommendations", ""])
        for rec in recs:
            lines.append(
                f"- **[{rec['category']}]** `{rec['target']}`: {rec['evidence']} — {rec['action']}"
            )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mine .solocode/ logs for token, cache, latency, and routing insights."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Repository root containing .solocode/ (default: current repo).",
    )
    parser.add_argument(
        "--json",
        dest="json_out",
        default=None,
        help="Write JSON report to this path, or '-' to print JSON to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = mine(args.root)
    if args.json_out == "-":
        print(json.dumps(report, indent=2))
        return 0
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    print(format_markdown(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
