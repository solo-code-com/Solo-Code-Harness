#!/usr/bin/env python3
"""evolve_loop.py — self-healing telemetry-to-quarantine proposal loop.

Reads operational telemetry via `log_miner.mine(root)` and `.solocode/TASK_FAILURE_REPORT.md`
to detect recurring failure signatures (`>= min_count`), drafts quarantined skill
proposals via `skill_proposal.propose()`, and posts high-severity/conflict cases
to `mailbox`.

Stdlib-only (P2). Never calls `promote()` and never touches `.kilo/` or `PRINCIPLES.md` (P7).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import log_miner, mailbox, skill_proposal  # noqa: E402


def _default_root() -> Path:
    return ROOT if ROOT.is_dir() else Path.cwd()


def _default_canary(root: Path) -> list[str]:
    behavioral = Path(root) / "tools" / "run_behavioral_eval.py"
    if behavioral.is_file():
        return [sys.executable, str(behavioral), "--strict"]
    decision = Path(root) / "tools" / "decision_check.py"
    if decision.is_file():
        return [sys.executable, str(decision), "check", str(root)]
    return [sys.executable, "-c", "import sys; sys.exit(0)"]


def _scan_failure_report(root: Path) -> Counter[str]:
    counts: Counter[str] = Counter()
    report = Path(root) / ".solocode" / "TASK_FAILURE_REPORT.md"
    if not report.is_file():
        return counts
    try:
        text = report.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return counts
    for raw in text.splitlines():
        line = raw.strip().lstrip("-* ").strip()
        if not line or line.startswith("#"):
            continue
        low = line.lower()
        if "circuit_breaker.py reset" in low or low.startswith(
            ("`python ", "python tools/")
        ):
            continue
        if any(
            tok in low for tok in ("error", "fail", "exception", "timeout", "blocked")
        ):
            normalized = re.sub(r"\s+", " ", line)[:120]
            counts[normalized] += 1
    return counts


def scan_recurring_failures(root: Path, min_count: int = 3) -> list[dict[str, Any]]:
    """Return recurring failure signatures with count >= min_count (read-only)."""
    if min_count < 1:
        raise ValueError("min_count must be >= 1")
    merged: Counter[str] = Counter()
    sources: dict[str, str] = {}

    try:
        mined = log_miner.mine(Path(root))
        for entry in mined.get("top_errors", []):
            sig = str(entry.get("signature") or "").strip()
            cnt = int(entry.get("count") or 0)
            if sig and cnt > 0:
                merged[sig] += cnt
                sources[sig] = "log_miner"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"[evolve] log_miner warning: {exc}", file=sys.stderr)

    for sig, cnt in _scan_failure_report(Path(root)).items():
        merged[sig] += cnt
        sources.setdefault(sig, "TASK_FAILURE_REPORT.md")

    recurring = [
        {
            "signature": sig,
            "slug": skill_proposal.new_slug(f"avoid-{sig}"),
            "count": cnt,
            "source": sources.get(sig, "telemetry"),
        }
        for sig, cnt in merged.items()
        if cnt >= min_count
    ]
    recurring.sort(key=lambda item: (-item["count"], item["signature"]))
    return recurring


def _render_draft_skill(slug: str, signature: str, count: int, source: str) -> str:
    return (
        f"---\n"
        f"name: {slug}\n"
        f"description: Guard against recurring failure '{signature[:80]}' (observed {count}x).\n"
        f"---\n\n"
        f"# Guard: {slug}\n\n"
        f"## Failure Mode\n\n"
        f"Observed {count} time(s) in `{source}`:\n\n"
        f"`{signature}`\n\n"
        f"## Prevention Checklist\n\n"
        f"- [ ] Verify inputs and preconditions before executing the failing step.\n"
        f"- [ ] Run targeted tests and `decision_check` before marking done.\n"
    )


def draft_proposals(
    root: Path,
    min_count: int = 3,
    dry_run: bool = False,
    canary: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Draft quarantined skill proposals for recurring failures (never auto-promotes)."""
    root = Path(root)
    recurring = scan_recurring_failures(root, min_count=min_count)
    proposals_dir = root / ".solocode" / "skill-proposals"

    created: list[dict[str, Any]] = []
    skipped: list[str] = []
    mailbox_posts: list[str] = []
    canary_cmd = list(canary) if canary is not None else _default_canary(root)

    for item in recurring:
        slug = item["slug"]
        if (proposals_dir / slug).exists():
            skipped.append(slug)
            continue
        skill_text = _render_draft_skill(
            slug, item["signature"], item["count"], item["source"]
        )
        if dry_run:
            created.append({"slug": slug, "count": item["count"], "dry_run": True})
            continue

        manifest = skill_proposal.propose(
            root,
            slug=slug,
            skill_text=skill_text,
            canary=canary_cmd,
            rationale=f"Recurring failure ({item['count']}x in {item['source']}): {item['signature']}",
            evidence=f"{item['source']}: {item['count']} occurrences",
        )
        created.append(
            {
                "slug": slug,
                "count": item["count"],
                "canary_passed": bool((manifest.get("last_run") or {}).get("ok")),
                "dry_run": False,
            }
        )

        # Severe or principle-related failures also escalate to the Needs-Input Mailbox
        if item["count"] >= min_count * 2 or "principle" in item["signature"].lower():
            mb = mailbox.post_item(
                root,
                question=f"Review quarantined proposal '{slug}' for recurring failure ({item['count']}x)?",
                options=[
                    f"Promote '{slug}' after human review",
                    f"Keep '{slug}' quarantined / revise",
                ],
                evidence=f"{item['source']}: {item['signature']} ({item['count']}x)",
                task_key=f"evolve-{slug}",
            )
            mailbox_posts.append(mb["id"])

    return {
        "min_count": min_count,
        "dry_run": dry_run,
        "recurring_count": len(recurring),
        "created": created,
        "skipped": skipped,
        "mailbox_posts": mailbox_posts,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for evolve_loop."""
    ap = argparse.ArgumentParser(
        prog="evolve",
        description="Scan recurring failures and draft quarantined skill proposals (P7).",
    )
    ap.add_argument("--root", type=Path, default=_default_root())
    ap.add_argument("--min-count", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for evolve_loop."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        result = draft_proposals(
            args.root, min_count=args.min_count, dry_run=args.dry_run
        )
    except (ValueError, skill_proposal.ProposalError) as exc:
        print(f"[evolve] {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(
            f"evolve: recurring={result['recurring_count']}, "
            f"created={len(result['created'])}, skipped={len(result['skipped'])}, "
            f"mailbox={len(result['mailbox_posts'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
