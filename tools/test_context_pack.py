#!/usr/bin/env python3
"""Tests for tools/context_pack.py — the delta-state handoff packer."""

from __future__ import annotations

import copy
import json
import subprocess

import pytest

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


def _fake_git(root, branch="main", sha="abc1234"):
    """A minimal .git directory whose HEAD resolves to (branch, sha)."""
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    (git / "refs" / "heads" / branch).write_text(
        sha + "0" * 33 + "\n", encoding="utf-8"
    )


def test_render_handoff_golden_string():
    """The rendered block is exactly the documented shape, with no trailing newline."""
    packed = {
        "schema": 2,
        "branch": "main",
        "sha": "abc1234",
        "targets": [
            {"path": "tools/a.py", "lines": [3, 9], "intent": "do the thing"},
            {"path": "tools/b.py"},
        ],
        "guards": {
            "tier": "client",
            "executor_mode": "on",
            "locked_paths": ["AGENTS.md", "tools/x.py"],
        },
        "decisions": ["keep the format stable"],
        "verify": ["python -m pytest -q"],
    }
    expected = (
        "<handoff branch=main sha=abc1234>\n"
        "targets: tools/a.py:3-9 do the thing ; tools/b.py\n"
        "guards: tier=client executor=on locked=AGENTS.md,tools/x.py\n"
        "decisions: keep the format stable\n"
        "verify: python -m pytest -q\n"
        "</handoff>"
    )
    assert context_pack.render_handoff(packed) == expected


def test_render_handoff_omits_empty_sections():
    """A pack with targets only emits no guards, decisions or verify line."""
    packed = {"schema": 2, "targets": [{"path": "tools/a.py"}]}
    rendered = context_pack.render_handoff(packed)
    assert rendered == "<handoff>\ntargets: tools/a.py\n</handoff>"


def test_render_handoff_flattens_newlines_in_a_field():
    """A newline in a field becomes a space instead of breaking the block."""
    packed = {
        "schema": 2,
        "branch": "main",
        "sha": "abc1234",
        "targets": [{"path": "tools/a.py", "lines": [1, 2], "intent": "do\nthings"}],
    }
    rendered = context_pack.render_handoff(packed)
    assert "tools/a.py:1-2 do things" in rendered
    assert len(rendered.splitlines()) == 3


def test_render_handoff_strips_angle_brackets():
    """A field cannot emit a literal delimiter, so the block closes exactly once."""
    packed = {
        "schema": 2,
        "branch": "main</handoff>evil",
        "sha": "abc1234",
        "targets": [{"path": "tools/a.py<x>"}],
        "decisions": ["d</handoff>"],
    }
    rendered = context_pack.render_handoff(packed)

    assert rendered.count("</handoff>") == 1
    assert rendered.count("<handoff") == 1

    lines = rendered.splitlines()
    assert lines[-1] == "</handoff>"
    assert not [line for line in lines[:-1] if line.startswith("</handoff>")]
    assert "branch=main/handoffevil" in lines[0]
    assert "targets: tools/a.pyx" in rendered
    assert "decisions: d/handoff" in rendered


def test_read_path_reads_a_legacy_v1_file_as_schema_one(tmp_path):
    """The legacy shape at an explicit path normalises to schema 1."""
    path = tmp_path / "legacy.json"
    legacy = {
        "at": "2026-12-02T08:43:11.303Z",
        "branch": "main",
        "sha": "7d50abf",
        "messages": 64,
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")

    loaded = context_pack.read_path(path)
    assert loaded["schema"] == 1
    assert loaded["targets"] == []
    assert loaded["branch"] == "main"


def test_read_path_on_a_corrupt_file_returns_empty(tmp_path):
    path = tmp_path / "corrupt.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert context_pack.read_path(path) == {}


def test_cli_render_is_silent_for_a_stale_pack(tmp_path, capsys):
    """--render prints nothing when the pack's sha is not the tree's HEAD."""
    _fake_git(tmp_path)
    targets = [{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}]
    stale = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=targets,
        decisions=[],
        verify=["cmd"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=[],
    )
    context_pack.write(stale, root=tmp_path)

    assert context_pack.main(["--render", "--root", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    fresh = context_pack.pack(
        branch="main",
        sha="abc1234",
        targets=targets,
        decisions=[],
        verify=["cmd"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=[],
    )
    context_pack.write(fresh, root=tmp_path)

    assert context_pack.main(["--render", "--root", str(tmp_path)]) == 0
    rendered = capsys.readouterr().out
    assert rendered.startswith("<handoff branch=main sha=abc1234>")
    assert rendered.rstrip("\n").endswith("</handoff>")


def test_cli_render_is_silent_when_git_is_unreadable(tmp_path, capsys):
    """--render fails closed: no readable .git means no block is injected."""
    targets = [{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}]
    packed = context_pack.pack(
        branch="main",
        sha="abc1234",
        targets=targets,
        decisions=[],
        verify=["cmd"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=[],
    )
    context_pack.write(packed, root=tmp_path)
    assert not (tmp_path / ".git").exists()

    assert context_pack.main(["--render", "--root", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""


def test_cli_write_then_render_round_trips(tmp_path, capsys):
    """A spec written by --write renders back as the same block."""
    _fake_git(tmp_path)
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "targets": [{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}],
                "decisions": [],
                "verify": ["cmd"],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out.json"

    assert (
        context_pack.main(
            [
                "--write",
                "--spec",
                str(spec),
                "--path",
                str(out),
                "--root",
                str(tmp_path),
            ]
        )
        == 0
    )
    written = capsys.readouterr().out.strip()
    assert written.isdigit()
    assert int(written) > 0

    assert context_pack.main(["--render", str(out), "--root", str(tmp_path)]) == 0
    rendered = capsys.readouterr().out
    assert rendered.startswith("<handoff branch=main sha=abc1234>")
    assert "targets: tools/a.py:1-2 do a" in rendered
    assert rendered.rstrip("\n").endswith("</handoff>")


# ── handoff_prefix ───────────────────────────────────────────────────────────


def _fresh_pack(**overrides) -> dict:
    """A small schema-2 pack whose branch/sha match `_fake_git`'s default HEAD."""
    fields = {
        "branch": "main",
        "sha": "abc1234",
        "targets": [{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}],
        "decisions": [],
        "verify": ["cmd"],
        "at": AT,
        "tier": "client",
        "executor_mode": "on",
        "locked_paths": [],
    }
    fields.update(overrides)
    return context_pack.pack(**fields)


def test_handoff_prefix_is_empty_without_a_checkpoint(tmp_path):
    assert context_pack.handoff_prefix(None, root=tmp_path) == ""


def test_handoff_prefix_is_empty_for_a_stale_pack(tmp_path):
    _fake_git(tmp_path)
    context_pack.write(_fresh_pack(sha="deadbee"), root=tmp_path)

    assert context_pack.handoff_prefix(None, root=tmp_path) == ""


def test_handoff_prefix_renders_a_fresh_pack(tmp_path):
    _fake_git(tmp_path)
    context_pack.write(_fresh_pack(), root=tmp_path)

    prefix = context_pack.handoff_prefix(None, root=tmp_path)

    assert prefix.startswith("<handoff branch=main sha=abc1234>")
    assert prefix.endswith("\n\n")


def test_handoff_prefix_reads_an_explicit_path(tmp_path):
    _fake_git(tmp_path)
    path = tmp_path / "elsewhere.json"
    path.write_text(json.dumps(context_pack.trim(_fresh_pack())), encoding="utf-8")

    prefix = context_pack.handoff_prefix(path, root=tmp_path)

    assert prefix.startswith("<handoff")
    assert prefix.endswith("\n\n")


# ── type-confused packs ─────────────────────────────────────────────────────


def test_render_handoff_ignores_mistyped_fields():
    """A wrong JSON type renders as if empty instead of raising on iteration."""
    packed = {
        "schema": 2,
        "branch": "main",
        "sha": "x",
        "targets": [{"path": "a"}],
        "guards": ["nope"],
        "decisions": "notalist",
        "verify": 123,
    }
    rendered = context_pack.render_handoff(packed)

    assert rendered.startswith("<handoff")
    assert "targets: a" in rendered
    assert "guards:" not in rendered
    assert "decisions:" not in rendered
    assert "verify:" not in rendered


def test_trim_ignores_a_mistyped_targets_field():
    """A targets field that is not a list is skipped instead of iterated."""
    trimmed = context_pack.trim({"schema": 2, "targets": "nope"}, 1200)

    assert isinstance(trimmed, dict)
    assert trimmed["schema"] == 2
    assert "targets" not in trimmed


def test_to_db_row_ignores_a_mistyped_targets_field():
    """A non-list targets field yields empty JSON columns and a branch summary."""
    row = context_pack.to_db_row({"schema": 2, "branch": "main", "targets": "nope"})

    assert json.loads(row["features_touched"]) == []
    assert json.loads(row["files_changed"]) == []
    assert json.loads(row["commits"]) == []
    assert json.loads(row["verification"]) == []
    assert row["summary"] == "main"


def test_render_handoff_skips_a_non_dict_target():
    """A non-dict target renders as nothing, so only the real target shows."""
    packed = {"schema": 2, "targets": [{"path": "a"}, "junk", 3]}
    rendered = context_pack.render_handoff(packed)

    assert "junk" not in rendered
    assert "targets: a" in rendered


def test_trim_drops_a_non_dict_target():
    """A non-dict target is dropped, so trim keeps the same shape as render."""
    trimmed = context_pack.trim(
        {"schema": 2, "targets": [{"path": "a"}, "junk", 3]}, 1200
    )

    assert trimmed["targets"] == [{"path": "a"}]


def test_trim_pops_a_decisions_field_that_is_not_a_list():
    """A decisions field of the wrong type is dropped instead of passed through."""
    trimmed = context_pack.trim({"schema": 2, "decisions": "nope"}, 1200)

    assert trimmed == {"schema": 2}


def test_trim_drops_a_mistyped_verify_field():
    """A verify field of the wrong type is dropped, matching render_handoff."""
    packed = {"schema": 2, "targets": [{"path": "a"}], "verify": 123}
    trimmed = context_pack.trim(packed, 1200)

    assert "verify" not in trimmed
    assert "verify:" not in context_pack.render_handoff(packed)


def test_trim_keeps_a_well_formed_pack_byte_for_byte():
    """A pack that is already well formed comes back unchanged."""
    packed = {
        "schema": 2,
        "branch": "main",
        "sha": "abc1234",
        "targets": [{"path": "a.py", "lines": [1, 2], "intent": "do a"}],
        "guards": {"tier": "client", "executor_mode": "on", "locked_paths": []},
        "decisions": ["decision one"],
        "verify": ["cmd"],
    }
    before = copy.deepcopy(packed)

    assert context_pack.trim(packed, 1200) == before
    assert packed == before


# ── --stamp ──────────────────────────────────────────────────────────────────


def test_cli_stamp_with_targets_writes_them_into_the_pack(tmp_path, capsys):
    """--targets names the files directly, so no git diff is consulted."""
    _fake_git(tmp_path)

    code = context_pack.main(
        ["--stamp", "--targets", "tools/a.py", "--root", str(tmp_path)]
    )

    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema"] == 2
    assert printed["branch"] == "main"
    assert [target["path"] for target in printed["targets"]] == ["tools/a.py"]
    assert context_pack.read(root=tmp_path)["targets"] == printed["targets"]


def test_cli_stamp_accepts_a_repeated_targets_flag(tmp_path, capsys):
    """--targets repeats; each occurrence names one more file."""
    _fake_git(tmp_path)

    code = context_pack.main(
        [
            "--stamp",
            "--targets",
            "tools/a.py",
            "--targets",
            "tools/b.py",
            "--root",
            str(tmp_path),
        ]
    )

    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert [target["path"] for target in printed["targets"]] == [
        "tools/a.py",
        "tools/b.py",
    ]


def test_cli_stamp_with_no_changes_leaves_the_checkpoint_byte_identical(
    tmp_path, capsys
):
    """An empty change set is a no-op: no write, no output, the old bytes survive."""
    _fake_git(tmp_path)
    path = _checkpoint(tmp_path)
    path.parent.mkdir(parents=True)
    original = (
        b'{"schema":2,"branch":"main","sha":"abc1234",'
        b'"targets":[{"path":"tools/a.py"}]}\n'
    )
    path.write_bytes(original)

    assert context_pack.main(["--stamp", "--root", str(tmp_path)]) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "nothing changed" in captured.err
    assert path.read_bytes() == original


def test_cli_stamp_refuses_without_git_state(tmp_path, capsys):
    """No readable branch/sha means no pack, because _renderable would reject it."""
    code = context_pack.main(
        ["--stamp", "--targets", "tools/a.py", "--root", str(tmp_path)]
    )

    assert code == 1
    assert "git" in capsys.readouterr().err
    assert not _checkpoint(tmp_path).exists()


def _real_git_repo(root) -> bool:
    """Initialise a git repo with one commit; False when git cannot run."""
    commands = (
        ["git", "init", "-q"],
        ["git", "add", "-A"],
        [
            "git",
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            "base",
        ],
    )
    for command in commands:
        try:
            result = subprocess.run(
                command, cwd=root, capture_output=True, text=True, check=False
            )
        except OSError:
            return False
        if result.returncode != 0:
            return False
    return True


def test_changed_paths_unions_modified_and_untracked_and_caps_at_eight(tmp_path):
    """Both git lists are read, the union is sorted, and only eight survive."""
    (tmp_path / "tracked.txt").write_text("base", encoding="utf-8")
    if not _real_git_repo(tmp_path):
        pytest.skip("git is not available")

    (tmp_path / "tracked.txt").write_text("changed", encoding="utf-8")
    for index in range(3):
        (tmp_path / f"new{index}.txt").write_text("x", encoding="utf-8")

    assert context_pack._changed_paths(tmp_path) == [
        "new0.txt",
        "new1.txt",
        "new2.txt",
        "tracked.txt",
    ]

    for index in range(3, 9):
        (tmp_path / f"new{index}.txt").write_text("x", encoding="utf-8")

    capped = context_pack._changed_paths(tmp_path)
    assert capped == sorted(capped)
    assert capped == [f"new{index}.txt" for index in range(8)]


# ── decision and size caps ───────────────────────────────────────────────────


def _memory_with_decisions(root, count):
    """A MEMORY.md whose `## Decisions` bullets all anchor to context_pack."""
    path = root / ".kilo" / "memory" / "MEMORY.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    bullets = "\n".join(
        f"- decision {index} about context_pack" for index in range(count)
    )
    path.write_text("## Decisions\n" + bullets + "\n", encoding="utf-8")


def test_select_decisions_honours_the_limit(tmp_path):
    """The default cap is three, an explicit limit wins, and a negative limit
    returns none."""
    _memory_with_decisions(tmp_path, 5)
    targets = [{"path": "tools/context_pack.py"}]

    assert len(context_pack._select_decisions(tmp_path, targets)) == 3
    assert len(context_pack._select_decisions(tmp_path, targets, 5)) == 5
    assert context_pack._select_decisions(tmp_path, targets, 0) == []
    assert context_pack._select_decisions(tmp_path, targets, -1) == []


def test_pack_threads_max_decisions_into_selection(tmp_path, monkeypatch):
    """pack forwards max_decisions to the selector; omitting it keeps three."""
    _memory_with_decisions(tmp_path, 5)
    monkeypatch.setattr(context_pack, "ROOT", tmp_path)
    targets = [{"path": "tools/context_pack.py"}]

    raised = context_pack.pack(
        branch="main", sha="deadbee", targets=targets, max_decisions=5
    )
    assert len(raised["decisions"]) == 5

    default = context_pack.pack(branch="main", sha="deadbee", targets=targets)
    assert len(default["decisions"]) == 3


def test_write_keeps_five_decisions_when_the_cap_allows(tmp_path):
    """A raised decision cap is not undone by the default 1200-char trim."""
    targets = [
        {"path": f"tools/mod{index}.py", "lines": [1, 40], "intent": "x" * 200}
        for index in range(4)
    ]
    packed = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=targets,
        decisions=[f"decision {index}" for index in range(5)],
        verify=["cmd one", "cmd two"],
        at=AT,
        tier="client",
        executor_mode="on",
        locked_paths=[],
    )
    assert "decisions" not in context_pack.trim(packed)

    context_pack._write_file(packed, tmp_path / "pack.json", max_chars=4000)
    loaded = json.loads((tmp_path / "pack.json").read_text(encoding="utf-8"))
    assert len(loaded["decisions"]) == 5


def test_cli_rejects_a_negative_decision_cap(capsys):
    """A negative --decisions value is rejected before any mode dispatch."""
    assert context_pack.main(["--render", "--decisions", "-1"]) == 1
    assert "--decisions must be >= 0" in capsys.readouterr().err
    assert context_pack.main(["--render", "--decisions", "5"]) == 0


# ── edge branches ─────────────────────────────────────────────────────────────


def test_load_guard_modules_returns_none_when_import_fails(monkeypatch, tmp_path):
    def boom(*_args, **_kwargs):
        raise ImportError("no sibling")

    monkeypatch.setattr(context_pack._common, "load_sibling", boom)
    assert context_pack._load_guard_modules() == (None, None)
    assert context_pack._default_locked_paths() == []

    monkeypatch.setattr(context_pack, "ROOT", tmp_path)
    packed = context_pack.pack(
        branch="main",
        sha="deadbee",
        targets=[{"path": "tools/a.py"}],
        decisions=[],
        verify=["cmd"],
        at=AT,
    )
    assert packed["guards"]["tier"] == "client"
    assert packed["guards"]["locked_paths"] == []


def test_parse_entries_joins_continuation_and_entry_date():
    lines = ["- first bullet", "  continued text", "- second bullet"]
    assert context_pack._parse_entries(lines) == [
        "first bullet continued text",
        "second bullet",
    ]
    assert context_pack._entry_date("2026-05-01 decided") == "2026-05-01"
    assert context_pack._entry_date("undated") is None


def test_apply_supersedes_dated_and_undated():
    dated = [
        "2026-02-01 newer supersedes older",
        "2026-01-01 older decision",
    ]
    assert context_pack._apply_supersedes(dated) == [dated[0]]

    undated = ["keep me", "newest supersedes older", "older"]
    assert context_pack._apply_supersedes(undated) == [
        "newest supersedes older",
        "older",
    ]
    assert context_pack._apply_supersedes(["plain one", "plain two"]) == [
        "plain one",
        "plain two",
    ]


def test_select_decisions_returns_empty_on_missing_or_unmatched(tmp_path):
    targets = [{"path": "tools/context_pack.py"}]
    assert context_pack._select_decisions(tmp_path, targets) == []

    memory = tmp_path / ".kilo" / "memory" / "MEMORY.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("## Decisions\n", encoding="utf-8")
    assert context_pack._select_decisions(tmp_path, targets) == []

    memory.write_text(
        "## Decisions\n- unrelated note about widgets\n", encoding="utf-8"
    )
    assert context_pack._select_decisions(tmp_path, targets) == []

    memory.write_text("## Decisions\n- context_pack decision\n", encoding="utf-8")
    assert context_pack._select_decisions(tmp_path, [{"path": ""}]) == []


def test_affected_tests_and_default_verify_edge_paths(monkeypatch):
    assert context_pack._affected_tests([{}]) == [
        "python .github/scripts/checklist.py . --affected"
    ]
    assert context_pack._default_verify([]) == []

    def boom(*_args, **_kwargs):
        raise ImportError("no affected_tests")

    monkeypatch.setattr(context_pack._common, "load_sibling", boom)
    assert context_pack._affected_tests([{"path": "tools/a.py"}]) == [
        "python .github/scripts/checklist.py . --affected"
    ]


def test_trim_sets_trim_note_for_oversized_guards_and_targets():
    huge_guards = {
        "schema": 2,
        "targets": [{"path": "a.py", "intent": "x" * 50}],
        "guards": {"tier": "client", "notes": "g" * 400},
    }
    trimmed = context_pack.trim(huge_guards, max_chars=50)
    assert trimmed["trim_note"] == "guards alone exceed cap"

    huge_target = {
        "schema": 2,
        "targets": [{"path": "a.py", "intent": "t" * 400}],
        "guards": {"tier": "client"},
    }
    trimmed = context_pack.trim(huge_target, max_chars=100)
    assert trimmed["trim_note"] == "still exceeds cap after trimming"


def test_read_ref_falls_back_to_packed_refs_and_errors(tmp_path):
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled\n"
        "^peeled\n"
        "9f9f9f9" + "0" * 33 + " refs/heads/main\n",
        encoding="utf-8",
    )
    assert context_pack._git_state(tmp_path) == ("main", "9f9f9f9")

    # A loose ref that cannot be read and a packed-refs that cannot be read.
    (git / "refs" / "heads" / "main").mkdir()
    (git / "packed-refs").unlink()
    assert context_pack._read_ref(git, "refs/heads/main") is None


def test_git_state_handles_bad_gitdir_pointer(tmp_path):
    git_file = tmp_path / ".git"
    git_file.write_text("not a pointer\n", encoding="utf-8")
    assert context_pack._git_state(tmp_path) == (None, None)

    git_file.write_bytes(b"\xff\xfe\x00")
    assert context_pack._git_state(tmp_path) == (None, None)


def test_git_state_handles_unreadable_head(tmp_path):
    git = tmp_path / ".git"
    (git / "HEAD").mkdir(parents=True)
    assert context_pack._git_state(tmp_path) == (None, None)


def test_git_state_non_head_ref_and_detached_head(tmp_path):
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/tags/v1\n", encoding="utf-8")
    (git / "refs" / "tags").mkdir(parents=True)
    (git / "refs" / "tags" / "v1").write_text("c" * 40 + "\n", encoding="utf-8")
    assert context_pack._git_state(tmp_path) == ("v1", "ccccccc")

    (git / "HEAD").write_text("d" * 40 + "\n", encoding="utf-8")
    assert context_pack._git_state(tmp_path) == (None, "ddddddd")


def test_to_db_row_summary_without_intent():
    row = context_pack.to_db_row({"schema": 2, "targets": [{"path": "a.py"}]})
    assert row["summary"] == "a.py"


def test_handoff_prefix_swallows_an_unexpected_error(monkeypatch, tmp_path):
    def boom(*_args, **_kwargs):
        raise RuntimeError("disk exploded")

    monkeypatch.setattr(context_pack, "read_path", boom)
    assert context_pack.handoff_prefix(None, root=tmp_path) == ""


def test_renderable_rejects_incomplete_pack(tmp_path):
    assert context_pack._renderable({}, tmp_path) is False
    assert (
        context_pack._renderable({"schema": 2, "targets": [{"path": "a"}]}, tmp_path)
        is False
    )
    assert (
        context_pack._renderable(
            {"schema": 2, "branch": "main", "targets": [{"path": "a"}]}, tmp_path
        )
        is False
    )


def test_changed_paths_skips_a_failing_git_call(monkeypatch, tmp_path):
    def boom(*_args, **_kwargs):
        raise OSError("git missing")

    monkeypatch.setattr(context_pack._common, "git_run", boom)
    assert context_pack._changed_paths(tmp_path) == []


def test_cli_stamp_reports_a_write_error(tmp_path, capsys, monkeypatch):
    _fake_git(tmp_path)

    def boom(*_args, **_kwargs):
        raise ValueError("bad pack")

    monkeypatch.setattr(context_pack, "pack", boom)
    code = context_pack.main(
        ["--stamp", "--targets", "tools/a.py", "--root", str(tmp_path)]
    )
    assert code == 1
    assert "cannot write pack" in capsys.readouterr().err


def test_cli_rejects_zero_max_chars(capsys):
    assert context_pack.main(["--render", "--max-chars", "0"]) == 1
    assert "--max-chars must be >= 1" in capsys.readouterr().err


def test_cli_render_swallows_render_errors(tmp_path, capsys, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(context_pack, "read_path", boom)
    assert context_pack.main(["--render", "--root", str(tmp_path)]) == 0
    assert capsys.readouterr().out == ""


def test_cli_read_prints_empty_json_for_missing_file(tmp_path, capsys):
    assert context_pack.main(["--read", "--root", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_cli_write_validates_spec(capsys, tmp_path, monkeypatch):
    assert context_pack.main(["--write", "--root", str(tmp_path)]) == 1
    assert "--write needs --spec FILE" in capsys.readouterr().err

    missing = tmp_path / "missing.json"
    assert (
        context_pack.main(["--write", "--spec", str(missing), "--root", str(tmp_path)])
        == 1
    )
    assert "cannot read spec" in capsys.readouterr().err

    not_obj = tmp_path / "not_obj.json"
    not_obj.write_text("[]", encoding="utf-8")
    assert (
        context_pack.main(["--write", "--spec", str(not_obj), "--root", str(tmp_path)])
        == 1
    )
    assert "must be a JSON object" in capsys.readouterr().err

    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"targets": [{"path": "tools/a.py"}]}), encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("cannot write")

    monkeypatch.setattr(context_pack, "_write_file", boom)
    assert (
        context_pack.main(["--write", "--spec", str(spec), "--root", str(tmp_path)])
        == 1
    )
    assert "cannot write pack" in capsys.readouterr().err


def test_render_handoff_compact_shrinks_bloat():
    long_verify = (
        "python -m pytest " + " ".join(f"tools/test_m{i}.py" for i in range(15)) + " -q"
    )
    packed = {
        "schema": 2,
        "branch": "main",
        "sha": "abc1234",
        "targets": [{"path": "tools/a.py", "lines": [1, 20], "intent": "fix"}],
        "guards": {
            "tier": "client",
            "executor_mode": "on",
            "locked_paths": ["AGENTS.md", "CLAUDE.md", "opencode.json"],
        },
        "decisions": ["**Decision one (2026-12-01):** long prose here..."],
        "verify": [long_verify, "x" * 130],
    }
    full = context_pack.render_handoff(packed)
    compact = context_pack.render_handoff(packed, compact=True)
    assert len(compact) < len(full)
    assert "t: tools/a.py:1-20 fix" in compact
    assert "g: tier=client exec=on" in compact
    assert "decisions:" not in compact
    assert "locked=" not in compact
    assert "more) -q" in compact
    assert "..." in compact


def test_cli_render_compact_flag(tmp_path, capsys):
    _fake_git(tmp_path)
    branch, sha = context_pack._git_state(tmp_path)
    packed = context_pack.pack(
        branch=branch,
        sha=sha,
        targets=[{"path": "tools/a.py", "intent": "check"}],
        decisions=["some settled decision"],
        verify=["pytest -q"],
    )
    context_pack.write(packed, root=tmp_path)
    assert context_pack.main(["--render", "--compact", "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "t: tools/a.py check" in out
    assert "decisions:" not in out


def test_preflight_matches_reject_note_principles_goals_and_failures(tmp_path, capsys):
    research = tmp_path / "docs" / "research"
    research.mkdir(parents=True)
    (research / "2026-12-20-context-pack-cache.md").write_text(
        "# Research: context_pack cache\n\n"
        "- **Date:** 2026-12-20\n"
        "- **Verdict:** reject\n\n"
        "## Verdict and next step\n\n"
        "Rejected global memoization in context_pack because stale keys caused false greens.\n",
        encoding="utf-8",
    )
    (research / "2026-12-21-unrelated-adopt.md").write_text(
        "# Research: billing\n\n- **Verdict:** adopt\n\nAdopted billing.\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "PRINCIPLES.md").write_text(
        "# Design Principles\n\n"
        "## P6 — Token Budget Discipline\n\n"
        "**Rule:** When context_pack overhead grows, compact handoffs.\n"
        "**Because:** keeps prompt tokens low.\n"
        "**Example:** context_pack compact.\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "GOALS.md").write_text(
        "# Project Goals\n\n## Project goals\n\n"
        "### G3 — Lightweight Distribution\n\n"
        "- **Metric:** context_pack pyz size\n"
        "- **Baseline:** 158 KB (measured 2026-12-30)\n"
        "- **Target:** <= 170 KB by v4.7.0\n"
        "- **Guardrail:** 0 third-party imports in context_pack\n"
        "- **Method:** build_pyz.py --check\n",
        encoding="utf-8",
    )
    solocode = tmp_path / ".solocode"
    solocode.mkdir()
    (solocode / "opencode-usage.jsonl").write_text(
        json.dumps(
            {"target": "tools/context_pack.py", "error": "ValueError in context_pack"}
        )
        + "\n",
        encoding="utf-8",
    )

    brief = context_pack.build_preflight(tmp_path, ["tools/context_pack.py"])
    assert len(brief["verdicts"]) == 1
    assert brief["verdicts"][0]["verdict"] == "reject"
    assert [p["id"] for p in brief["principles"]] == ["P6"]
    assert [g["id"] for g in brief["goals"]] == ["G3"]
    assert len(brief["failures"]) == 1

    rendered = context_pack.render_preflight(brief, max_tokens=150)
    assert rendered.startswith("<preflight-brief")
    assert rendered.endswith("</preflight-brief>")
    assert len(rendered) <= 150 * 4
    assert "verdict[reject]" in rendered
    assert "P6:" in rendered
    assert "G3:" in rendered

    assert (
        context_pack.main(
            [
                "--preflight",
                "--targets",
                "tools/context_pack.py",
                "--root",
                str(tmp_path),
            ]
        )
        == 0
    )
    cli_out = capsys.readouterr().out
    assert "<preflight-brief" in cli_out
    assert len(cli_out.strip()) <= 150 * 4


def test_preflight_respects_hard_cap_and_missing_files(tmp_path, capsys):
    # Missing files -> empty output, exit 0, no crash
    brief = context_pack.build_preflight(tmp_path, ["tools/missing.py"])
    assert context_pack.render_preflight(brief) == ""
    assert (
        context_pack.main(
            ["--preflight", "--targets", "tools/missing.py", "--root", str(tmp_path)]
        )
        == 0
    )
    assert capsys.readouterr().out == ""

    # Hard cap <= max_tokens * 4 chars even with long inputs
    (tmp_path / "PRINCIPLES.md").write_text(
        "# P\n\n## P1 — Long Principle\n\n"
        f"**Rule:** context_pack {'word ' * 100}\n**Because:** x\n**Example:** y\n",
        encoding="utf-8",
    )
    long_brief = context_pack.build_preflight(
        tmp_path, ["tools/context_pack.py"], max_tokens=40
    )
    rendered = context_pack.render_preflight(long_brief, max_tokens=40)
    assert len(rendered) <= 40 * 4
    assert rendered.endswith("</preflight-brief>")
