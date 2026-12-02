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

`--single-shot` writes a reviewer PROMPT instead of the brief: no tools, so the
production diff must be complete (split by file across parts, never truncated).
`--since REV` limits the single-shot prompt to the delta as well, the same way it
limits the brief.
`--check-verdict` rejects an answer that verified nothing -- an all-UNVERIFIED
table is the failure mode of a tool-less reviewer given a partial diff.

This tool does not decide what a review covers. `review_receipt.compute_change_set`
hashes production/control code only, and pins the guard files through `guard_hash`
and every test file through `tests_meta`, so a gutted security test still
invalidates the receipt even though test files are outside the code hash.

Usage:
    python tools/review_pack.py --out brief.md
    python tools/review_pack.py --out brief.md --since HEAD --findings old.md
    python tools/review_pack.py --out brief.md --test-evidence tools/test_x.py
    python tools/review_pack.py --out brief.md --single-shot
    python tools/review_pack.py --check-verdict answer.md
"""

from __future__ import annotations

import argparse
import re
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

# Reviewer answers follow tools/review_pack.py's fixed contract, so both the
# parsers and the writers here pin the same tokens.
_VERDICT_LINE = re.compile(r"^\s*VERDICT:\s*(PASS|FAIL)\b", re.IGNORECASE)
_HIGH_LINE = re.compile(r"High:\s*(\d+)", re.IGNORECASE)
_MEDIUM_LINE = re.compile(r"Medium:\s*(\d+)", re.IGNORECASE)
_TABLE_SEPARATOR = re.compile(r"^[-: ]+$")

SINGLE_SHOT_DISCIPLINE = (
    "You have NO tools. Do not run commands, read files or browse. Every fact must\n"
    "come from this prompt. A claim this text cannot settle is UNVERIFIED: say so\n"
    "instead of guessing, and never invent a command, file or line number.\n"
)

SINGLE_SHOT_CONTRACT = (
    "## Output contract (fixed shape; anything else is rejected)\n"
    "\n"
    "Part A - one markdown table with exactly these four columns:\n"
    "\n"
    "| # | Claim | Verdict | Evidence |\n"
    "\n"
    "   Verdict is UNVERIFIED, HIGH, MEDIUM, PASS or FAIL. UNVERIFIED means this\n"
    "   prompt does not let you check the claim. Evidence names the section and the\n"
    "   line you relied on.\n"
    "   Then exactly one line: VERDICT: PASS or VERDICT: FAIL\n"
    "   Then exactly one line: High: N / Medium: M\n"
    "\n"
    "Part B - then, and this is mandatory, one entry per high or medium finding\n"
    "from Part A, in exactly this shape, because a tool reads it and rejects\n"
    "anything else:\n"
    "\n"
    "<number>. <high|medium> | <code|feature> | <what is wrong, one line>\n"
    "  proof: ran <the command you ran that shows it>\n"
    "\n"
    "   Use `code` for a defect in the change and `feature` for a missing\n"
    "   behaviour. The proof line must start with `ran` and name a command for a\n"
    "   high or medium finding. If you found nothing at high or medium severity,\n"
    "   write this single line instead of any Part B entry:\n"
    "\n"
    "No findings.\n"
)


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


def _single_shot_header(
    index: int,
    total: int,
    files: list[str],
    production: list[str],
    tests: list[str],
    other: list[str],
) -> str:
    """Header shared by every part; only the part counter changes."""
    lines = [
        "# Single-shot review -- answer from this text only\n\n",
        SINGLE_SHOT_DISCIPLINE,
        "\n",
        f"Change set: {len(files)} file(s), {len(production)} production/control.\n",
        f"Prompt part {index} of {total}.\n",
        "\n## Files in the change set\n",
    ]
    for name in production:
        lines.append(f"- PRODUCTION {name}\n")
    for name in tests:
        lines.append(f"- test (summarised) {name}\n")
    for name in other:
        lines.append(f"- other {name}\n")
    lines.append(
        "\nOnly the production files whose diff appears below are in this part; the\n"
        "rest are in the other parts.\n"
    )
    return "".join(lines)


def _single_shot_evidence(
    evidence: list[tuple[str, str, int, str]],
) -> str:
    lines = [
        "## Evidence already gathered (checked by the author; you cannot re-run it)\n"
    ]
    for label, command, code, output in evidence:
        lines.append(f"\n### {label}\ncommand: {command}\nexit: {code}\n")
        lines.append("```\n" + output.strip() + "\n```\n")
    return "".join(lines)


def _single_shot_tests(tests: list[str], since: str | None) -> str:
    if not tests:
        return ""
    stat = _git("diff", "--stat", *([since] if since else ["--cached"]), "--", *tests)
    return (
        "\n## Test changes (summarised, not inlined)\n\n```\n"
        + stat.strip()
        + "\n```\n"
        + "The test diff is not in this prompt. A claim the summary does not settle "
        "is UNVERIFIED.\n"
    )


def _single_shot_findings(findings_path: Path | None) -> str:
    if findings_path is None:
        return ""
    text = findings_path.read_text(encoding="utf-8-sig")
    previous, _ = _truncate(text, 4_000)
    return "\n## Previous round findings\n\n" + previous + "\n"


def build_single_shot(
    files: list[str],
    evidence: list[tuple[str, str, int, str]],
    findings: Path | None,
    max_chars: int,
    since: str | None = None,
) -> list[str]:
    """Return one self-contained prompt per part; no diff is ever truncated.

    A tool-less reviewer cannot re-read a file, so a truncated production diff
    would leave it with nothing to verify against -- the measured failure mode is
    a FAIL verdict built from four UNVERIFIED findings. A prompt therefore ships
    each production file's complete diff: when the diffs do not fit the budget,
    they are split BY FILE into parts that each repeat the header, the evidence
    and the output contract. One file's diff bigger than the budget becomes its
    own part rather than being cut.
    """
    if not evidence or not any(str(row[3]).strip() for row in evidence):
        raise ValueError(
            "single-shot review needs evidence: a tool-less reviewer can verify "
            "nothing without it (do not pass --no-evidence)"
        )

    production = [f for f in files if is_production(f) and not is_test(f)]
    tests = [f for f in files if is_test(f)]
    other = [f for f in files if f not in production and f not in tests]

    entries = [(name, diff_for([name], since)) for name in production]
    evidence_text = _single_shot_evidence(evidence)
    tests_text = _single_shot_tests(tests, since)
    findings_text = _single_shot_findings(findings)
    diff_heading = "\n## Production diff (complete -- never truncated)\n"

    # Worst case for the part counter: the most parts possible is one per file.
    worst_total = max(1, len(entries))
    overhead = (
        len(
            _single_shot_header(
                worst_total, worst_total, files, production, tests, other
            )
        )
        + len(evidence_text)
        + len(diff_heading)
        + len(tests_text)
        + len(findings_text)
        + len(SINGLE_SHOT_CONTRACT)
        + 1
    )
    budget = max_chars - overhead

    chunks: list[list[str]] = [[]]
    used = 0
    for name, text in entries:
        block = f"\n### {name}\n```diff\n{text}\n```\n"
        if chunks[-1] and used + len(block) > budget:
            chunks.append([])
            used = 0
        chunks[-1].append(block)
        used += len(block)

    total = len(chunks)
    return [
        _single_shot_header(index, total, files, production, tests, other)
        + evidence_text
        + diff_heading
        + "".join(chunk)
        + tests_text
        + findings_text
        + "\n"
        + SINGLE_SHOT_CONTRACT
        for index, chunk in enumerate(chunks, start=1)
    ]


def _usability(verdict: str, rows: int, unverified: int) -> tuple[bool, str]:
    """Decide whether a reviewer answer says anything the author can act on."""
    if not verdict:
        return False, "reviewer did not state a verdict"
    if rows == 0:
        return False, "reviewer produced no findings table"
    if unverified == rows:
        return False, (
            "every finding is UNVERIFIED: the prompt did not carry the evidence "
            "the reviewer needed"
        )
    return True, "verdict is usable"


def parse_verdict(text: str) -> dict:
    """Read the fixed reviewer contract back into counts.

    Rows are counted by their Verdict cell, so an UNVERIFIED row still counts as
    a row: that is exactly how "the reviewer verified nothing" is detected.
    """
    verdict = ""
    high = 0
    medium = 0
    rows = 0
    unverified = 0
    verdict_col = 2

    for line in text.splitlines():
        match = _VERDICT_LINE.match(line)
        if match:
            verdict = match.group(1).upper()
        high_match = _HIGH_LINE.search(line)
        if high_match:
            high = int(high_match.group(1))
        medium_match = _MEDIUM_LINE.search(line)
        if medium_match:
            medium = int(medium_match.group(1))

        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        lowered = [cell.lower() for cell in cells]
        if "verdict" in lowered:
            verdict_col = lowered.index("verdict")
            continue
        if all(_TABLE_SEPARATOR.match(cell) for cell in cells):
            continue
        rows += 1
        cell = cells[verdict_col].upper() if verdict_col < len(cells) else ""
        if cell == "UNVERIFIED":
            unverified += 1

    usable, reason = _usability(verdict, rows, unverified)
    return {
        "rows": rows,
        "unverified": unverified,
        "high": high,
        "medium": medium,
        "verdict": verdict,
        "usable": usable,
        "reason": reason,
    }


def verdict_is_usable(text: str) -> tuple[bool, str]:
    """Return (usable, reason); an all-UNVERIFIED answer is never usable."""
    parsed = parse_verdict(text)
    return parsed["usable"], parsed["reason"]


def check_verdict(path: Path) -> int:
    """Print why an answer was accepted or rejected; 0 usable, 3 not."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"[review_pack] cannot read {path}: {exc}", file=sys.stderr)
        return 3
    usable, reason = verdict_is_usable(text)
    print(f"[review_pack] {reason}")
    return 0 if usable else 3


def extract_findings(text: str) -> str:
    """Return only the Part B block of a reviewer answer, ready for review_check.

    `review_check.check_file` reads `N. severity | kind | text` headers with a
    `proof:` line and knows nothing about the markdown table the same prompt asks
    for, so handing it a raw answer rejects a perfectly good review. That is why
    `record --findings` was unusable with a single-shot prompt. This keeps the
    lines review_check reads and drops everything else.

    Part B is the last thing the contract asks for, so the block runs from its
    first header to the end of the answer. When there is no header at all, the
    literal `No findings.` is returned only if the answer says exactly that;
    otherwise an empty string is returned, because a table that carries high or
    medium rows and no Part B is a malformed answer, not an empty one.
    """
    header = re.compile(r"^\s*\d+[.:]\s*(high|medium|low)\s*\|", re.IGNORECASE)
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if header.match(line):
            return "\n".join(lines[index:]).strip() + "\n"
    if re.search(r"^\s*No findings\.?\s*$", text, re.MULTILINE):
        return "No findings.\n"
    return ""


def write_prompts(directory: Path, prompts: list[str]) -> int:
    """Write prompt.md, or prompt-1.md .. prompt-N.md; return the total size.

    Parts from an earlier run are removed first: a run that produced three
    parts and a later one that produced two would otherwise leave
    `prompt-3.md` behind, and a reviewer handed that file reads a change set
    that no longer exists.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "prompt.md").unlink(missing_ok=True)
    for stale in directory.glob("prompt-*.md"):
        if stale.stem.removeprefix("prompt-").isdigit():
            stale.unlink()
    if len(prompts) == 1:
        (directory / "prompt.md").write_text(prompts[0], encoding="utf-8", newline="\n")
    else:
        for index, text in enumerate(prompts, start=1):
            (directory / f"prompt-{index}.md").write_text(
                text, encoding="utf-8", newline="\n"
            )
    return sum(len(text) for text in prompts)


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
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Brief file to write. Required unless --check-verdict or "
        "--extract-findings is given. With "
        "--single-shot only its directory is used: the prompt parts go there.",
    )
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
    parser.add_argument(
        "--single-shot",
        action="store_true",
        help="Write a tool-less reviewer PROMPT instead of the brief.",
    )
    parser.add_argument(
        "--check-verdict",
        type=Path,
        default=None,
        metavar="PATH",
        help="Validate a reviewer answer: exit 0 when usable, 3 when not.",
    )
    parser.add_argument(
        "--extract-findings",
        type=Path,
        default=None,
        metavar="ANSWER",
        help="Print only the finding block of ANSWER, ready for review_check.py.",
    )
    parser.add_argument(
        "--max-prompt-chars",
        type=int,
        default=MAX_PROMPT_CHARS,
        metavar="INT",
        help="Per-prompt character budget for --single-shot (default 30000).",
    )
    return parser


def affected_test_paths() -> tuple[list[str], str]:
    """Ask affected_tests.py which tests this change needs, and why.

    The reason matters as much as the list: when the selector answers FULL it
    returns no paths, and a caller that only saw `[]` could not tell "nothing to run"
    from "the whole suite is required". On a FULL change set this function used to
    hand `main()` an empty list, `gather_evidence([])` ran no pytest at all, and the
    prompt then carried ruff and the security scan under a heading that a reviewer
    reads as "the tests were checked".

    affected_tests.py writes the paths (or `FULL`) to stdout and the reason to
    stderr, and `_run` returns stdout followed by stderr, so `FULL` is the first
    line here, not the last.
    """
    code, out = _run([sys.executable, "tools/affected_tests.py", "--staged"])
    if code != 0:
        return [], "affected_tests.py could not be run"
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if not lines:
        return [], "affected_tests.py produced no output"
    if "FULL" in lines:
        reason = " ".join(
            line.removeprefix("[affected] ")
            for line in lines
            if line.startswith("[affected] ")
        )
        return [], reason or "the change set has no narrow mapping"
    return [line for line in lines if line.startswith("tools/")], "reverse dependency"


def _collect_test_count(test_paths: list[str]) -> int | None:
    """Count the tests those files collect, or None when collection fails.

    `pytest --collect-only -q` prints one `path::name` line per test, which is the
    only honest way to say "M tests": the number of FILES is not the number of tests,
    and inventing a rate (say 40 per file) would be a guess presented as a count.
    """
    code, out = _run(
        [
            sys.executable,
            "-m",
            "pytest",
            *test_paths,
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
        ]
    )
    if code != 0:
        return None
    return sum(1 for line in out.splitlines() if "::" in line)


def test_scope_report(test_paths: list[str], reason: str) -> str:
    """State which tests ran, or say plainly that none did.

    This is the line a reviewer reads to decide how much weight the evidence
    carries. "full" is not a claim that the suite ran here - single-shot does not
    run it - so the text says what is true: no subset ran, and why.
    """
    if not test_paths:
        return f"full: no subset ran ({reason}); the change set needs the whole suite"
    count = _collect_test_count(test_paths)
    if count is None:
        return f"affected: {len(test_paths)} file(s), collection failed"
    return f"affected: {len(test_paths)} file(s) / {count} test(s)"


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.extract_findings is not None:
        try:
            text = args.extract_findings.read_text(encoding="utf-8-sig")
        except OSError as exc:
            print(
                f"[review_pack] cannot read {args.extract_findings}: {exc}",
                file=sys.stderr,
            )
            return 3
        block = extract_findings(text)
        if not block:
            print(
                "[review_pack] answer carries no finding block: the prompt asked "
                "for `N. <severity> | <kind> | <text>` plus a `proof:` line",
                file=sys.stderr,
            )
            return 3
        print(block, end="")
        return 0

    if args.check_verdict is not None:
        return check_verdict(args.check_verdict)

    if args.out is None:
        parser.error(
            "--out is required unless --check-verdict or --extract-findings is given"
        )

    files = changed_files(args.since)
    if not files:
        print("[review_pack] no staged changes to review", file=sys.stderr)
        return 1

    scope_reason = "explicit --test-evidence"
    test_paths = args.test_evidence
    if test_paths is None and not args.no_evidence:
        test_paths, scope_reason = affected_test_paths()
    evidence = [] if args.no_evidence else gather_evidence(test_paths or [])
    if evidence:
        evidence.insert(
            0,
            (
                "Test scope",
                "python tools/affected_tests.py --staged",
                0,
                test_scope_report(test_paths or [], scope_reason),
            ),
        )

    if args.single_shot:
        try:
            prompts = build_single_shot(
                files, evidence, args.findings, args.max_prompt_chars, args.since
            )
        except ValueError as exc:
            print(f"[review_pack] {exc}", file=sys.stderr)
            return 1
        total = write_prompts(args.out.parent, prompts)
        print(
            f"[review_pack] wrote {len(prompts)} prompt part(s) into "
            f"{args.out.parent}, {total} chars total",
            file=sys.stderr,
        )
        return 0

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
