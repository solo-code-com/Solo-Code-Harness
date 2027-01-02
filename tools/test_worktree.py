#!/usr/bin/env python3
"""Tests for tools/worktree.py — git worktree support for delegation."""

from __future__ import annotations

import datetime
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import worktree  # noqa: E402
from worktree import (  # noqa: E402
    VerifyMergeResult,
    Worktree,
    WorktreeError,
    create,
    dirty_paths,
    main,
    make_stamp,
    remove,
    repo_root,
    slugify,
    summary,
    verify_merge,
)

git_required = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not available"
)


def _git_cmd(cwd: Path | None, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if cwd is not None:
        cmd.extend(["-C", str(cwd)])
    cmd.extend(args)
    return subprocess.run(  # noqa: S603, S607
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


_TEMPLATE: Path | None = None


@pytest.fixture(autouse=True)
def _template(git_template_repo):
    """Expose the session git template to init_repo."""
    global _TEMPLATE
    _TEMPLATE = git_template_repo


def init_repo(path: Path) -> Path:
    """Copy the session git template into `path`."""
    if _TEMPLATE is None:
        pytest.skip("git is not available")
    shutil.copytree(_TEMPLATE, path)
    return path


def test_slugify_turns_fix_the_login_bug_into_slug():
    assert slugify("Fix the login bug!") == "fix-the-login-bug"


def test_slugify_returns_task_for_empty_or_punctuation():
    assert slugify("") == "task"
    assert slugify("!@#$%^&*()_+") == "task"
    assert slugify("   ") == "task"


def test_slugify_never_longer_than_limit_for_long_input():
    long_input = " ".join(["word"] * 20)
    result = slugify(long_input, limit=40)
    assert len(result) <= 40
    assert len(slugify(long_input, limit=15)) <= 15


def test_make_stamp_with_fixed_datetime():
    fixed = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
    assert make_stamp(fixed) == "20260102-030405"


@git_required
def test_create_builds_worktree_in_temp_repo(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    wt = create(repo, "my-task")
    assert isinstance(wt, Worktree)
    assert wt.path.exists()
    assert wt.branch.startswith("jev/")
    assert wt.path == (repo / worktree.WORKTREE_ROOT / wt.path.name).resolve()
    proc = _git_cmd(repo, "worktree", "list")
    normalized_output = proc.stdout.replace("\\", "/").lower()
    normalized_path = str(wt.path).replace("\\", "/").lower()
    assert (str(wt.path) in proc.stdout) or (normalized_path in normalized_output)


@git_required
def test_create_twice_same_stamp_raises(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    create(repo, "dup-task", stamp="fixed-stamp")
    with pytest.raises(WorktreeError):
        create(repo, "dup-task", stamp="fixed-stamp")


@git_required
def test_dirty_paths(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    assert dirty_paths(repo) == []
    new_file = repo / "dirty.txt"
    new_file.write_text("dirty content", encoding="utf-8")
    assert "dirty.txt" in dirty_paths(repo)


@git_required
def test_summary_reports_changed_file(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    wt = create(repo, "summary-task")
    change = wt.path / "change.txt"
    change.write_text("some change", encoding="utf-8")
    status = summary(wt.path)
    assert "change.txt" in status


@git_required
def test_remove_deletes_directory(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    wt = create(repo, "remove-task")
    assert wt.path.exists()
    remove(repo, wt.path)
    assert not wt.path.exists()


@git_required
def test_repo_root_finds_root_from_subdirectory(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    sub = repo / "sub" / "nested"
    sub.mkdir(parents=True)
    assert repo_root(sub) == repo.resolve()


@git_required
def test_repo_root_returns_none_outside_repository(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    assert repo_root(outside) is None


def _make_branch_with_file(
    repo: Path, branch: str, rel_path: str, content: str
) -> None:
    base_branch = _git_cmd(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    _git_cmd(repo, "checkout", "-b", branch)
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git_cmd(repo, "add", rel_path)
    _git_cmd(repo, "commit", "-m", f"add {rel_path}")
    _git_cmd(repo, "checkout", base_branch)


def _verify_dirs(repo: Path) -> list[Path]:
    wt_root = repo / worktree.WORKTREE_ROOT
    if not wt_root.exists():
        return []
    return [p for p in wt_root.iterdir() if p.name.startswith("_verify-")]


@git_required
def test_verify_merge_clean_pass_and_cleanup(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    _make_branch_with_file(repo, "feature/ok", "feature.txt", "ok\n")
    (repo / "wip.txt").write_text("keep me\n", encoding="utf-8")
    head_before = _git_cmd(repo, "rev-parse", "HEAD").stdout.strip()
    dirty_before = dirty_paths(repo)

    cmd = [
        sys.executable,
        "-c",
        "import pathlib, sys; sys.exit(0 if pathlib.Path('feature.txt').exists() else 1)",
    ]
    res = verify_merge(repo, "feature/ok", base="HEAD", verify_cmd=cmd)

    assert isinstance(res, VerifyMergeResult)
    assert res.ok is True
    assert res.stage == "passed"
    assert res.returncode == 0
    assert "feature.txt" in res.changed_files
    assert _verify_dirs(repo) == []
    assert _git_cmd(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert dirty_paths(repo) == dirty_before
    assert (
        len(_git_cmd(repo, "worktree", "list", "--porcelain").stdout.split("worktree "))
        - 1
        == 1
    )


@git_required
def test_verify_merge_conflict_cleans_up(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    (repo / "conflict.txt").write_text("init\n", encoding="utf-8")
    _git_cmd(repo, "add", "conflict.txt")
    _git_cmd(repo, "commit", "-m", "base conflict file")
    _make_branch_with_file(repo, "divergent", "conflict.txt", "from branch\n")
    (repo / "conflict.txt").write_text("from base\n", encoding="utf-8")
    _git_cmd(repo, "add", "conflict.txt")
    _git_cmd(repo, "commit", "-m", "base edit")
    head_before = _git_cmd(repo, "rev-parse", "HEAD").stdout.strip()

    res = verify_merge(
        repo,
        "divergent",
        base="HEAD",
        verify_cmd=[sys.executable, "-c", "import sys; sys.exit(0)"],
    )

    assert res.ok is False
    assert res.stage == "merge_conflict"
    assert res.returncode != 0
    assert _verify_dirs(repo) == []
    assert _git_cmd(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert dirty_paths(repo) == []


@git_required
def test_verify_merge_failed_cmd_cleanup_and_keep_on_fail(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    _make_branch_with_file(repo, "fail-branch", "f.txt", "data\n")
    fail_cmd = [sys.executable, "-c", "import sys; print('boom'); sys.exit(1)"]

    res_clean = verify_merge(repo, "fail-branch", base="HEAD", verify_cmd=fail_cmd)
    assert res_clean.ok is False
    assert res_clean.stage == "verify_failed"
    assert res_clean.returncode == 1
    assert "boom" in res_clean.output
    assert _verify_dirs(repo) == []

    res_kept = verify_merge(
        repo, "fail-branch", base="HEAD", verify_cmd=fail_cmd, keep_on_fail=True
    )
    assert res_kept.ok is False
    assert res_kept.stage == "verify_failed"
    kept = _verify_dirs(repo)
    assert len(kept) == 1
    assert "kept worktree:" in res_kept.output
    remove(repo, kept[0], force=True)
    assert _verify_dirs(repo) == []


@git_required
def test_verify_merge_invalid_refs_and_setup_errors(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    assert verify_merge(outside, "HEAD").stage == "setup_error"

    repo = init_repo(tmp_path / "repo")
    _make_branch_with_file(repo, "ok-branch", "ok.txt", "1\n")

    missing = verify_merge(repo, "no-such-branch")
    assert missing.ok is False
    assert missing.stage == "setup_error"
    assert _verify_dirs(repo) == []

    bad_flag = verify_merge(repo, "--invalid-ref")
    assert bad_flag.ok is False
    assert bad_flag.stage == "setup_error"

    empty_cmd = verify_merge(repo, "ok-branch", verify_cmd=[])
    assert empty_cmd.ok is False
    assert empty_cmd.stage == "setup_error"
    assert _verify_dirs(repo) == []

    no_exe = verify_merge(repo, "ok-branch", verify_cmd=["nonexistent_binary_xyz_123"])
    assert no_exe.ok is False
    assert no_exe.stage == "setup_error"
    assert _verify_dirs(repo) == []


@git_required
def test_verify_merge_timeout(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    _make_branch_with_file(repo, "slow", "s.txt", "1\n")
    res = verify_merge(
        repo,
        "slow",
        verify_cmd=[sys.executable, "-c", "import time; time.sleep(5)"],
        timeout=1,
    )
    assert res.ok is False
    assert res.stage == "verify_failed"
    assert res.returncode == 124
    assert "timed out" in res.output
    assert _verify_dirs(repo) == []


@git_required
def test_verify_merge_default_verifier_selection(tmp_path: Path):
    repo = init_repo(tmp_path / "repo")
    _make_branch_with_file(repo, "plain", "a.txt", "1\n")
    no_verifier = verify_merge(repo, "plain")
    assert no_verifier.ok is False
    assert no_verifier.stage == "setup_error"
    assert "--cmd" in no_verifier.output

    _make_branch_with_file(
        repo,
        "with-affected",
        "tools/affected_tests.py",
        "import sys\nsys.exit(0 if '--changed' in sys.argv and '--run' in sys.argv else 1)\n",
    )
    res_affected = verify_merge(repo, "with-affected")
    assert res_affected.ok is True
    assert res_affected.stage == "passed"

    checklist = repo / ".github" / "scripts" / "checklist.py"
    checklist.parent.mkdir(parents=True, exist_ok=True)
    checklist.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
    _git_cmd(repo, "add", ".github/scripts/checklist.py")
    _git_cmd(repo, "commit", "-m", "add checklist")
    res_checklist = verify_merge(repo, "HEAD")
    assert res_checklist.ok is True
    assert res_checklist.stage == "passed"


@git_required
def test_verify_merge_cli_exit_codes_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    repo = init_repo(tmp_path / "repo")
    _make_branch_with_file(repo, "cli-ok", "cli.txt", "ok\n")

    rc_ok = main(
        [
            "verify-merge",
            "cli-ok",
            "--root",
            str(repo),
            "--base",
            "HEAD",
            "--json",
            "--cmd",
            "--",
            sys.executable,
            "-c",
            "print('verified')",
        ]
    )
    assert rc_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ok"] is True
    assert payload_ok["status"] == "ok"
    assert payload_ok["stage"] == "passed"
    assert "cli.txt" in payload_ok["changed_files"]

    rc_plain = main(
        [
            "verify-merge",
            "cli-ok",
            "--root",
            str(repo),
            "--cmd",
            sys.executable,
            "-c",
            "print('plain-ok')",
        ]
    )
    assert rc_plain == 0
    plain_out = capsys.readouterr().out
    assert "status=ok" in plain_out
    assert "stage=passed" in plain_out

    rc_fail = main(
        [
            "verify-merge",
            "cli-ok",
            "--root",
            str(repo),
            "--json",
            "--cmd",
            sys.executable,
            "-c",
            "import sys; print('nope'); sys.exit(1)",
        ]
    )
    assert rc_fail == 1
    captured = capsys.readouterr()
    payload_fail = json.loads(captured.out)
    assert payload_fail["ok"] is False
    assert payload_fail["stage"] == "verify_failed"
    assert "verify_failed" in captured.err


@git_required
def test_cleanup_worktree_fallback_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = init_repo(tmp_path / "repo")
    wt = create(repo, "fallback-task")

    def _boom(*_args, **_kwargs):
        raise WorktreeError("simulated Windows lock")

    monkeypatch.setattr(worktree, "remove", _boom)
    worktree._cleanup_worktree(repo, wt.path)
    assert not wt.path.exists()
