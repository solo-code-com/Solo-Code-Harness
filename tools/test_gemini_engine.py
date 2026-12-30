#!/usr/bin/env python3
"""Unit tests for tools/gemini_engine.py."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import gemini_engine  # noqa: E402


def _seed_kilo(root: Path) -> Path:
    kilo = root / ".kilo"
    (kilo / "agents").mkdir(parents=True)
    (kilo / "instruction").mkdir(parents=True)
    (kilo / "skill" / "alpha").mkdir(parents=True)
    (kilo / "command").mkdir(parents=True)

    (kilo / "agents" / "planner.md").write_text("# Planner\n", encoding="utf-8")
    (kilo / "instruction" / "sec.md").write_text("# Security\n", encoding="utf-8")
    (kilo / "skill" / "alpha" / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: alpha\n---\n", encoding="utf-8"
    )
    (kilo / "command" / "plan.md").write_text("# Plan\n", encoding="utf-8")
    (kilo / "command" / "review.md").write_text("# Review\n", encoding="utf-8")
    (kilo / "command" / "ship.md").write_text("# Ship\n", encoding="utf-8")
    (kilo / "command" / "remember.md").write_text("# Kilo Remember\n", encoding="utf-8")
    return kilo


def test_generate_all_syncs_mirrors_preserves_hand_authored_and_is_idempotent(
    tmp_path: Path,
):
    kilo = _seed_kilo(tmp_path)
    gem = tmp_path / ".gemini" / "antigravity"
    (gem / "commands").mkdir(parents=True)
    (gem / "knowledge").mkdir(parents=True)
    (gem / "handoff" / "inbox").mkdir(parents=True)

    (gem / "commands" / "remember.md").write_text("HAND_REMEMBER\n", encoding="utf-8")
    (gem / "commands" / "code-review.md").write_text(
        "HAND_CODE_REVIEW\n", encoding="utf-8"
    )
    (gem / "commands" / "stale-cmd.md").write_text("STALE\n", encoding="utf-8")
    (gem / "knowledge" / "note.md").write_text("KEEP_KNOWLEDGE\n", encoding="utf-8")
    (gem / "handoff" / "inbox" / "x-plan.md").write_text(
        "KEEP_HANDOFF\n", encoding="utf-8"
    )

    owned: set[Path] = set()
    assert gemini_engine.generate_all(kilo, tmp_path, owned=owned) == 0

    assert (gem / "agents" / "planner.md").read_text(encoding="utf-8") == "# Planner\n"
    assert (gem / "instruction" / "sec.md").read_text(
        encoding="utf-8"
    ) == "# Security\n"
    assert (gem / "skills" / "alpha" / "SKILL.md").is_file()
    assert (gem / "commands" / "plan.md").read_bytes() == b"# Plan\n"

    # Hand-authored and documented exceptions respected
    assert (gem / "commands" / "remember.md").read_text(
        encoding="utf-8"
    ) == "HAND_REMEMBER\n"
    assert (gem / "commands" / "code-review.md").read_text(
        encoding="utf-8"
    ) == "HAND_CODE_REVIEW\n"
    assert not (gem / "commands" / "review.md").exists()
    assert not (gem / "commands" / "ship.md").exists()
    assert not (gem / "commands" / "stale-cmd.md").exists()

    # Knowledge and handoff untouched
    assert (gem / "knowledge" / "note.md").read_text(
        encoding="utf-8"
    ) == "KEEP_KNOWLEDGE\n"
    assert (gem / "handoff" / "inbox" / "x-plan.md").read_text(
        encoding="utf-8"
    ) == "KEEP_HANDOFF\n"

    # Owned set includes pure mirrors only (not commands/)
    assert (gem / "agents" / "planner.md") in owned
    assert (gem / "instruction" / "sec.md") in owned
    assert (gem / "skills" / "alpha" / "SKILL.md") in owned
    assert (gem / "commands" / "plan.md") not in owned

    # Second pass is idempotent (0 changes)
    assert gemini_engine.generate_agents(kilo, tmp_path) == 0
    assert gemini_engine.generate_instructions(kilo, tmp_path) == 0
    assert gemini_engine.generate_commands(kilo, tmp_path) == 0
