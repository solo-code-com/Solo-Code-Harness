#!/usr/bin/env python3
"""test_task_receipt.py — unit tests for task receipt recorder and formatter."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tools import task_receipt

ROOT = Path(__file__).resolve().parent.parent


def _stub_git(monkeypatch) -> None:
    """Keep a test off git entirely: no `status --porcelain`, no `diff --stat`."""
    monkeypatch.setattr(
        task_receipt, "_git_status_porcelain", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(task_receipt, "_git_diff_stat", lambda *args, **kwargs: "")


def test_record_task_receipt_creates_json_and_md(tmp_path: Path, monkeypatch):
    _stub_git(monkeypatch)
    receipt_dir = tmp_path / "receipts"
    path = task_receipt.record_task_receipt(
        task="Add feature X",
        worker="opencode",
        model="deepseek-v4.1",
        allowed_directory="tools",
        status="VERIFIED",
        run_id="test1234",
        verifications=[{"command": "pytest", "exit_code": 0, "note": "30 passed"}],
        receipt_dir=receipt_dir,
        root=tmp_path,
    )

    assert path.is_file()
    assert path.suffix == ".json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["task"] == "Add feature X"
    assert data["worker"] == "opencode"
    assert data["status"] == "VERIFIED"
    assert data["run_id"] == "test1234"
    assert len(data["verifications"]) == 1

    # Check companion markdown
    md_files = list(receipt_dir.glob("*.md"))
    assert len(md_files) == 1
    md_text = md_files[0].read_text(encoding="utf-8")
    assert "# Task Receipt: test1234 [PASS]" in md_text
    assert "Add feature X" in md_text
    assert "`pytest` -> **PASS**" in md_text


def test_list_receipts_reads_all(tmp_path: Path, monkeypatch):
    _stub_git(monkeypatch)
    receipt_dir = tmp_path / "receipts"
    task_receipt.record_task_receipt(
        "task 1", "opencode", "m1", receipt_dir=receipt_dir, root=tmp_path
    )
    task_receipt.record_task_receipt(
        "task 2", "codex", "m2", receipt_dir=receipt_dir, root=tmp_path
    )

    receipts = task_receipt.list_receipts(receipt_dir)
    assert len(receipts) == 2
    tasks = {r["task"] for r in receipts}
    assert tasks == {"task 1", "task 2"}


def test_cli_record_and_show(tmp_path: Path, monkeypatch, capsys):
    receipt_dir = tmp_path / "receipts"
    monkeypatch.setattr(task_receipt, "DEFAULT_RECEIPT_DIR", receipt_dir)
    # main() passes no root down to record_task_receipt, so stub the two git
    # probes here too: this test is about the record/list/show round trip, not
    # about whatever this checkout happens to have modified.
    _stub_git(monkeypatch)

    # CLI record
    exit_code = task_receipt.main(
        [
            "record",
            "--task",
            "CLI Task",
            "--worker",
            "codex",
            "--model",
            "gpt-6.1",
            "--status",
            "VERIFIED",
            "--run-id",
            "cli01",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr().out
    assert "Receipt recorded:" in captured

    # CLI list
    exit_code = task_receipt.main(["list"])
    assert exit_code == 0
    list_out = capsys.readouterr().out
    assert "cli01" in list_out
    assert "worker=codex" in list_out

    # CLI show
    exit_code = task_receipt.main(["show", "cli01"])
    assert exit_code == 0
    show_out = capsys.readouterr().out
    assert "Task Receipt: cli01" in show_out
    assert "CLI Task" in show_out


def test_git_helpers_return_empty_when_git_cannot_run(monkeypatch):
    """A missing git binary is an empty receipt section, not a crash."""

    def boom(*_args, **_kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(task_receipt.subprocess, "run", boom)

    assert task_receipt._git_diff_stat() == ""
    assert task_receipt._git_status_porcelain() == []


def test_git_helpers_parse_a_successful_run(monkeypatch):
    """A successful run is parsed from stdout; the diffstat loses its newline."""

    class _CleanRun:
        returncode = 0
        stdout = " M tools/task_receipt.py\n\n?? tools/new.py\n"

    monkeypatch.setattr(
        task_receipt.subprocess, "run", lambda *args, **kwargs: _CleanRun()
    )

    assert task_receipt._git_status_porcelain() == [
        "M tools/task_receipt.py",
        "?? tools/new.py",
    ]
    assert task_receipt._git_diff_stat() == "M tools/task_receipt.py\n\n?? tools/new.py"


def test_markdown_says_when_nothing_changed():
    text = task_receipt.format_receipt_markdown(
        {"run_id": "r1", "status": "PENDING", "changed_files": []}
    )

    assert "*(No workspace files modified)*" in text


def test_markdown_lists_modified_paths_and_diffstat():
    changed_files = ["tools/task_receipt.py", "tools/test_task_receipt.py"]
    diffstat = "2 files changed, 4 insertions(+), 1 deletion(-)"

    text = task_receipt.format_receipt_markdown(
        {
            "run_id": "r2",
            "status": "VERIFIED",
            "task": "Cover the changed-files and diffstat branches",
            "changed_files": changed_files,
            "diffstat": diffstat,
        }
    )

    assert "### Modified Paths:" in text
    for changed_file in changed_files:
        assert f"- `{changed_file}`" in text
    assert "### Diffstat:" in text
    assert diffstat in text


def test_list_receipts_ignores_a_missing_dir_and_bad_json(tmp_path):
    assert task_receipt.list_receipts(tmp_path / "absent") == []

    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    (receipt_dir / "broken.json").write_text("{not json", encoding="utf-8")

    assert task_receipt.list_receipts(receipt_dir) == []


def test_cli_list_with_no_receipts(monkeypatch, capsys):
    """`list` prints a sentence, not an empty screen, when nothing was recorded."""
    monkeypatch.setattr(task_receipt, "list_receipts", lambda: [])

    assert task_receipt.main(["list"]) == 0
    assert "No task receipts found." in capsys.readouterr().out


def test_cli_show_with_an_unknown_run_id(monkeypatch, capsys):
    """`show` names the miss on stderr and exits 1, so a script can branch on it."""
    monkeypatch.setattr(task_receipt, "list_receipts", lambda: [])

    assert task_receipt.main(["show", "missing-id"]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_without_a_command_prints_help(capsys):
    assert task_receipt.main([]) == 0
    assert "usage:" in capsys.readouterr().out.lower()


def test_module_entry_point_exits_through_main(monkeypatch):
    import runpy

    monkeypatch.setattr(sys, "argv", ["task_receipt.py"])

    with pytest.raises(SystemExit) as exc_info:
        runpy.run_path(str(ROOT / "tools" / "task_receipt.py"), run_name="__main__")

    assert exc_info.value.code == 0


def test_find_scope_violations_reads_porcelain_entries():
    allowed = ["tools/a.py", "tools/b.py"]

    # Status prefixes, `??`, a Windows separator and a quoted name all fold.
    assert (
        task_receipt.find_scope_violations(
            ["M tools/a.py", "?? tools/b.py", "tools\\a.py", 'M "tools/a.py"'], allowed
        )
        == []
    )
    assert task_receipt.find_scope_violations(
        ["M tools/a.py", "?? tools/c.py"], allowed
    ) == ["tools/c.py"]
    assert task_receipt.find_scope_violations(
        ["R  tools/old.py -> tools/new.py"], ["tools/new.py"]
    ) == ["tools/old.py"]
    assert task_receipt.find_scope_violations(["M ./tools/a.py"], ["tools/a.py"]) == []
    assert task_receipt.find_scope_violations(["tools/a.py"], ["./tools/a.py"]) == []


def test_find_scope_violations_keeps_a_quoted_name_holding_the_arrow_together():
    """The arrow inside a quoted name is content, not a rename separator."""
    assert task_receipt.find_scope_violations(
        ['R  "tools/a -> b.py" -> tools/new.py'], ["tools/new.py"]
    ) == ["tools/a -> b.py"]


def test_record_task_receipt_flags_a_scope_violation(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        task_receipt,
        "_git_status_porcelain",
        lambda *args, **kwargs: ["M tools/other.py"],
    )
    monkeypatch.setattr(task_receipt, "_git_diff_stat", lambda *args, **kwargs: "")
    receipt_dir = tmp_path / "receipts"

    path = task_receipt.record_task_receipt(
        task="Stay inside the declared files",
        worker="opencode",
        model="deepseek-v4.1",
        status="VERIFIED",
        allowed_files=["tools/task_receipt.py"],
        run_id="scope0001",
        receipt_dir=receipt_dir,
        root=tmp_path,
    )

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "SCOPE_VIOLATION"
    assert data["allowed_files"] == ["tools/task_receipt.py"]
    assert data["scope_violations"] == ["tools/other.py"]
    md_text = path.with_suffix(".md").read_text(encoding="utf-8")
    assert "### Scope Violations:" in md_text
    assert "- `tools/other.py`" in md_text


def test_record_task_receipt_keeps_verified_when_scope_is_clean(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(
        task_receipt,
        "_git_status_porcelain",
        lambda *args, **kwargs: ["M tools/task_receipt.py"],
    )
    monkeypatch.setattr(task_receipt, "_git_diff_stat", lambda *args, **kwargs: "")

    path = task_receipt.record_task_receipt(
        task="Stay inside the declared files",
        worker="opencode",
        model="deepseek-v4.1",
        status="VERIFIED",
        allowed_files=["tools/task_receipt.py"],
        run_id="scope0002",
        receipt_dir=tmp_path / "receipts",
        root=tmp_path,
    )

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "VERIFIED"
    assert data["scope_violations"] == []
    assert "### Scope Violations:" not in path.with_suffix(".md").read_text(
        encoding="utf-8"
    )


def test_record_task_receipt_leaves_a_failed_status_alone(tmp_path: Path, monkeypatch):
    """FAILED already says more than SCOPE_VIOLATION: the run did not finish."""
    monkeypatch.setattr(
        task_receipt,
        "_git_status_porcelain",
        lambda *args, **kwargs: ["M tools/other.py"],
    )
    monkeypatch.setattr(task_receipt, "_git_diff_stat", lambda *args, **kwargs: "")

    path = task_receipt.record_task_receipt(
        task="Fail outside scope",
        worker="opencode",
        model="deepseek-v4.1",
        status="FAILED",
        allowed_files=["tools/task_receipt.py"],
        run_id="scope0003",
        receipt_dir=tmp_path / "receipts",
        root=tmp_path,
    )

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "FAILED"
    assert data["scope_violations"] == ["tools/other.py"]


def test_record_task_receipt_records_rejected_attempts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        task_receipt,
        "_git_status_porcelain",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(task_receipt, "_git_diff_stat", lambda *args, **kwargs: "")

    path = task_receipt.record_task_receipt(
        task="Do not retry a rejected approach",
        worker="opencode",
        model="deepseek-v4.1",
        rejected_attempts=["try A", "  ", "try B"],
        run_id="scope0004",
        receipt_dir=tmp_path / "receipts",
        root=tmp_path,
    )

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["rejected_attempts"] == ["try A", "try B"]
    md_text = path.with_suffix(".md").read_text(encoding="utf-8")
    assert "## 4. Rejected Attempts" in md_text
    assert "- try A" in md_text
    assert "- try B" in md_text


def test_record_task_receipt_without_the_new_arguments_is_unchanged(
    tmp_path: Path, monkeypatch
):
    """An old caller gets the old receipt: no new keys, no new headings."""
    monkeypatch.setattr(
        task_receipt, "_git_status_porcelain", lambda *args, **kwargs: []
    )
    monkeypatch.setattr(task_receipt, "_git_diff_stat", lambda *args, **kwargs: "")

    path = task_receipt.record_task_receipt(
        task="Plain receipt",
        worker="opencode",
        model="deepseek-v4.1",
        receipt_dir=tmp_path / "receipts",
        root=tmp_path,
    )

    data = json.loads(path.read_text(encoding="utf-8"))
    assert "allowed_files" not in data
    assert "scope_violations" not in data
    assert "rejected_attempts" not in data
    md_text = path.with_suffix(".md").read_text(encoding="utf-8")
    assert "### Scope Violations:" not in md_text
    assert "## 4. Rejected Attempts" not in md_text


def test_cli_record_with_allowed_file_and_rejected_attempt(
    tmp_path: Path, monkeypatch, capsys
):
    receipt_dir = tmp_path / "receipts"
    monkeypatch.setattr(task_receipt, "DEFAULT_RECEIPT_DIR", receipt_dir)
    _stub_git(monkeypatch)
    monkeypatch.setattr(
        task_receipt,
        "_git_status_porcelain",
        lambda *args, **kwargs: ["?? tools/other.py"],
    )

    exit_code = task_receipt.main(
        [
            "record",
            "--task",
            "Scoped CLI task",
            "--worker",
            "codex",
            "--model",
            "gpt-6.1",
            "--allowed-file",
            "tools/a.py",
            "--rejected",
            "try-A",
            "--run-id",
            "cli02",
        ]
    )
    assert exit_code == 0
    capsys.readouterr()

    data = json.loads(next(receipt_dir.glob("*.json")).read_text(encoding="utf-8"))
    assert data["allowed_files"] == ["tools/a.py"]
    assert data["scope_violations"] == ["tools/other.py"]
    assert data["rejected_attempts"] == ["try-A"]

    assert task_receipt.main(["show", "cli02"]) == 0
    show_out = capsys.readouterr().out
    assert "### Scope Violations:" in show_out
    assert "## 4. Rejected Attempts" in show_out
