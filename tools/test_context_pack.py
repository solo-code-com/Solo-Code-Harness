#!/usr/bin/env python3
"""Tests for tools/context_pack.py — the delta-state handoff packer."""

from __future__ import annotations

import copy
import json

from tools import context_pack
from tools.shared_state import SharedState

AT = "2026-01-01T00:00:00+00:00"


def _size(value: dict) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def _checkpoint(root):
    return root / ".solocode" / "context-checkpoint.json"


def test_round_trip_pack_write_read(tmp_path):
    """pack -> write -> read preserves targets, guards and verify."""
    targets = [
        {"path": "tools/context_pack.py", "lines": [1, 40], "intent": "handoff core"},
        {"path": "tools/shared_state.py", "lines": [250, 300], "intent": "record"},
    ]
    packed = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=targets,
        decisions=["decision one"],
        verify=["python -m pytest tools/test_context_pack.py -q"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=["AGENTS.md"],
    )
    written = context_pack.write(packed, root=tmp_path)
    assert written > 0

    loaded = context_pack.read(root=tmp_path)
    assert loaded["schema"] == 2
    assert loaded["targets"] == targets
    assert loaded["guards"] == {
        "tier": "client",
        "executor_mode": "on",
        "locked_paths": ["AGENTS.md"],
    }
    assert loaded["verify"] == ["python -m pytest tools/test_context_pack.py -q"]


def test_legacy_v1_file_reads_as_schema_one(tmp_path):
    """The 96-byte legacy checkpoint normalises to schema 1 with empty targets."""
    path = _checkpoint(tmp_path)
    path.parent.mkdir(parents=True)
    legacy = {
        "at": "2026-12-02T08:43:11.303Z",
        "branch": "main",
        "sha": "7d50abf",
        "messages": 64,
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")

    loaded = context_pack.read(root=tmp_path)
    assert loaded["schema"] == 1
    assert loaded["branch"] == "main"
    assert loaded["sha"] == "7d50abf"
    assert loaded["targets"] == []
    assert "messages" not in loaded


def test_corrupt_json_reads_empty(tmp_path):
    path = _checkpoint(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{not valid json", encoding="utf-8")
    assert context_pack.read(root=tmp_path) == {}


def test_missing_file_reads_empty(tmp_path):
    assert context_pack.read(root=tmp_path) == {}


def test_staleness_reports_reason_for_wrong_sha_and_none_for_match(tmp_path):
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    full_sha = "abc1234" + "0" * 33
    (git / "refs" / "heads" / "main").write_text(full_sha + "\n", encoding="utf-8")

    matching = {"branch": "main", "sha": "abc1234"}
    assert context_pack.staleness(matching, root=tmp_path) is None

    wrong_sha = {"branch": "main", "sha": "fffffff"}
    assert context_pack.staleness(wrong_sha, root=tmp_path) == "sha differs"

    wrong_branch = {"branch": "feature", "sha": "abc1234"}
    assert context_pack.staleness(wrong_branch, root=tmp_path) == "branch differs"


def test_trim_preserves_guards_and_verify_and_fits():
    """A huge decisions list is dropped while guards and first verify command survive."""
    targets = [
        {"path": f"tools/mod{index}.py", "lines": [1, 10], "intent": "x" * 20}
        for index in range(4)
    ]
    decisions = [f"decision {index} " + "word " * 20 for index in range(30)]
    packed = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=targets,
        decisions=decisions,
        verify=["cmd one", "cmd two"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=["a.py", "b.py"],
    )
    guards_before = copy.deepcopy(packed["guards"])

    trimmed = context_pack.trim(packed, max_chars=600)
    assert _size(trimmed) <= 600
    assert trimmed["guards"] == guards_before
    assert trimmed["verify"][0] == "cmd one"


def test_trim_drops_decisions_then_lines_then_targets():
    """The trim order is decisions, then line ranges, then excess targets."""
    targets = [
        {"path": f"tools/mod{index}.py", "lines": [1, 10], "intent": "target intent"}
        for index in range(4)
    ]
    packed = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=targets,
        decisions=["first decision", "second decision", "third decision"],
        verify=["cmd"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=["a.py", "b.py"],
    )

    no_decisions = copy.deepcopy(packed)
    no_decisions.pop("decisions", None)
    size_no_decisions = _size(no_decisions)

    no_lines = copy.deepcopy(no_decisions)
    for target in no_lines["targets"]:
        target.pop("lines", None)
    size_no_lines = _size(no_lines)
    assert size_no_lines < size_no_decisions

    # At the decisions-removed size, only decisions may be lost: lines survive.
    after_decisions = context_pack.trim(packed, max_chars=size_no_decisions)
    assert "decisions" not in after_decisions
    assert all("lines" in target for target in after_decisions["targets"])
    assert len(after_decisions["targets"]) == len(packed["targets"])

    # One byte tighter, lines must go before any target is dropped.
    after_lines = context_pack.trim(packed, max_chars=size_no_lines)
    assert "decisions" not in after_lines
    assert all("lines" not in target for target in after_lines["targets"])
    assert len(after_lines["targets"]) == len(packed["targets"])

    # Tighter still, targets are truncated only after lines are already gone.
    after_targets = context_pack.trim(packed, max_chars=size_no_lines - 1)
    assert all("lines" not in target for target in after_targets["targets"])
    assert len(after_targets["targets"]) <= 3


def test_to_db_row_emits_expected_json_strings():
    packed = {
        "schema": 2,
        "at": AT,
        "branch": "main",
        "sha": "abc1234",
        "targets": [
            {"path": "b.py", "lines": [1, 2], "intent": "do b"},
            {"path": "a.py", "lines": [3, 4], "intent": "do a"},
        ],
        "guards": {},
        "decisions": [],
        "verify": ["cmd"],
    }
    row = context_pack.to_db_row(packed)
    assert json.loads(row["features_touched"]) == packed["targets"]
    assert json.loads(row["files_changed"]) == ["a.py", "b.py"]
    assert json.loads(row["commits"]) == ["abc1234"]
    assert json.loads(row["verification"]) == ["cmd"]
    assert row["summary"].startswith("b.py")
    assert len(row["summary"]) <= 120


def test_guards_default_to_client_tier_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(context_pack, "ROOT", tmp_path)
    packed = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=[{"path": "tools/anything.py", "lines": [1, 2], "intent": "x"}],
        decisions=[],
        verify=["cmd"],
        at=AT,
    )
    assert packed["guards"]["tier"] == "client"
    assert packed["guards"]["executor_mode"] == "on"
    assert isinstance(packed["guards"]["locked_paths"], list)


def test_target_with_no_affected_tests_yields_checklist():
    packed = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=[{"path": "docs/notes.md", "lines": [1, 2], "intent": "prose only"}],
        decisions=[],
        at=AT,
    )
    assert packed["verify"] == ["python .github/scripts/checklist.py . --affected"]


def test_record_handoff_writes_structured_row(tmp_path):
    db = tmp_path / "shared-state.db"
    packed = context_pack.pack(
        branch="main",
        sha="abc1234",
        targets=[{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}],
        decisions=[],
        verify=["cmd"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=[],
    )
    with SharedState(db) as state:
        state.record_handoff(packed)
        rows = state._conn.execute(
            "SELECT engine, model, summary, features_touched FROM session_log"
        ).fetchall()

    assert rows[0][0] == "handoff"
    assert rows[0][1] == "main"
    assert json.loads(rows[0][3]) == packed["targets"]


def test_staleness_reads_linked_worktree_refs(tmp_path):
    """A gitdir pointer resolves refs via commondir, not the worktree admin dir."""
    work = tmp_path / "wt"
    work.mkdir()
    common = tmp_path / "mainrepo" / ".git"
    (common / "refs" / "heads").mkdir(parents=True)
    (common / "refs" / "heads" / "main").write_text("b" * 40 + "\n", encoding="utf-8")
    admin = common / "worktrees" / "wt"
    admin.mkdir(parents=True)
    (admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    (work / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")

    assert context_pack._git_state(work) == ("main", "bbbbbbb")
    wrong_sha = {"branch": "main", "sha": "0000000"}
    assert context_pack.staleness(wrong_sha, root=work) == "sha differs"
    matching = {"branch": "main", "sha": "bbbbbbb"}
    assert context_pack.staleness(matching, root=work) is None


def test_staleness_keeps_slash_in_branch_name(tmp_path):
    """A branch under refs/heads/ keeps its slashes instead of truncating."""
    git = tmp_path / ".git"
    (git / "refs" / "heads" / "feature").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/feature/foo\n", encoding="utf-8")
    (git / "refs" / "heads" / "feature" / "foo").write_text(
        "a" * 40 + "\n", encoding="utf-8"
    )

    assert context_pack._git_state(tmp_path)[0] == "feature/foo"
    matching = {"branch": "feature/foo", "sha": "aaaaaaa"}
    assert context_pack.staleness(matching, root=tmp_path) is None
