#!/usr/bin/env python3
"""Usage meter over .solocode/*-usage.jsonl: runs, tokens, cache hit, cost.

Reads every ``.solocode/*-usage.jsonl`` row written by the delegation workers
(OpenCode, Kilo, Antigravity, model-api, jev-decide), folds each row into one
run, and returns a summary dict with per-worker breakdowns. A ``phase: start``
row is skipped so a start+finish pair counts as one run, and cost comes from a
row's explicit ``cost`` or, failing that, from ``tools/config/model-pricing.json``
against the row's model. A model the table does not price contributes ``None``,
never a guess.

The summary is importable (``from tools import meter``) so ``tools/gui_server.py``
can serve it next phase. The CLI prints either a one-line context tag for the
session state block or the full summary.

Usage:
    python tools/meter.py --tag
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
USAGE_GLOB = "*-usage.jsonl"
HUMAN_UNITS = "USD"


_DEFAULT_PRICING_PATH = ROOT / "tools" / "config" / "model-pricing.json"


def load_pricing(
    path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the pricing table's ``models`` mapping, or {} when unusable.

    A missing or unreadable file and any malformed JSON are all treated the
    same: no price is known, so no cost is estimated from them. When `path` is
    omitted, reads from disk first and falls back to the zipapp archive config.
    """
    target = _DEFAULT_PRICING_PATH if path is None else Path(path)
    try:
        if target.is_file():
            raw = target.read_text(encoding="utf-8")
        elif path is None:
            from tools import _common

            raw = _common.read_package_config("model-pricing.json")
        else:
            return {}
        payload = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    models = payload.get("models") if isinstance(payload, dict) else None
    return models if isinstance(models, dict) else {}


def _as_tokens(value: Any) -> int:
    """Coerce a token count to int; anything non-numeric counts as 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (ValueError, OverflowError):
            return 0
    return 0


def _row_tokens(row: dict[str, Any]) -> tuple[int, int, int, int]:
    """Derive (input, output, cached, total) tokens from any known row shape."""
    usage = row.get("usage")
    if isinstance(usage, dict):
        input_tokens = _as_tokens(usage.get("input") or usage.get("input_tokens"))
        output_tokens = _as_tokens(usage.get("output") or usage.get("output_tokens"))
        reasoning = _as_tokens(usage.get("reasoning") or usage.get("thinking_tokens"))
        cache = usage.get("cache")
        if isinstance(cache, dict):
            cached_tokens = _as_tokens(cache.get("read"))
        else:
            cached_tokens = _as_tokens(
                usage.get("cache_read_tokens") or usage.get("cached_tokens")
            )
        # Providers disagree on whether their own total includes cache reads, so the
        # meter sums its counters; a total below cached_tokens made the tag contradict itself.
        total_tokens = input_tokens + output_tokens + reasoning + cached_tokens
        return input_tokens, output_tokens, cached_tokens, total_tokens

    input_tokens = _as_tokens(row.get("prompt_tokens") or row.get("input_tokens"))
    output_tokens = _as_tokens(row.get("completion_tokens") or row.get("output_tokens"))
    cached_tokens = _as_tokens(row.get("cached_tokens"))
    total_tokens = input_tokens + output_tokens + cached_tokens
    return input_tokens, output_tokens, cached_tokens, total_tokens


def _is_number(value: Any) -> bool:
    """True for a real rate: an int or float, but never a bool."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _resolve_rates(
    entry: dict[str, Any], row: dict[str, Any]
) -> tuple[float, float, float] | None:
    """Resolve (input, cached_input, output) rates, supporting flat or promo/standard entries."""
    input_rate = entry.get("input")
    cached_rate = entry.get("cached_input")
    output_rate = entry.get("output")
    if all(_is_number(rate) for rate in (input_rate, cached_rate, output_rate)):
        return float(input_rate), float(cached_rate), float(output_rate)

    promo = entry.get("promo")
    standard = entry.get("standard")
    if not isinstance(promo, dict) and not isinstance(standard, dict):
        return None

    ts = _parse_ts(row.get("timestamp") or row.get("ts") or row.get("at"))
    row_date = (ts or datetime.now(timezone.utc)).date()

    use_standard = False
    if isinstance(standard, dict):
        eff_raw = standard.get("effective_from")
        if isinstance(eff_raw, str):
            try:
                if row_date >= datetime.fromisoformat(eff_raw).date():
                    use_standard = True
            except ValueError:
                pass
    if not use_standard and isinstance(entry.get("promo_until"), str):
        try:
            if row_date > datetime.fromisoformat(entry["promo_until"]).date():
                use_standard = True
        except ValueError:
            pass

    tier = standard if (use_standard and isinstance(standard, dict)) else promo
    if not isinstance(tier, dict):
        return None
    t_in = (
        tier.get("input") if _is_number(tier.get("input")) else tier.get("cloud_input")
    )
    t_cached = tier.get("cached_input")
    t_out = tier.get("output")
    if not all(_is_number(rate) for rate in (t_in, t_cached, t_out)):
        return None
    return float(t_in), float(t_cached), float(t_out)


def _row_cost(
    row: dict[str, Any],
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    pricing: dict[str, dict[str, Any]],
) -> float | None:
    """Return the row's cost, or None when the row cannot be priced."""
    cost = row.get("cost")
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        return float(cost)

    model = row.get("model")
    if not isinstance(model, str) or not model:
        return None
    if not (input_tokens or output_tokens or cached_tokens):
        return None
    entry = pricing.get(model.rsplit("/", 1)[-1])
    if not isinstance(entry, dict):
        return None
    rates = _resolve_rates(entry, row)
    if rates is None:
        return None
    input_rate, cached_rate, output_rate = rates

    # Input and cached are disjoint counters, so each is billed at its own rate.
    return (
        input_tokens * input_rate
        + cached_tokens * cached_rate
        + output_tokens * output_rate
    ) / 1_000_000


def _parse_ts(value: Any) -> datetime | None:
    """Parse an ISO timestamp to an aware datetime, or None when unparsable."""
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _worker_name(path: Path) -> str:
    """Derive a worker name from its usage file name (opencode-usage -> opencode)."""
    suffix = "-usage.jsonl"
    return path.name[: -len(suffix)] if path.name.endswith(suffix) else path.stem


def _read_rows(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file, dropping blank lines and anything that is not a dict."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _count_verified_tasks(solocode: Path, cutoff: datetime | None) -> int:
    """Count VERIFIED task receipts in the window; 0 when the directory is absent.

    A torn receipt, a non-object JSON document and an unparsable created_at are
    skipped, never fatal: the meter must still answer when one write was lost.
    """
    directory = solocode / "task-receipts"
    if not directory.is_dir():
        return 0

    count = 0
    for path in sorted(directory.glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("status") != "VERIFIED":
            continue
        if cutoff is not None:
            created = _parse_ts(row.get("created_at"))
            if created is None or created < cutoff:
                continue
        count += 1
    return count


def _zero_bucket() -> dict[str, Any]:
    """A fresh per-worker accumulator."""
    return {
        "runs": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
    }


def _empty_summary(window_hours: float) -> dict[str, Any]:
    """The summary shape with every counter at zero."""
    summary = {"window_hours": window_hours, **_zero_bucket()}
    summary["cache_hit_pct"] = 0.0
    summary["verified_tasks"] = 0
    summary["cost_per_success_usd"] = None
    summary["by_worker"] = {}
    return summary


def summarize_usage(root: Path = ROOT, *, window_hours: float = 24.0) -> dict[str, Any]:
    """Aggregate .solocode/*-usage.jsonl under ``root`` into one summary.

    ``window_hours`` <= 0 means every row ever written; otherwise rows older
    than that window are skipped. Rows with an unparsable or missing ``ts``,
    and ``phase: start`` rows, never count.
    """
    solocode = Path(root) / ".solocode"
    if not solocode.is_dir():
        return _empty_summary(window_hours)

    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=window_hours)
        if window_hours > 0
        else None
    )
    pricing = load_pricing()
    verified_tasks = _count_verified_tasks(solocode, cutoff)

    runs = 0
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    total_tokens = 0
    cost_usd = 0.0
    by_worker: dict[str, dict[str, Any]] = {}

    for path in sorted(solocode.glob(USAGE_GLOB)):
        worker = _worker_name(path)
        for row in _read_rows(path):
            if row.get("phase") == "start":
                continue
            parsed_ts = _parse_ts(row.get("ts"))
            if parsed_ts is None:
                continue
            if cutoff is not None and parsed_ts < cutoff:
                continue

            row_input, row_output, row_cached, row_total = _row_tokens(row)
            cost = _row_cost(row, row_input, row_output, row_cached, pricing)

            bucket = by_worker.get(worker)
            if bucket is None:
                bucket = _zero_bucket()
                by_worker[worker] = bucket

            runs += 1
            input_tokens += row_input
            output_tokens += row_output
            cached_tokens += row_cached
            total_tokens += row_total
            bucket["runs"] += 1
            bucket["input_tokens"] += row_input
            bucket["output_tokens"] += row_output
            bucket["cached_tokens"] += row_cached
            bucket["total_tokens"] += row_total
            if cost is not None:
                cost_usd += cost
                bucket["cost_usd"] += cost

    for bucket in by_worker.values():
        bucket["cost_usd"] = round(bucket["cost_usd"], 6)

    return {
        "window_hours": window_hours,
        "runs": runs,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "total_tokens": total_tokens,
        # Cache reads are reported separately from input, so the denominator is
        # the full prompt; a subset-style cached/input ratio can exceed 100 percent.
        "cache_hit_pct": round(cached_tokens / (input_tokens + cached_tokens) * 100, 1)
        if input_tokens + cached_tokens > 0
        else 0.0,
        "cost_usd": round(cost_usd, 6),
        "verified_tasks": verified_tasks,
        "cost_per_success_usd": (
            round(cost_usd / verified_tasks, 6) if verified_tasks > 0 else None
        ),
        "by_worker": by_worker,
    }


def _window_label(window_hours: Any) -> str:
    """Format a window as ``all`` or a number with an h suffix (24 -> 24h)."""
    if not isinstance(window_hours, int | float) or window_hours <= 0:
        return "all"
    return f"{window_hours:g}h"


def format_meter_tag(summary: dict[str, Any]) -> str:
    """Render the one-line context tag for the session state block."""
    return (
        f'<harness meter window="{_window_label(summary.get("window_hours", 0.0))}"'
        f' runs="{summary.get("runs", 0)}"'
        f' tokens="{summary.get("total_tokens", 0)}"'
        f' cache="{summary.get("cache_hit_pct", 0.0):.1f}%"'
        f' cost="${summary.get("cost_usd", 0.0):.4f}" />'
    )


def _human_lines(summary: dict[str, Any]) -> list[str]:
    """Render the default CLI view: one line per field, then one per worker."""
    lines = [
        f"window: {_window_label(summary.get('window_hours', 0.0))}",
        f"runs: {summary.get('runs', 0)}",
        f"input_tokens: {summary.get('input_tokens', 0)}",
        f"output_tokens: {summary.get('output_tokens', 0)}",
        f"cached_tokens: {summary.get('cached_tokens', 0)}",
        f"total_tokens: {summary.get('total_tokens', 0)}",
        f"cache_hit_pct: {summary.get('cache_hit_pct', 0.0):.1f}",
        f"cost: {summary.get('cost_usd', 0.0):.6f} {HUMAN_UNITS}",
        f"verified_tasks: {summary.get('verified_tasks', 0)}",
    ]
    cost_per_success = summary.get("cost_per_success_usd")
    lines.append(
        "cost_per_success: n/a"
        if cost_per_success is None
        else f"cost_per_success: {cost_per_success:.6f} {HUMAN_UNITS}"
    )
    for worker, bucket in sorted((summary.get("by_worker") or {}).items()):
        lines.append(
            f"{worker}: runs={bucket.get('runs', 0)}"
            f" tokens={bucket.get('total_tokens', 0)}"
            f" cost={bucket.get('cost_usd', 0.0):.6f} {HUMAN_UNITS}"
        )
    return lines


def _emit(text: str) -> None:
    """Write one line to stdout."""
    sys.stdout.write(text + "\n")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: print the summary, its JSON form, or its tag."""
    parser = argparse.ArgumentParser(
        description="Aggregate .solocode/*-usage.jsonl into runs, tokens and cost."
    )
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="tree holding .solocode/"
    )
    parser.add_argument(
        "--window-hours",
        type=float,
        default=24.0,
        help="lookback window in hours; 0 or less means all rows",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print the summary as JSON")
    output.add_argument(
        "--tag", action="store_true", help="print the one-line context tag"
    )
    args = parser.parse_args(argv)

    summary = summarize_usage(args.root, window_hours=args.window_hours)
    if args.json:
        _emit(json.dumps(summary, ensure_ascii=False))
    elif args.tag:
        _emit(format_meter_tag(summary))
    else:
        for line in _human_lines(summary):
            _emit(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
