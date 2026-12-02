#!/usr/bin/env python3
"""review_pack.py - build the single brief a review round is given.

Why: a review round cost the reviewer most of its time re-discovering what the
author already knew. It ran the suite, re-read whole files, and produced findings
whose "proof" the author then had to re-verify by hand. Measured 2026-12-02: one
round took 168-309 s for a diff of 138 KB, and a single diff exceeded
`antigravity_delegate.MAX_PROMPT_CHARS` (30 000) by 6.8x, so the raw diff could
not be sent at all.

This tool writes ONE brief that carries the evidence that already exists:

  * the staged diff, production and control files first, tests summarised
    separately -- the reviewer still SEES the test diff, but the production
    hunks are not buried under thousands of test lines;
  * the affected-test result, ruff and the security scan, captured once by the
    author instead of re-run by the reviewer;
  * an instruction to leave tool calling ON but use it only for call sites and
    one-line reproducers, so `proof: ran` stays honest.

Round 2 onward sends a delta: `--since <tree>` limits the diff to files that
changed after the previous round, and `--findings` carries the previous round's
findings so the reviewer confirms they are closed instead of starting over.

The receipt hash is NOT affected by this tool. `review_receipt.compute_change_set`
still hashes every staged file, tests included, because narrowing it would let a
gutted security test ride on a stale receipt.

Usage:
    python tools/review_pack.py --out brief.md
    python tools/review_pack.py --out brief.md --since HEAD --findings old.md
    python tools/review_pack.py --out brief.md --test-evidence tools/test_x.py
"""

from __future__ import annotations

import argparse
import subprocess  # noqa: S404 - fixed git/pytest argv, no shell
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# A prompt has to fit the transport; the wrapper refuses above this.
MAX_PROMPT_CHARS = 30_000
# Room for the contract text, the evidence table and the instructions.
FIXED_BUDGET = 8_000
# Control and production code: what a reviewer must read line by line.
PRODUCTION_PREFIXES = (
    "tools/",
    ".github/scripts/",
    ".kilo/hooks/",
    ".opencode/plugins/",
    ".claude/hooks/",
    ".gemini/antigravity/",
    ".agents/skills/",
    ".opencode/agents/",
    ".opencode/commands/",
    ".opencode/skills/",
    "AGENTS.md",
    ".harness.lock",
    "opencode.json",
    "kilo.jsonc",
)
TEST_PREFIXES = ("tools/test_",)


def _run(argv: list[str]) -> tuple[int, str]:
    """Run a command from the repo root; return (exit code, combined output)."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv from this module
            argv,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (OSError, ValueError) as exc:
        return 1, f"could not run {argv[0]}: {exc}"
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


def _git(*args: str) -> str:
    code, out = _run(["git", *args])
    return out if code == 0 else ""


def changed_files(since: str | None) -> list[str]:
    """Return the change set: staged files, or files changed since `since`."""
    if since:
        out = _git("diff", "--name-only", since)
    else:
        out = _git("diff", "--cached", "--name-only")
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


def diff_for(paths: list[str], since: str | None) -> str:
    """Return the unified diff for `paths`."""
    if not paths:
        return ""
    if since:
        return _git("diff", "--no-color", since, "--", *paths)
    return _git("diff", "--cached", "--no-color", "--", *paths)


def is_test(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in TEST_PREFIXES)


def is_production(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in PRODUCTION_PREFIXES)


def _truncate(text: str, budget: int) -> tuple[str, bool]:
    """Return (text, was_truncated) within `budget` characters."""
    if len(text) <= budget:
        return text, False
    keep = max(0, budget - 120)
    return text[:keep] + "\n... (truncated: read the file with a tool)\n", True


def build_brief(
    files: list[str],
    since: str | None,
    evidence: list[tuple[str, str, int, str]],
    findings_path: Path | None,
) -> str:
    """Assemble the brief, production diff first."""
    production = [f for f in files if is_production(f) and not is_test(f)]
    tests = [f for f in files if is_test(f)]
    other = [f for f in files if f not in production and f not in tests]

    parts: list[str] = []
    parts.append("# Review round\n")
    if since:
        parts.append(
            f"Round 2+: this is the delta since `{since}`. The findings from the "
            "previous round are at the end; confirm each one is closed and look "
            "for regressions the fix introduced.\n"
        )
    parts.append(
        f"Change set: {len(files)} file(s), {len(production)} production/control.\n"
    )

    parts.append("\n## Files\n")
    for name in production:
        parts.append(f"- PRODUCTION {name}\n")
    for name in tests:
        parts.append(f"- test (summarised) {name}\n")
    for name in other:
        parts.append(f"- other {name}\n")

    parts.append("\n## Evidence already gathered (do not re-run these)\n")
    for label, command, code, output in evidence:
        parts.append(f"\n### {label}\n")
        parts.append(f"command: {command}\n")
        parts.append(f"exit: {code}\n")
        tail, cut = _truncate(output.strip(), 1_500)
        parts.append("```\n" + tail + "\n```\n")
        if cut:
            parts.append("(output truncated)\n")

    budget = MAX_PROMPT_CHARS - FIXED_BUDGET - sum(len(p) for p in parts)
    production_diff = diff_for(production, since)
    body, was_cut = _truncate(production_diff, max(2_000, budget))
    parts.append("\n## Production diff\n\n```diff\n" + body + "\n```\n")
    if was_cut:
        parts.append(
            "\nThe diff was truncated to fit the transport limit. Read the full "
            "file with a tool before concluding anything about it.\n"
        )

    if tests:
        parts.append("\n## Test changes (summary only)\n")
        stat = _git(
            "diff", "--stat", *([since] if since else ["--cached"]), "--", *tests
        )
        parts.append("```\n" + stat.strip() + "\n```\n")
        parts.append(
            "The test diff is deliberately not inline. You may read it with a "
            "tool, and you SHOULD for any finding that claims a test is weak.\n"
        )

    parts.append(
        "\n## How to work\n"
        "1. Tool calling is ON. Use it for call sites, full files and one-line "
        "reproducers -- not to re-run the suite or the gates above.\n"
        "2. Every high and medium finding needs `proof: ran <command>`, run by "
        "you. A finding you cannot run is `low` or `read`, never `high`.\n"
        "3. Report in the format tools/review_check.py accepts:\n"
        "   `N. <high|medium|low> | <code|feature> | <title>` then one line\n"
        "   `proof: ran <command>`. Any other format is rejected outright.\n"
        "4. Do not modify anything except the findings file you are told to write.\n"
    )

    if findings_path is not None:
        text = findings_path.read_text(encoding="utf-8-sig")
        prev, _ = _truncate(text, 4_000)
        parts.append("\n## Previous round findings\n\n" + prev + "\n")

    return "".join(parts)


def gather_evidence(test_paths: list[str]) -> list[tuple[str, str, int, str]]:
    """Run the gates whose result a reviewer would otherwise recompute."""
    evidence: list[tuple[str, str, int, str]] = []
    if test_paths:
        argv = [sys.executable, "-m", "pytest", *test_paths, "-q"]
        code, out = _run(argv)
        evidence.append(("Affected tests", " ".join(argv[1:]), code, out))
    for label, argv in (
        ("Ruff", ["python", "-m", "ruff", "check", "."]),
        (
            "Security scan",
            ["python", ".github/scripts/security_scan.py", ".", "--strict"],
        ),
    ):
        code, out = _run(argv)
        evidence.append((label, " ".join(argv), code, out))
    return evidence


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build one evidence-fed review brief that fits the transport limit.",
    )
    parser.add_argument("--out", type=Path, required=True, help="Brief file to write.")
    parser.add_argument(
        "--since",
        default=None,
        metavar="REV",
        help="Send only the delta since REV (round 2 and later).",
    )
    parser.add_argument(
        "--findings",
        type=Path,
        default=None,
        help="Previous round's findings, to confirm each is closed.",
    )
    parser.add_argument(
        "--test-evidence",
        nargs="*",
        default=None,
        metavar="PATH",
        help="Test files to run for evidence. Default: tools/affected_tests.py --staged.",
    )
    parser.add_argument(
        "--no-evidence",
        action="store_true",
        help="Skip running the gates (the author already did).",
    )
    return parser


def affected_test_paths() -> list[str]:
    """Ask affected_tests.py which tests this change needs."""
    code, out = _run([sys.executable, "tools/affected_tests.py", "--staged"])
    if code != 0 or out.strip() == "FULL":
        return []
    return [
        line.strip() for line in out.splitlines() if line.strip().startswith("tools/")
    ]


def main() -> int:
    args = build_parser().parse_args()

    files = changed_files(args.since)
    if not files:
        print("[review_pack] no staged changes to review", file=sys.stderr)
        return 1

    test_paths = args.test_evidence
    if test_paths is None and not args.no_evidence:
        test_paths = affected_test_paths()
    evidence = [] if args.no_evidence else gather_evidence(test_paths or [])

    brief = build_brief(files, args.since, evidence, args.findings)
    if len(brief) > MAX_PROMPT_CHARS:
        print(
            f"[review_pack] brief is {len(brief)} chars, over the "
            f"{MAX_PROMPT_CHARS} transport limit; the diff was truncated but the "
            "evidence section is not. Re-run with --no-evidence.",
            file=sys.stderr,
        )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(brief, encoding="utf-8", newline="\n")
    print(
        f"[review_pack] wrote {args.out} ({len(brief)} chars, {len(files)} file(s))",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
