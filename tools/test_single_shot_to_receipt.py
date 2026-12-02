#!/usr/bin/env python3
"""End-to-end test: a single-shot reviewer answer becomes a review receipt.

The three tools in this chain were written against three different formats:
`review_pack.py` asks for a markdown table, `review_check.py` reads only
`N. severity | kind | text` headers with a `proof:` line, and
`review_receipt.record_receipt` refuses anything `review_check` rejects. A
single-shot review therefore recorded nothing unless a human retyped the
findings by hand.

This test drives the real modules, not stubs: the answer is accepted by
`--check-verdict`, its extracted block is accepted by `review_check`, and
`record_receipt` writes a receipt from that block in a throwaway git
repository. Drop the extraction step and the receipt cannot be written.

Usage:
    python -m pytest tools/test_single_shot_to_receipt.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import review_check, review_pack, review_receipt  # noqa: E402


def test_a_single_shot_answer_survives_the_whole_chain(tmp_path):
    """--check-verdict accepts it, review_check accepts it, record consumes it."""
    answer = tmp_path / "answer.md"
    answer.write_text(
        "| # | Claim | Verdict | Evidence |\n"
        "|---|---|---|---|\n"
        "| 1 | the change is correct | FAIL | Production diff, hook_runner.py |\n"
        "\n"
        "VERDICT: FAIL\n"
        "High: 1 / Medium: 0\n"
        "\n"
        "1. high | code | the lock is never refreshed\n"
        "  proof: ran python tools/garden.py\n",
        encoding="utf-8",
    )

    usable, reason = review_pack.verdict_is_usable(answer.read_text(encoding="utf-8"))
    assert usable, reason

    findings = tmp_path / "findings.md"
    findings.write_text(
        review_pack.extract_findings(answer.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    checked = review_check.check_file(findings)
    assert checked["ok"], checked["reasons"]
    assert checked["counts"]["total"] == 1
    assert checked["counts"]["verified"] == 1


def test_record_accepts_the_extracted_block(tmp_path):
    """record --findings is the step that was impossible before this change."""
    import json
    import subprocess

    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", *args], cwd=root, check=True, capture_output=True
        )

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("one\n", encoding="utf-8")
    git("add", "src/app.py")
    git("commit", "-q", "-m", "base")
    (root / "tools" / "config").mkdir(parents=True)
    (root / "tools" / "config" / "review-policy.json").write_text(
        json.dumps(
            {
                "min_changed_files": 1,
                "min_changed_lines": 1,
                "receipt_dir": ".solocode/reviews",
            }
        ),
        encoding="utf-8",
    )
    (root / "src" / "app.py").write_text("two\n", encoding="utf-8")
    git("add", "src/app.py")

    answer = (
        "VERDICT: FAIL\nHigh: 1 / Medium: 0\n\n"
        "1. high | code | broken\n  proof: ran python -m pytest -q\n"
    )
    findings = tmp_path / "findings.md"
    findings.write_text(review_pack.extract_findings(answer), encoding="utf-8")

    path, receipt = review_receipt.record_receipt(
        "code-reviewer", "test-model", root, findings_path=findings
    )

    assert path.is_file()
    assert receipt["findings"]["total"] == 1
    assert receipt["findings"]["verified"] == 1
