#!/usr/bin/env python3
"""Review receipt tests.

Pin `tools/review_receipt.py`: the same tree hashes identically, content moves
the hash, both thresholds must be met before a receipt is required, a receipt
for a stale tree does not satisfy the check, and a broken git environment, a
corrupt receipt or a policy escaping the repository is an operational failure
(exit 2) rather than a silent pass.

Each test builds its own throwaway git repository, so the gate is measured
against real `git diff --cached` output instead of a stubbed change set.

Usage:
    python -m pytest tools/test_review_receipt.py -q
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "review_receipt.py"

# A binary name that cannot exist; used to prove a missing git is exit 2.
MISSING_GIT = "definitely-not-a-real-git-binary-xyz-12345"

POLICY = {
    "min_changed_files": 2,
    "min_changed_lines": 5,
    "receipt_dir": ".solocode/reviews",
}

# A 30-line threshold pins the line side of the AND: 6 changed lines is far
# below it, so a tree can clear the file count and still be exempt.
AND_POLICY = {
    "min_changed_files": 2,
    "min_changed_lines": 30,
    "receipt_dir": ".solocode/reviews",
}

SHIPPED_POLICY = {
    "min_changed_files": 5,
    "min_changed_lines": 120,
    "receipt_dir": ".solocode/reviews",
}

# A deployed target project: one changed file is enough to require a receipt,
# so a fail-open classify() shows up as "review not required" instead of exit 1.
TARGET_POLICY = {
    "min_changed_files": 1,
    "min_changed_lines": 1,
    "receipt_dir": ".solocode/reviews",
}


RECEIPT_FIELDS = {
    "schema",
    "tree_hash",
    "code_hash",
    "index_tree",
    "guard_hash",
    "guard_files",
    "tests_meta",
    "reviewer",
    "model",
    "rationale",
    "recorded_at",
    "changed_files",
    "changed_lines",
    "tool_version",
}


def _load_tool():
    """Load review_receipt.py by path: tests pass an explicit root, not the repo."""
    spec = importlib.util.spec_from_file_location("review_receipt_under_test", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    )


def _repo(tmp_path: Path, policy: dict | None = None) -> Path:
    """A git repository with two committed code files and a policy file."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tests@example.com")
    _git(root, "config", "user.name", "Review Receipt Tests")

    tools_dir = root / "tools"
    tools_dir.mkdir()
    (tools_dir / "base.py").write_text("one\n", encoding="utf-8")
    (tools_dir / "extra.py").write_text("alpha\n", encoding="utf-8")
    _git(root, "add", "tools/base.py", "tools/extra.py")
    _git(root, "commit", "-q", "-m", "baseline")

    config_dir = tools_dir / "config"
    config_dir.mkdir()
    (config_dir / "review-policy.json").write_text(
        json.dumps(policy or POLICY), encoding="utf-8"
    )
    return root


def _write(root: Path, name: str, text: str) -> None:
    """Write `name` and stage it: the gate hashes the index, so edits must be added."""
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(root, "add", name)


def _target_repo(tmp_path: Path) -> Path:
    """A deployed project: git, a policy, and application code at `src/app.py`.

    Deliberately has no `tools/` directory - the caller moves `POLICY_PATH` to
    the repo root - so nothing this harness classifies by prefix exists. That is
    how a target project looks: the changed files are `src/app.py` and
    `tests/test_app.py`, never harness paths.
    """
    root = tmp_path / "target"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tests@example.com")
    _git(root, "config", "user.name", "Review Receipt Tests")

    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("one\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n", encoding="utf-8"
    )
    _git(root, "add", "src/app.py", "tests/test_app.py")
    _git(root, "commit", "-q", "-m", "baseline")

    (root / "review-policy.json").write_text(
        json.dumps(TARGET_POLICY), encoding="utf-8"
    )
    return root


def _commit(root: Path, name: str, text: str) -> None:
    """Write, stage and commit `name`, so it is tracked before later staging."""
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", f"add {name}")


def _over_threshold(root: Path) -> None:
    """Stage both files with 3 added lines each: 2 files, 6 changed lines."""
    _write(root, "tools/base.py", "one\ntwo\nthree\nfour\n")
    _write(root, "tools/extra.py", "alpha\nbeta\ngamma\ndelta\n")


def _accepted_report(tmp_path: Path) -> Path:
    """Write a minimal review report that passes `review_check.check_file`."""
    report = tmp_path / "accepted_report.txt"
    report.write_text(
        (
            "1. high | code | tools/base.py:2 | missing check\n"
            "  proof: ran python -m pytest -q\n"
            "2. low | feature | typo in comment\n"
            "  proof: inferred\n"
        ),
        encoding="utf-8",
    )
    return report


def _feature_map(root: Path) -> None:
    path = root / "contracts" / "feature-map.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "features": {
                    "demo": {
                        "module": "tools/base.py",
                        "risk": "high",
                        "probes": [
                            {
                                "id": "p1",
                                "command": ["@python", "-c", "raise SystemExit(0)"],
                            }
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def _runtime_config(root: Path, mode: str) -> None:
    path = root / "tools" / "config" / "runtime-gate.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "mode": mode}), encoding="utf-8")


def _runtime_report(root: Path, index_tree: str, ok: bool = True) -> None:
    path = root / ".solocode" / "runtime" / f"{index_tree}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "index_tree": index_tree,
                "summary": {
                    "total": 1,
                    "pass": 1 if ok else 0,
                    "fail": 0 if ok else 1,
                    "ok": ok,
                },
            }
        ),
        encoding="utf-8",
    )


def test_same_tree_hashes_identically(tmp_path: Path) -> None:
    """Measurement is deterministic: two reads of one tree agree."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")

    first = tool.compute_change_set(root)
    second = tool.compute_change_set(root)

    assert first["tree_hash"] == second["tree_hash"]
    assert first["changed_files"] == 1
    assert first["changed_lines"] == 1


def test_content_change_moves_the_hash(tmp_path: Path) -> None:
    """Any diff content change must make the old receipt unusable."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")
    before = tool.compute_change_set(root)["tree_hash"]

    _write(root, "tools/base.py", "one\nthree\n")
    after = tool.compute_change_set(root)["tree_hash"]

    assert before != after


def test_under_threshold_passes_without_receipt(tmp_path: Path, capsys) -> None:
    """BOTH thresholds must be met: one file changed is exempt."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")

    assert tool.main(["verify"], root=root) == 0
    assert "review not required" in capsys.readouterr().out


def test_over_threshold_without_receipt_exits_1(tmp_path: Path, capsys) -> None:
    """Over both thresholds and no receipt: the gate refuses."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    assert tool.main(["verify"], root=root) == 1
    assert "no receipt" in capsys.readouterr().out


def test_file_threshold_alone_does_not_require_receipt(tmp_path: Path, capsys) -> None:
    """AND semantics, file side: 40 changed lines in one file stays exempt."""
    tool = _load_tool()
    root = _repo(tmp_path, AND_POLICY)
    _write(root, "tools/base.py", "one\n" + "added line\n" * 40)

    change = tool.verify(root)
    assert change["changed_files"] == 1
    assert change["changed_lines"] == 40
    assert not change["required"]
    assert tool.main(["verify"], root=root) == 0
    assert "review not required" in capsys.readouterr().out


def test_line_threshold_alone_does_not_require_receipt(tmp_path: Path, capsys) -> None:
    """AND semantics, line side: two files with 4 changed lines stays exempt."""
    tool = _load_tool()
    root = _repo(tmp_path, AND_POLICY)
    _write(root, "tools/base.py", "one\ntwo\nthree\n")
    _write(root, "tools/extra.py", "alpha\nbeta\ngamma\n")

    change = tool.verify(root)
    assert change["changed_files"] == 2
    assert change["changed_lines"] == 4
    assert not change["required"]
    assert tool.main(["verify"], root=root) == 0
    assert "review not required" in capsys.readouterr().out


def test_both_thresholds_met_without_receipt_exits_1(tmp_path: Path, capsys) -> None:
    """AND semantics, both sides: 2 files and 40 changed lines refuses."""
    tool = _load_tool()
    root = _repo(tmp_path, AND_POLICY)
    _write(root, "tools/base.py", "one\n" + "added line\n" * 20)
    _write(root, "tools/extra.py", "alpha\n" + "added line\n" * 20)

    change = tool.verify(root)
    assert change["changed_files"] == 2
    assert change["changed_lines"] == 40
    assert change["required"]
    assert tool.main(["verify"], root=root) == 1
    assert "no receipt" in capsys.readouterr().out


def test_record_then_verify_exits_0(tmp_path: Path) -> None:
    """A receipt for this tree satisfies the gate."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    path, receipt = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    assert path.is_file()
    assert path.name == f"{receipt['tree_hash']}.json"
    assert tool.main(["verify"], root=root) == 0


def test_stale_receipt_does_not_satisfy(tmp_path: Path, capsys) -> None:
    """A receipt written before a later edit must not pass the gate."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    stale, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    _write(root, "tools/base.py", "one\nedited after review\nthree\nfour\n")

    assert stale.is_file()
    assert tool.main(["verify"], root=root) == 1
    assert "no receipt" in capsys.readouterr().out


def test_corrupt_receipt_exits_2(tmp_path: Path, capsys) -> None:
    """Invalid JSON at this tree's receipt path is an operational failure."""
    tool = _load_tool()
    root = _repo(tmp_path, AND_POLICY)
    _write(root, "tools/base.py", "one\n" + "added line\n" * 20)
    _write(root, "tools/extra.py", "alpha\n" + "added line\n" * 20)
    tree_hash = str(tool.compute_change_set(root)["tree_hash"])

    receipt_dir = root / str(AND_POLICY["receipt_dir"])
    receipt_dir.mkdir(parents=True)
    (receipt_dir / f"{tree_hash}.json").write_text("{not json", encoding="utf-8")

    assert tool.main(["verify"], root=root) == 2
    assert "receipt unreadable" in capsys.readouterr().err


def test_receipt_schema_boolean_exits_2(tmp_path: Path, capsys) -> None:
    """`True == 1` in Python, so the schema check must reject the type."""
    tool = _load_tool()
    root = _repo(tmp_path, AND_POLICY)
    _write(root, "tools/base.py", "one\n" + "added line\n" * 20)
    _write(root, "tools/extra.py", "alpha\n" + "added line\n" * 20)
    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["schema"] = True
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")

    assert tool.main(["verify"], root=root) == 2
    assert "receipt is corrupt" in capsys.readouterr().err


def test_git_unavailable_exits_2(tmp_path: Path, capsys) -> None:
    """A missing git binary is an operational failure, never a pass."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    assert tool.main(["verify"], root=root, git=MISSING_GIT) == 2
    assert "git is not available" in capsys.readouterr().err


def test_not_a_git_repo_exits_2(capsys) -> None:
    """A directory that is not a repository reports exit 2, not a clean pass.

    Built outside the repo on purpose: a directory nested inside this checkout
    still resolves to this repository when git walks up for a `.git` directory.
    """
    tool = _load_tool()
    with tempfile.TemporaryDirectory() as raw:
        plain = Path(raw) / "plain"
        config_dir = plain / "tools" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "review-policy.json").write_text(
            json.dumps(POLICY), encoding="utf-8"
        )

        assert tool.main(["verify"], root=plain) == 2
    assert "git diff failed" in capsys.readouterr().err


def test_receipt_dir_outside_repository_exits_2(tmp_path: Path, capsys) -> None:
    """A policy pointing outside the repository is rejected, never followed."""
    tool = _load_tool()
    root = _repo(tmp_path, dict(POLICY, receipt_dir="../outside-reviews"))

    assert tool.main(["verify"], root=root) == 2
    assert "must stay inside the repository" in capsys.readouterr().err


def test_receipt_json_has_exactly_the_documented_fields(tmp_path: Path) -> None:
    """The receipt shape is a contract: extra or missing keys are drift."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    stored = json.loads(path.read_text(encoding="utf-8"))

    assert set(stored) == RECEIPT_FIELDS | {"findings"}
    assert stored["schema"] == 3
    assert isinstance(stored["schema"], int) and not isinstance(stored["schema"], bool)
    assert len(stored["tree_hash"]) == 64
    assert stored["code_hash"] == stored["tree_hash"]
    assert len(stored["guard_hash"]) == 64
    assert stored["tests_meta"] == {}
    assert stored["reviewer"] == "codex"
    assert stored["model"] == "gpt-6.1-sol"
    assert stored["rationale"] == ""
    assert stored["changed_files"] == 2
    assert stored["changed_lines"] == 6
    assert stored["tool_version"] == tool.TOOL_VERSION
    assert stored["recorded_at"].endswith("Z")
    assert datetime.fromisoformat(stored["recorded_at"].replace("Z", "+00:00"))


def _advisory_rows(tool, root: Path) -> list[dict]:
    """Read the advisory log written under `root` into a list of row dicts."""
    path = root / tool.ADVISORY_LOG
    if not path.is_file():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def test_advisory_required_without_receipt_exits_0(tmp_path: Path, capsys) -> None:
    """Advisory never blocks: required + missing still exits 0 and logs one row."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    assert tool.main(["verify", "--advisory"], root=root) == 0

    rows = _advisory_rows(tool, root)
    assert len(rows) == 1
    assert rows[0]["required"] is True
    assert rows[0]["had_receipt"] is False
    assert rows[0]["error"] is None
    assert "review required" in capsys.readouterr().err


def test_advisory_under_threshold_exits_0(tmp_path: Path, capsys) -> None:
    """Under threshold: exits 0, logs required false, and stays silent."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")

    assert tool.main(["verify", "--advisory"], root=root) == 0

    rows = _advisory_rows(tool, root)
    assert len(rows) == 1
    assert rows[0]["required"] is False
    assert capsys.readouterr().err == ""


def test_advisory_git_unavailable_exits_0(tmp_path: Path, capsys) -> None:
    """A broken git environment is an error row, not a non-zero exit."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    assert tool.main(["verify", "--advisory"], root=root, git=MISSING_GIT) == 0

    rows = _advisory_rows(tool, root)
    assert len(rows) == 1
    assert rows[0]["error"] is not None
    assert "git is not available" in rows[0]["error"]
    assert capsys.readouterr().err == ""


def test_advisory_second_run_appends(tmp_path: Path) -> None:
    """Each run appends a row; the log is never replaced."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    assert tool.main(["verify", "--advisory"], root=root) == 0
    assert tool.main(["verify", "--advisory"], root=root) == 0

    assert len(_advisory_rows(tool, root)) == 2


def test_advisory_stats_counts_rows_and_ratio(tmp_path: Path, capsys) -> None:
    """stats reads the log: two rows, one required, ratio one half."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    assert tool.main(["verify", "--advisory"], root=root) == 0

    _write(root, "tools/base.py", "one\n")
    assert tool.main(["verify", "--advisory"], root=root) == 0

    assert tool.main(["stats"], root=root) == 0
    out = capsys.readouterr().out
    assert "total runs: 2" in out
    assert "required: 1" in out
    assert "required without receipt: 1" in out
    assert "ratio: 0.5" in out


def test_with_advisory_logs_one_row_and_exits_with_verify_code(
    tmp_path: Path, capsys
) -> None:
    """One run yields both outcomes: one advisory row and the real verify exit."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    assert tool.main(["verify", "--with-advisory"], root=root) == 1

    rows = _advisory_rows(tool, root)
    assert len(rows) == 1
    assert rows[0]["required"] is True
    assert rows[0]["had_receipt"] is False
    assert rows[0]["error"] is None
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 1
    assert payload["verify"]["exit_code"] == 1
    assert payload["advisory"]["row"] == rows[0]
    assert "review required" in payload["advisory"]["message"]


def test_with_advisory_under_threshold_exits_0_and_logs_one_row(
    tmp_path: Path, capsys
) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")

    assert tool.main(["verify", "--with-advisory"], root=root) == 0

    rows = _advisory_rows(tool, root)
    assert len(rows) == 1
    assert rows[0]["required"] is False
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 0
    assert payload["advisory"]["message"] is None


def test_with_advisory_receipt_error_logs_error_row_and_exits_2(
    tmp_path: Path, capsys
) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    assert tool.main(["verify", "--with-advisory"], root=root, git=MISSING_GIT) == 2

    rows = _advisory_rows(tool, root)
    assert len(rows) == 1
    assert rows[0]["error"] is not None
    assert "git is not available" in rows[0]["error"]
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 2
    assert payload["verify"] is None
    assert "git is not available" in payload["error"]


def test_advisory_and_with_advisory_together_exit_2(tmp_path: Path, capsys) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)

    assert tool.main(["verify", "--advisory", "--with-advisory"], root=root) == 2
    assert "mutually exclusive" in capsys.readouterr().err
    assert _advisory_rows(tool, root) == []


def test_advisory_stats_missing_log_prints_zeros(tmp_path: Path, capsys) -> None:
    """No log yet: stats prints zeros and exits 0."""
    tool = _load_tool()
    root = _repo(tmp_path)

    assert tool.main(["stats"], root=root) == 0
    out = capsys.readouterr().out
    assert "total runs: 0" in out
    assert "ratio: 0.0" in out
    assert "most recent required-without-receipt: never" in out


def test_unstaged_edit_does_not_move_hash_or_counts(tmp_path: Path) -> None:
    """Only the index is hashed: an unstaged edit leaves hash and counts alone."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")  # staged: 1 file, 1 line
    staged = tool.compute_change_set(root)

    # Unstaged edit on top of the staged tree: invisible to git diff --cached.
    (root / "tools/base.py").write_text("one\ntwo\nthree\nunstaged\n", encoding="utf-8")
    after = tool.compute_change_set(root)

    assert after["tree_hash"] == staged["tree_hash"]
    assert after["changed_files"] == staged["changed_files"] == 1
    assert after["changed_lines"] == staged["changed_lines"] == 1


def test_staging_same_content_twice_yields_same_hash(tmp_path: Path) -> None:
    """Staging is idempotent: re-adding identical bytes keeps the hash."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")
    first = tool.compute_change_set(root)

    _git(root, "add", "tools/base.py")
    second = tool.compute_change_set(root)

    assert first["tree_hash"] == second["tree_hash"]


def test_staging_moves_hash_but_unstaged_edit_does_not(tmp_path: Path) -> None:
    """Index semantics in both directions: staging moves the hash, an unstaged
    edit on top of the staged tree does not."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")  # staged: 1 file, 1 line
    staged = tool.compute_change_set(root)["tree_hash"]

    # Unstaged edit: invisible to `git diff --cached`, so the hash stays put.
    (root / "tools/base.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    unstaged = tool.compute_change_set(root)["tree_hash"]
    assert unstaged == staged

    # Stage that edit: the index changes, so the hash moves.
    _git(root, "add", "tools/base.py")
    restaged = tool.compute_change_set(root)["tree_hash"]
    assert restaged != staged


def test_stage_after_receipt_moves_hash_and_verify_exits_1(
    tmp_path: Path, capsys
) -> None:
    """A receipt survives an unstaged edit but not the staged edit that follows.

    The intermediate assertion - hash unchanged while the edit is still
    unstaged - is what pins index semantics: hashing `git diff HEAD` would move
    the hash on that unstaged edit alone, so the later exit-1 would pass for the
    wrong reason.
    """
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    _, receipt = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    staged_hash = receipt["tree_hash"]

    # Edit again, still unstaged: the index is untouched, so the receipt fits.
    (root / "tools/base.py").write_text(
        "one\ntwo\nthree\nfour\nfive\n", encoding="utf-8"
    )
    assert tool.compute_change_set(root)["tree_hash"] == staged_hash

    # Stage that edit: the hash moves and the old receipt no longer matches.
    _git(root, "add", "tools/base.py")
    assert tool.compute_change_set(root)["tree_hash"] != staged_hash
    assert tool.main(["verify"], root=root) == 1
    assert "no receipt" in capsys.readouterr().out


def test_five_files_ten_lines_not_required(tmp_path: Path, capsys) -> None:
    """AND at the shipped numbers, line side: 5 files but 10 lines stays exempt."""
    tool = _load_tool()
    root = _repo(tmp_path, SHIPPED_POLICY)
    for i in range(1, 6):
        _write(root, f"tools/f{i}.py", "line 1\nline 2\n")

    change = tool.verify(root)
    assert change["changed_files"] == 5
    assert change["changed_lines"] == 10
    assert not change["required"]
    assert tool.main(["verify"], root=root) == 0
    assert "review not required" in capsys.readouterr().out


def test_three_files_two_hundred_lines_not_required(tmp_path: Path, capsys) -> None:
    """AND at the shipped numbers, file side: 3 files with 200 lines stays exempt."""
    tool = _load_tool()
    root = _repo(tmp_path, SHIPPED_POLICY)
    _write(root, "tools/a.py", "".join(f"line {i}\n" for i in range(1, 101)))
    _write(root, "tools/b.py", "".join(f"line {i}\n" for i in range(1, 61)))
    _write(root, "tools/c.py", "".join(f"line {i}\n" for i in range(1, 41)))

    change = tool.verify(root)
    assert change["changed_files"] == 3
    assert change["changed_lines"] == 200
    assert not change["required"]
    assert tool.main(["verify"], root=root) == 0
    assert "review not required" in capsys.readouterr().out


def test_five_files_one_hundred_twenty_lines_required(tmp_path: Path, capsys) -> None:
    """AND at the shipped numbers, both sides: 5 files and 120 lines refuses."""
    tool = _load_tool()
    root = _repo(tmp_path, SHIPPED_POLICY)
    for i in range(1, 6):
        _write(root, f"tools/f{i}.py", "".join(f"line {j}\n" for j in range(1, 25)))

    change = tool.verify(root)
    assert change["changed_files"] == 5
    assert change["changed_lines"] == 120
    assert change["required"]
    assert tool.main(["verify"], root=root) == 1
    assert "no receipt" in capsys.readouterr().out


def test_record_then_add_file_past_threshold_exits_1(tmp_path: Path, capsys) -> None:
    """A receipt for a staged tree survives until one more staged file lands."""
    tool = _load_tool()
    root = _repo(tmp_path, SHIPPED_POLICY)
    for i in range(1, 6):
        _write(root, f"tools/f{i}.py", "".join(f"line {j}\n" for j in range(1, 25)))

    path, receipt = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    assert path.is_file()
    assert tool.main(["verify"], root=root) == 0

    _write(root, "tools/f6.py", "line 1\n")
    assert tool.main(["verify"], root=root) == 1
    assert "no receipt" in capsys.readouterr().out


def test_tree_hash_differs_for_two_invalid_utf8_patches(tmp_path: Path) -> None:
    """The hash covers raw bytes, not lossy-decoded text.

    Both patches decode to the same U+FFFD under errors="replace"; hashing the
    decoded text would make two distinct trees hash identically.
    """
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    tool = _load_tool()
    root = _repo(tmp_path)
    path = root / "tools/base.py"

    path.write_bytes(b"line\xffend\n")
    _git(root, "add", "tools/base.py")
    first = tool.compute_change_set(root)["tree_hash"]

    path.write_bytes(b"line\xfeend\n")
    _git(root, "add", "tools/base.py")
    second = tool.compute_change_set(root)["tree_hash"]

    assert first != second


def test_policy_with_a_bom_loads(tmp_path: Path) -> None:
    """A BOM is platform noise, so it must not turn a valid policy into exit 2.

    harness_fingerprint.canonical_bytes strips the BOM, so the policy loader
    reading utf-8-sig keeps the fingerprint's "unchanged" claim honest.
    """
    tool = _load_tool()
    root = _repo(tmp_path)
    policy_path = root / tool.POLICY_PATH
    policy_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(POLICY).encode("utf-8"))

    assert tool.load_policy(root) == POLICY


# --- rationale ---------------------------------------------------------------

RATIONALE_POLICY = dict(POLICY, require_rationale=True)


def test_record_with_rationale_stores_it(tmp_path: Path) -> None:
    """The rationale is stored verbatim beside the tree it explains."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    path, receipt = tool.record_receipt(
        "codex",
        "gpt-6.1-sol",
        root,
        rationale="contract change, tests cover it",
        findings_path=_accepted_report(tmp_path),
    )

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["rationale"] == "contract change, tests cover it"
    assert receipt["rationale"] == "contract change, tests cover it"


def test_cli_record_accepts_rationale_flag(tmp_path: Path) -> None:
    """`record --rationale` is the CLI path a requiring policy needs."""
    tool = _load_tool()
    root = _repo(tmp_path, RATIONALE_POLICY)
    _over_threshold(root)
    report = _accepted_report(tmp_path)

    assert (
        tool.main(
            [
                "record",
                "--reviewer",
                "codex",
                "--model",
                "gpt-6.1-sol",
                "--rationale",
                "reviewed end to end",
                "--findings",
                str(report),
            ],
            root=root,
        )
        == 0
    )
    assert tool.main(["verify"], root=root) == 0


def test_empty_rationale_passes_when_policy_does_not_require_it(
    tmp_path: Path,
) -> None:
    """Default policy keeps today's behaviour: no rationale is needed."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    assert tool.main(["verify"], root=root) == 0


def test_required_rationale_missing_exits_1(tmp_path: Path, capsys) -> None:
    """Policy true + empty rationale is UNVERIFIED, naming the flag to use."""
    tool = _load_tool()
    root = _repo(tmp_path, RATIONALE_POLICY)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    assert tool.main(["verify"], root=root) == 1
    assert "--rationale" in capsys.readouterr().out


def test_required_rationale_present_exits_0(tmp_path: Path) -> None:
    tool = _load_tool()
    root = _repo(tmp_path, RATIONALE_POLICY)
    _over_threshold(root)
    tool.record_receipt(
        "codex",
        "gpt-6.1-sol",
        root,
        rationale="reviewed the diff end to end",
        findings_path=_accepted_report(tmp_path),
    )

    assert tool.main(["verify"], root=root) == 0


def test_old_receipt_without_rationale_key_is_tolerated(tmp_path: Path) -> None:
    """A receipt written before the field existed is missing, not corrupt."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.pop("rationale")
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")

    assert tool.main(["verify"], root=root) == 0


# --- findings gate -----------------------------------------------------------


def test_record_with_accepted_findings_writes_counts_and_sha256(
    tmp_path: Path,
) -> None:
    """10. `record --findings` with an accepted report writes counts and sha256."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    report = tmp_path / "accepted_report.txt"
    report_text = (
        "1. high | code | tools/base.py:2 | missing check\n"
        "  proof: ran python -m pytest -q\n"
        "2. low | feature | typo in comment\n"
        "  proof: inferred\n"
    )
    report.write_text(report_text, encoding="utf-8")
    expected_sha = hashlib.sha256(report.read_bytes()).hexdigest()

    assert (
        tool.main(
            [
                "record",
                "--reviewer",
                "codex",
                "--model",
                "gpt-6.1-sol",
                "--findings",
                str(report),
            ],
            root=root,
        )
        == 0
    )

    tree_hash = str(tool.compute_change_set(root)["tree_hash"])
    receipt_file = root / str(POLICY["receipt_dir"]) / f"{tree_hash}.json"
    assert receipt_file.is_file()
    stored = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert stored["findings"] == {
        "total": 2,
        "verified": 1,
        "read": 0,
        "inferred": 1,
        "sha256": expected_sha,
    }
    assert tool.main(["verify"], root=root) == 0


def test_record_with_rejected_findings_writes_nothing_and_returns_2(
    tmp_path: Path, capsys
) -> None:
    """11. `record --findings` with a rejected report writes nothing and exits 2."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    report = tmp_path / "rejected_report.txt"
    report.write_text(
        (
            "3. high | code | tools/base.py:2 | unverified claim\n"
            "  proof: read tools/base.py:1-4\n"
        ),
        encoding="utf-8",
    )

    rc = tool.main(
        [
            "record",
            "--reviewer",
            "codex",
            "--model",
            "gpt-6.1-sol",
            "--findings",
            str(report),
        ],
        root=root,
    )

    assert rc == 2
    err = capsys.readouterr().err
    assert "3" in err
    assert "rejected" in err
    receipt_dir = root / str(POLICY["receipt_dir"])
    assert not receipt_dir.exists() or list(receipt_dir.glob("*.json")) == []


def test_large_change_without_findings_raises_and_writes_nothing(
    tmp_path: Path, capsys
) -> None:
    """A large change without --findings raises ReceiptError and writes no file."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    with pytest.raises(tool.ReceiptError) as excinfo:
        tool.record_receipt("codex", "gpt-6.1-sol", root)

    msg = str(excinfo.value)
    assert "large" in msg
    assert "2 file(s)" in msg
    assert "6 changed line(s)" in msg
    assert "--findings" in msg
    assert "reviewer" in msg

    assert (
        tool.main(
            ["record", "--reviewer", "codex", "--model", "gpt-6.1-sol"], root=root
        )
        == 2
    )
    assert "large" in capsys.readouterr().err

    receipt_dir = root / str(POLICY["receipt_dir"])
    assert not receipt_dir.exists() or list(receipt_dir.glob("*.json")) == []


def test_large_change_with_accepted_report_writes_counts(tmp_path: Path) -> None:
    """A large change with an accepted findings report writes a receipt with counts."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    report = _accepted_report(tmp_path)

    path, receipt = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=report
    )

    assert path.is_file()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["findings"] == stored["findings"]
    assert stored["findings"]["total"] == 2
    assert stored["findings"]["verified"] == 1
    assert stored["findings"]["read"] == 0
    assert stored["findings"]["inferred"] == 1


def test_small_change_without_findings_still_writes_receipt(tmp_path: Path) -> None:
    """A change below threshold keeps writing a receipt when --findings is omitted."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")

    path, receipt = tool.record_receipt("codex", "gpt-6.1-sol", root)

    assert path.is_file()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored) == RECEIPT_FIELDS
    assert "findings" not in receipt
    assert tool.main(["verify"], root=root) == 0


def test_small_change_with_findings_writes_counts(tmp_path: Path) -> None:
    """A change below threshold with --findings still validates and stores counts."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/base.py", "one\ntwo\n")
    report = _accepted_report(tmp_path)

    path, receipt = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=report
    )

    assert path.is_file()
    assert receipt["findings"]["total"] == 2
    assert tool.main(["verify"], root=root) == 0


def test_verify_large_change_receipt_without_findings_not_ok(
    tmp_path: Path, capsys
) -> None:
    """A receipt for a large change without a findings block is not valid."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.pop("findings")
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")

    decision = tool.verify(root)
    assert decision["exit_code"] == 1
    assert decision["receipt"] is None
    assert "predates the findings requirement" in decision["reason"]
    assert "--findings" in decision["reason"]

    assert tool.main(["verify"], root=root) == 1
    assert "predates the findings requirement" in capsys.readouterr().out


def test_verify_large_change_receipt_with_non_integer_findings_not_ok(
    tmp_path: Path,
) -> None:
    """A findings block with non-integer counts (e.g. bool) is not accepted."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["findings"]["verified"] = True
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")

    decision = tool.verify(root)
    assert decision["exit_code"] == 1
    assert decision["receipt"] is None
    assert "predates the findings requirement" in decision["reason"]


def test_verify_large_change_receipt_with_findings_ok(tmp_path: Path) -> None:
    """A receipt for a large change carrying integer findings counts passes verify."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    decision = tool.verify(root)
    assert decision["exit_code"] == 0
    assert decision["receipt"] is not None
    assert tool.main(["verify"], root=root) == 0


# --- runtime evidence --------------------------------------------------------


def test_verify_accepts_a_schema_two_receipt(tmp_path: Path) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["schema"] = 2
    stored.pop("index_tree", None)
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
    assert tool.main(["verify"], root=root) == 0


def test_verify_rejects_schema_three_without_index_tree(tmp_path: Path) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["index_tree"] = ""
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")
    assert tool.main(["verify"], root=root) == 2


def test_verify_runtime_absent_without_feature_map(tmp_path: Path) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    result = tool.verify(root)
    assert result["runtime"]["status"] == "absent"
    assert "runtime" not in result["reason"]
    assert tool.main(["verify"], root=root) == 0


def test_verify_runtime_advisory_fails_open(tmp_path: Path) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    _feature_map(root)
    result = tool.verify(root)
    assert result["runtime"]["status"] == "fail"
    assert "runtime advisory" in result["reason"]
    assert tool.main(["verify"], root=root) == 0


def test_verify_runtime_enforce_blocks_without_report(tmp_path: Path) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    _feature_map(root)
    _runtime_config(root, "enforce")
    result = tool.verify(root)
    assert result["exit_code"] == 1
    assert "runtime evidence not satisfied" in result["reason"]
    assert tool.main(["verify"], root=root) == 1


def test_verify_runtime_enforce_passes_with_report(tmp_path: Path) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    _feature_map(root)
    _runtime_config(root, "enforce")
    index_tree = tool.runtime_probe.current_index_tree(root)
    _runtime_report(root, index_tree)
    assert tool.main(["verify"], root=root) == 0


def test_runtime_evidence_reports_index_tree_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _feature_map(root)
    monkeypatch.setattr(
        tool.runtime_probe, "current_index_tree", lambda *a, **k: "cafebabe"
    )
    status, reason, _ = tool._runtime_evidence(root, {"index_tree": "deadbeef"}, "git")
    assert status == "fail"
    assert "does not match" in reason


def test_record_without_index_tree_raises(tmp_path: Path, monkeypatch) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)

    def _boom(*a, **k):
        raise RuntimeError("no git")

    monkeypatch.setattr(tool.runtime_probe, "current_index_tree", _boom)
    with pytest.raises(tool.ReceiptError):
        tool.record_receipt(
            "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
        )


def test_runtime_evidence_error_when_index_tree_unreadable(
    tmp_path: Path, monkeypatch
) -> None:
    tool = _load_tool()
    root = _repo(tmp_path)
    _feature_map(root)

    def _boom(*a, **k):
        raise RuntimeError("no git")

    monkeypatch.setattr(tool.runtime_probe, "current_index_tree", _boom)
    status, reason, _ = tool._runtime_evidence(root, {}, "git")
    assert status == "error"
    assert "no git" in reason


# --- code-only hash, guard set and test strength -----------------------------


def test_classify_covers_guard_code_test_and_other() -> None:
    """The route decides what a receipt covers, so pin all four buckets."""
    tool = _load_tool()
    assert tool.classify("tools/test_guard_x.py") == "guard"
    assert tool.classify("tools/test_review_pack.py") == "test"
    assert tool.classify("tools/config/review-policy.json") == "code"
    assert tool.classify(".harness.lock") == "other"
    assert tool.classify("docs/x.md") == "other"


def test_classify_defaults_to_code_outside_the_harness() -> None:
    """Fail closed: only the four explicit exceptions stay out of the tree hash.

    The gate ships into target projects, where the application is at
    `src/app.py`, `app/models.py` or `package.json`. A fail-open default would
    route every one of those to `other`, measure zero files, and silently stop
    requiring a review - so everything not on the ignore list is `code`.
    """
    tool = _load_tool()
    assert tool.classify("src/app.py") == "code"
    assert tool.classify("app/models.py") == "code"
    assert tool.classify("package.json") == "code"
    assert tool.classify("AGENTS.md") == "code"
    assert tool.classify(".kilo/skill/x/SKILL.md") == "code"
    assert tool.classify("docs/guide.md") == "other"
    assert tool.classify(".kilo/memory/MEMORY.md") == "other"
    assert tool.classify(".solocode/reviews/x.json") == "other"
    assert tool.classify(".harness.lock") == "other"


def test_target_repo_code_change_invalidates_receipt(tmp_path: Path, capsys) -> None:
    """The gate must fire on application code, not only on harness paths.

    While classify() defaults to `other`, every path here is ignored: the change
    measures 0 files, no receipt is required, and verify() exits 0 whatever
    changed. This is the regression a target project would have hit.
    """
    tool = _load_tool()
    # The policy sits at the repo root so the fixture keeps its "no tools/" shape.
    tool.POLICY_PATH = Path("review-policy.json")
    root = _target_repo(tmp_path)

    _write(root, "src/app.py", "one\ntwo\nthree\n")
    assert tool.verify(root)["changed_files"] == 1
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    assert tool.main(["verify"], root=root) == 0

    # A second staged edit to the same application file moves the code hash.
    _write(root, "src/app.py", "one\ntwo\nedited after review\n")
    assert tool.main(["verify"], root=root) == 1
    assert "no receipt" in capsys.readouterr().out


def test_target_repo_test_only_change_keeps_receipt(tmp_path: Path) -> None:
    """In a target project, a `test_*.py` edit is `test`: it cannot move the hash."""
    tool = _load_tool()
    tool.POLICY_PATH = Path("review-policy.json")
    root = _target_repo(tmp_path)

    _write(root, "src/app.py", "one\ntwo\nthree\n")
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    assert tool.main(["verify"], root=root) == 0

    _write(
        root,
        "tests/test_app.py",
        "def test_one():\n    assert True\n    assert 1 + 1 == 2\n",
    )

    assert tool.main(["verify"], root=root) == 0


def test_target_repo_memory_only_change_keeps_receipt(tmp_path: Path) -> None:
    """`.kilo/memory/` is an explicit exception: local notes cannot weaken code."""
    tool = _load_tool()
    tool.POLICY_PATH = Path("review-policy.json")
    root = _target_repo(tmp_path)

    _write(root, "src/app.py", "one\ntwo\nthree\n")
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )
    assert tool.main(["verify"], root=root) == 0

    _write(root, ".kilo/memory/MEMORY.md", "a note taken after the review\n")

    assert tool.classify(".kilo/memory/MEMORY.md") == "other"
    assert tool.main(["verify"], root=root) == 0


def test_test_only_staged_change_keeps_receipt(tmp_path: Path) -> None:
    """A test edit cannot move the code hash, so the receipt still fits."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _commit(root, "tools/test_sample.py", "def test_one():\n    assert True\n")
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    _write(
        root,
        "tools/test_sample.py",
        "def test_one():\n    assert True\n    assert 1 + 1 == 2\n",
    )

    assert tool.verify(root)["required"] is True
    assert tool.main(["verify"], root=root) == 0


def test_harness_lock_only_staged_change_keeps_receipt(tmp_path: Path) -> None:
    """A lockfile edit is `other`: it cannot move the code hash."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    _write(root, ".harness.lock", "regenerated\n")

    assert tool.main(["verify"], root=root) == 0


def test_guard_edit_invalidates_and_names_the_file(tmp_path: Path, capsys) -> None:
    """A guard file decides what the gate enforces, so editing one re-opens review."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    _write(
        root,
        "tools/test_adversarial_harness.py",
        "def test_guard():\n    assert True\n",
    )

    assert tool.main(["verify"], root=root) == 1
    assert "tools/test_adversarial_harness.py" in capsys.readouterr().out


def test_removing_assert_from_test_file_invalidates_receipt(
    tmp_path: Path, capsys
) -> None:
    """Weakening a test is exactly what a review receipt must catch."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _commit(
        root,
        "tools/test_sample.py",
        "def test_one():\n    assert True\n    assert 1 == 1\n",
    )
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    _write(root, "tools/test_sample.py", "def test_one():\n    assert True\n")

    assert tool.main(["verify"], root=root) == 1
    assert "tools/test_sample.py" in capsys.readouterr().out


def test_adding_assert_to_test_file_keeps_receipt(tmp_path: Path) -> None:
    """More asserts is stronger, never weaker: the receipt still fits."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _commit(root, "tools/test_sample.py", "def test_one():\n    assert True\n")
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    _write(
        root,
        "tools/test_sample.py",
        "def test_one():\n    assert True\n    assert 1 == 1\n",
    )

    assert tool.main(["verify"], root=root) == 0


def test_deleting_test_file_invalidates_receipt(tmp_path: Path, capsys) -> None:
    """A recorded test that is gone cannot vouch for anything."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _commit(root, "tools/test_sample.py", "def test_one():\n    assert True\n")
    _over_threshold(root)
    tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    _git(root, "rm", "-q", "tools/test_sample.py")

    assert tool.main(["verify"], root=root) == 1
    assert "tools/test_sample.py" in capsys.readouterr().out


def test_schema_one_receipt_is_absent_and_says_record_again(
    tmp_path: Path, capsys
) -> None:
    """An older receipt cannot be checked for guards or tests: absent, not corrupt."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _over_threshold(root)
    path, _ = tool.record_receipt(
        "codex", "gpt-6.1-sol", root, findings_path=_accepted_report(tmp_path)
    )

    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["schema"] = 1
    path.write_text(json.dumps(stored, indent=2) + "\n", encoding="utf-8")

    assert tool.main(["verify"], root=root) == 1
    out = capsys.readouterr().out
    assert "predates the format" in out
    assert "recorded again" in out


def test_threshold_counts_code_files_only(tmp_path: Path, capsys) -> None:
    """Four code files plus ten test files must not cross the five-file threshold."""
    tool = _load_tool()
    root = _repo(tmp_path, SHIPPED_POLICY)
    for i in range(1, 11):
        _write(root, f"tools/test_bulk{i}.py", "def test_x():\n    assert True\n")
    for i in range(1, 5):
        _write(root, f"tools/mod{i}.py", "".join(f"line {j}\n" for j in range(1, 41)))

    change = tool.verify(root)
    assert change["changed_files"] == 4
    assert not change["required"]
    assert tool.main(["verify"], root=root) == 0
    assert "review not required" in capsys.readouterr().out


def test_tests_meta_counts_tests_and_asserts(tmp_path: Path) -> None:
    """`tests_meta` measures module-level tests and every assert with ast."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(
        root,
        "tools/test_counted.py",
        "def test_a():\n    assert True\n    assert 1 == 1\n\n"
        "async def test_b():\n    assert 2 == 2\n    assert 3 == 3\n    assert 4 == 4\n",
    )

    meta = tool.tests_meta(root)["tools/test_counted.py"]

    assert (meta["tests"], meta["asserts"]) == (2, 5)


def test_tests_meta_syntax_error_reads_as_weakened(tmp_path: Path) -> None:
    """A file that cannot be parsed fails closed as (-1, -1)."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _write(root, "tools/test_broken.py", "def test_x(:\n")

    meta = tool.tests_meta(root)["tools/test_broken.py"]

    assert (meta["tests"], meta["asserts"]) == (-1, -1)


def test_tests_meta_counts_methods_inside_a_class(tmp_path):
    """A class-based test method is a test; losing one must move the count."""
    tool = _load_tool()
    root = _target_repo(tmp_path)
    body = (
        "class TestThing:\n"
        "    def test_a(self):\n"
        "        assert True\n"
        "\n"
        "    def test_b(self):\n"
        "        assert True\n"
        "\n"
        "\n"
        "def test_c():\n"
        "    assert True\n"
    )
    (root / "tests" / "test_cls.py").write_text(body, encoding="utf-8")
    _git(root, "add", "tests/test_cls.py")

    meta = tool.tests_meta(root)

    assert meta["tests/test_cls.py"]["tests"] == 3
    assert meta["tests/test_cls.py"]["asserts"] == 3


def test_a_rename_of_a_test_file_stays_out_of_the_code_set(tmp_path):
    """Both sides of a rename are test files, so neither enters the code set."""
    tool = _load_tool()
    root = _target_repo(tmp_path)
    body = "".join(f"def test_{index}():\n    assert True\n\n" for index in range(6))
    (root / "tests" / "test_app.py").write_text(body, encoding="utf-8")
    _git(root, "commit", "-q", "-am", "grow test_app")
    _git(root, "mv", "tests/test_app.py", "tests/test_renamed.py")
    (root / "tests" / "test_renamed.py").write_text(
        body + "def test_extra():\n    assert True\n", encoding="utf-8"
    )
    _git(root, "add", "tests")

    change = tool.compute_change_set(root)

    assert change["changed_lines"] == 0
    assert change["changed_files"] == 0


def test_a_rename_into_docs_is_measured_as_a_code_deletion(tmp_path: Path) -> None:
    """Moving code out of the code set must still count the lines it removes."""
    tool = _load_tool()
    root = _repo(tmp_path)
    (root / "docs").mkdir()
    _git(root, "mv", "tools/base.py", "docs/base.md")

    change = tool.compute_change_set(root)

    assert change["changed_files"] == 1
    assert change["changed_lines"] == 1
    assert change["code_files"] == ["tools/base.py"]


def test_a_non_ascii_path_change_moves_the_tree_hash(tmp_path: Path) -> None:
    """A quoted path matches no file: the hash must still see the content."""
    tool = _load_tool()
    root = _repo(tmp_path)
    name = "tools/caf\u00e9.py"
    _write(root, name, "x = 1\n")
    first = tool.compute_change_set(root)["tree_hash"]

    _write(root, name, "x = 2\n")
    second = tool.compute_change_set(root)["tree_hash"]

    assert first != second


def test_tests_meta_reads_a_non_ascii_test_file(tmp_path: Path) -> None:
    """A test file whose name is not ASCII must still be counted."""
    tool = _load_tool()
    root = _repo(tmp_path)
    name = "tests/test_caf\u00e9.py"
    _commit(root, name, "def test_one():\n    assert True\n")

    meta = tool.tests_meta(root)

    assert meta[name]["tests"] == 1


def test_a_guard_prefixed_file_that_is_not_python_moves_the_guard_hash(
    tmp_path: Path,
) -> None:
    """classify and the guard set must agree on what a guard file is."""
    tool = _load_tool()
    root = _repo(tmp_path)
    _commit(root, "tools/test_guard_notes.txt", "v1\n")
    before = tool.guard_hash(root)

    _write(root, "tools/test_guard_notes.txt", "v2\n")

    assert tool.guard_hash(root) != before


FIXTURE_IDENTITIES = ("tests@example.com", "t@example.com", "test@example.com")


def test_this_repository_carries_no_fixture_identity() -> None:
    """A test-fixture identity must never become the author of a real commit.

    tools/test_*.py build throwaway repos and set a local `user.email` inside
    them. When that same value ends up in THIS repository's `.git/config`, every
    later commit silently inherits it - which is exactly what happened: nine
    commits were authored by a fixture before it was noticed. Every git config
    write in the suite is already fenced with `cwd=` or `-C`, so a value here can
    only come from a hand-run command or a new test that forgot the fence.

    A missing key is the healthy state: git then falls back to the global
    identity, which belongs to the developer and not to this project.
    """
    local = Path(__file__).resolve().parent.parent

    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "config", "--local", "--get-regexp", r"^user\."],
        cwd=local,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    offending = [
        line.strip()
        for line in (result.stdout or "").splitlines()
        if any(fixture in line for fixture in FIXTURE_IDENTITIES)
    ]

    assert not offending, (
        "this repository overrides its git identity with a test fixture: "
        f"{offending}. Run `git config --local --unset user.email` (and user.name) "
        "so commits inherit the developer's global identity."
    )


if __name__ == "__main__":
    sys.exit("Run with: python -m pytest tools/test_review_receipt.py -q")
