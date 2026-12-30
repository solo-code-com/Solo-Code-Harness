#!/usr/bin/env python3
"""Tests for tools/evolve_loop.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from tools import evolve_loop, mailbox


def _seed_usage_errors(root: Path, sig: str, count: int) -> None:
    solocode = root / ".solocode"
    solocode.mkdir(parents=True, exist_ok=True)
    rows = [
        json.dumps({"model": "opencode-go/deepseek-v4.1-flash", "error": sig})
        for _ in range(count)
    ]
    (solocode / "opencode-usage.jsonl").write_text(
        "\n".join(rows) + "\n", encoding="utf-8"
    )


def test_min_count_threshold_and_dry_run(tmp_path: Path):
    _seed_usage_errors(tmp_path, "TimeoutError on opencode", 2)
    assert evolve_loop.scan_recurring_failures(tmp_path, min_count=3) == []

    _seed_usage_errors(tmp_path, "TimeoutError on opencode", 3)
    recurring = evolve_loop.scan_recurring_failures(tmp_path, min_count=3)
    assert len(recurring) == 1
    assert recurring[0]["count"] == 3

    dry = evolve_loop.draft_proposals(tmp_path, min_count=3, dry_run=True)
    assert dry["dry_run"] is True
    assert len(dry["created"]) == 1
    assert not (tmp_path / ".solocode" / "skill-proposals").exists()


def test_draft_proposals_quarantines_dedups_and_never_touches_kilo(
    tmp_path: Path, capsys
):
    _seed_usage_errors(tmp_path, "ValueError in guard_hook", 6)
    canary = [sys.executable, "-c", "import sys; sys.exit(0)"]

    res = evolve_loop.draft_proposals(tmp_path, min_count=3, canary=canary)
    assert len(res["created"]) == 1
    slug = res["created"][0]["slug"]
    assert res["created"][0]["canary_passed"] is True
    assert (tmp_path / ".solocode" / "skill-proposals" / slug / "SKILL.md").is_file()
    # P7: never touches .kilo/ or PRINCIPLES.md
    assert not (tmp_path / ".kilo").exists()
    assert not (tmp_path / "PRINCIPLES.md").exists()
    # count >= 2 * min_count escalates to mailbox
    assert len(res["mailbox_posts"]) == 1
    assert len(mailbox.list_items(tmp_path, status="pending")) == 1

    # Second run skips existing slug (no duplicate)
    res2 = evolve_loop.draft_proposals(tmp_path, min_count=3, canary=canary)
    assert res2["created"] == []
    assert res2["skipped"] == [slug]

    assert evolve_loop.main(["--root", str(tmp_path), "--dry-run", "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["skipped"] == [slug]
