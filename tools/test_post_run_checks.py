"""Tests for tools/post_run_checks.py."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import post_run_checks as checks

#: The existing-test check shells out to git, so it can only run where git exists.
requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not on PATH"
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    )


_TEMPLATE: Path | None = None


@pytest.fixture(autouse=True)
def _template(git_template_repo):
    """Expose the session git template to _git_repo."""
    global _TEMPLATE
    _TEMPLATE = git_template_repo


def _git_repo(tmp_path: Path) -> Path:
    """A real repository whose HEAD already holds `tests/test_existing.py`."""
    if _TEMPLATE is None:
        pytest.skip("git is not available")
    root = tmp_path / "repo"
    shutil.copytree(_TEMPLATE, root)
    (root / "tests").mkdir()
    (root / "tests" / "test_existing.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    _git(root, "add", "tests/test_existing.py")
    _git(root, "commit", "-q", "-m", "baseline")
    return root


def _memory(root: Path, engine: str, name: str, chars: int) -> Path:
    path = root / engine / "memory" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * chars, encoding="utf-8")
    return path


def test_memory_over_the_block_cap_is_still_only_a_warning(tmp_path):
    """A long memory file must not fail an unrelated delegation."""
    _memory(tmp_path, ".kilo", "MEMORY.md", checks.MEMORY_CAP_BLOCK + 1)
    issues = checks.memory_issues(tmp_path)
    assert [i["severity"] for i in issues] == ["warn"]


def test_memory_between_warn_and_block_is_a_warning(tmp_path):
    _memory(tmp_path, ".kilo", "MEMORY.md", checks.MEMORY_CAP_WARN + 1)
    issues = checks.memory_issues(tmp_path)
    assert [i["severity"] for i in issues] == ["warn"]


def test_small_memory_is_silent(tmp_path):
    _memory(tmp_path, ".kilo", "MEMORY.md", 10)
    assert checks.memory_issues(tmp_path) == []


def test_archive_is_exempt_from_the_cap(tmp_path):
    _memory(tmp_path, ".kilo", "decisions-archive.md", checks.MEMORY_CAP_BLOCK * 5)
    assert checks.memory_issues(tmp_path) == []


def test_missing_scanner_is_not_an_error(tmp_path):
    assert checks.secret_issues(tmp_path) == []


def test_failed_scan_is_reported_as_blocking(tmp_path, monkeypatch):
    scanner = tmp_path / checks.SECRET_SCANNER
    scanner.parent.mkdir(parents=True)
    scanner.write_text("# fake\n", encoding="utf-8")
    monkeypatch.setattr(
        checks.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=1, stdout="1 issue(s) found.", stderr=""
        ),
    )
    issues = checks.secret_issues(tmp_path)
    assert issues and issues[0]["severity"] == "block"


def test_strict_exits_three_only_on_a_blocking_finding(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(checks, "collect", lambda root: [])
    assert checks.main(["--directory", str(tmp_path), "--strict"]) == 0

    monkeypatch.setattr(
        checks,
        "collect",
        lambda root: [{"kind": "secret", "severity": "block", "path": str(root)}],
    )
    assert checks.main(["--directory", str(tmp_path), "--strict"]) == 3
    assert "[post-run]" in capsys.readouterr().out


def test_a_memory_file_that_cannot_be_read_is_skipped(tmp_path, monkeypatch):
    """An unreadable memory file must not abort the whole check."""
    _memory(tmp_path, ".kilo", "MEMORY.md", 10)
    original = Path.read_text

    def boom(self, *a, **k):
        if self.name == "MEMORY.md":
            raise OSError("permission denied")
        return original(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", boom)
    assert checks.memory_issues(tmp_path) == []


def test_a_scanner_that_cannot_start_is_not_an_error(tmp_path, monkeypatch):
    """A scanner which raises must read as no findings, not as a block."""
    scanner = tmp_path / checks.SECRET_SCANNER
    scanner.parent.mkdir(parents=True)
    scanner.write_text("# fake\n", encoding="utf-8")

    def boom(*a, **k):
        raise OSError("cannot execute")

    monkeypatch.setattr(checks.subprocess, "run", boom)
    assert checks.secret_issues(tmp_path) == []


def test_a_mocked_popen_raising_type_error_is_not_an_error(tmp_path, monkeypatch):
    """TypeError is caught on purpose: a mocked Popen used to raise it here."""
    scanner = tmp_path / checks.SECRET_SCANNER
    scanner.parent.mkdir(parents=True)
    scanner.write_text("# fake\n", encoding="utf-8")

    def boom(*a, **k):
        raise TypeError("a mocked Popen")

    monkeypatch.setattr(checks.subprocess, "run", boom)
    assert checks.secret_issues(tmp_path) == []


def test_json_output_is_parseable(tmp_path, monkeypatch, capsys):
    """--json must emit one parseable object with the root and the findings."""
    monkeypatch.setattr(checks, "collect", lambda root: [])
    assert checks.main(["--directory", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["issues"] == []
    assert payload["root"].endswith(str(tmp_path.name))


def test_the_module_exits_with_main_when_run_as_a_script(tmp_path):
    """`python post_run_checks.py` must exit with main's status, not zero.

    Run in a subprocess so the module really executes its __main__ block. The
    directory is a throwaway tree on purpose: pointing this at the checkout made
    the test depend on whether the developer had a test file open for editing.
    """
    result = subprocess.run(
        [
            sys.executable,
            str(Path(checks.__file__)),
            "--directory",
            str(tmp_path),
            "--strict",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "[post-run]" in result.stdout


@requires_git
def test_a_brand_new_test_file_is_not_a_finding(tmp_path):
    """Writing a test is the work: a file absent from HEAD must pass, added or not."""
    root = _git_repo(tmp_path)
    (root / "tests" / "test_new.py").write_text(
        "def test_new():\n    assert True\n", encoding="utf-8"
    )

    assert checks.existing_test_issues(root) == []
    assert checks.main(["--directory", str(root), "--strict"]) == 0

    _git(root, "add", "tests/test_new.py")
    assert checks.existing_test_issues(root) == []
    assert checks.main(["--directory", str(root), "--strict"]) == 0


@requires_git
def test_a_committed_test_that_was_modified_is_a_blocking_finding(tmp_path):
    """Weakening an existing test is the failure mode this check exists for."""
    root = _git_repo(tmp_path)
    (root / "tests" / "test_existing.py").write_text(
        "def test_ok():\n    assert False\n", encoding="utf-8"
    )

    issues = checks.existing_test_issues(root)

    assert [issue["kind"] for issue in issues] == ["existing-test-modified"]
    assert [issue["severity"] for issue in issues] == ["block"]
    assert checks.main(["--directory", str(root), "--strict"]) == 3


@requires_git
def test_allow_test_edits_opts_out_of_the_protection(tmp_path):
    """A caller that really means to edit a test can say so explicitly."""
    root = _git_repo(tmp_path)
    (root / "tests" / "test_existing.py").write_text(
        "def test_ok():\n    assert False\n", encoding="utf-8"
    )

    assert (
        checks.main(["--directory", str(root), "--strict", "--allow-test-edits"]) == 0
    )


def test_a_directory_that_is_not_a_git_repo_reports_no_findings(tmp_path):
    """A workspace git cannot read must not raise, and must not block."""
    assert checks.existing_test_issues(tmp_path) == []


@pytest.mark.parametrize(
    "path,expected",
    [
        ("tests/test_a.py", True),
        ("pkg/tests/test_b.py", True),
        ("tools/test_c.py", True),
        ("test_d.py", True),
        ("e_test.py", True),
        ("src/app.test.js", True),
        ("src/app.spec.tsx", True),
        ("tools\\test_win.py", True),
        ("tools/app.py", False),
        ("docs/test_guide.md", False),
        ("src/latest.py", False),
    ],
)
def test_is_test_path_shapes(path, expected):
    """Every documented test shape is recognised, and a lookalike is not."""
    assert checks.is_test_path(path) is expected


@requires_git
def test_a_non_test_change_is_not_a_finding(tmp_path):
    """The diff may name files that are not tests; they must be skipped."""
    root = _git_repo(tmp_path)
    (root / "notes.txt").write_text("first\n", encoding="utf-8")
    _git(root, "add", "notes.txt")
    _git(root, "commit", "-q", "-m", "notes")
    (root / "notes.txt").write_text("second\n", encoding="utf-8")

    assert checks.existing_test_issues(root) == []


def test_a_git_failure_is_not_an_error(tmp_path, monkeypatch):
    """No git on PATH, or a broken repository, must read as no findings."""

    def boom(*_args, **_kwargs):
        raise OSError("git is not available")

    monkeypatch.setattr(checks.subprocess, "run", boom)

    assert checks.existing_test_issues(tmp_path) == []


@requires_git
def test_a_malformed_diff_line_is_not_a_finding(tmp_path, monkeypatch):
    """A diff output line without a status column is skipped, not reported."""
    root = _git_repo(tmp_path)
    (root / "tests" / "test_existing.py").write_text(
        "def test_ok():\n    assert False\n", encoding="utf-8"
    )

    def fake_run(argv, **_kwargs):
        if "diff" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout="tests/test_existing.py\nR100\tmissing-new\nM\ttests/test_existing.py\n",
            )
        raise AssertionError("no second git command should run")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)

    issues = checks.existing_test_issues(root)
    assert [issue["path"] for issue in issues] == ["tests/test_existing.py"]


@requires_git
def test_existing_test_issues_runs_exactly_one_git_command(tmp_path, monkeypatch):
    """The N+1 cat-file loop is gone: one name-status diff answers the question."""
    root = _git_repo(tmp_path)
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="M\ttests/test_existing.py\n")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)

    issues = checks.existing_test_issues(root)
    assert len(calls) == 1
    assert calls[0][-1] == "HEAD"
    assert "--name-status" in calls[0]
    assert "--diff-filter=MDTR" in calls[0]
    assert "cat-file" not in calls[0]
    assert [issue["path"] for issue in issues] == ["tests/test_existing.py"]


@requires_git
def test_an_added_test_in_diff_output_is_not_a_finding(tmp_path, monkeypatch):
    """An added test is filtered out and never becomes a finding."""
    root = _git_repo(tmp_path)
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="A\ttests/test_new.py\n")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)

    assert checks.existing_test_issues(root) == []
    assert len(calls) == 1


@requires_git
def test_a_deleted_existing_test_is_a_blocking_finding(tmp_path):
    """Deleting an existing test is the same bypass as weakening it."""
    root = _git_repo(tmp_path)
    (root / "tests" / "test_existing.py").unlink()

    issues = checks.existing_test_issues(root)

    assert [issue["kind"] for issue in issues] == ["existing-test-modified"]
    assert [issue["path"] for issue in issues] == ["tests/test_existing.py"]
    assert [issue["severity"] for issue in issues] == ["block"]


@requires_git
def test_a_renamed_existing_test_reports_the_new_path(tmp_path):
    """A rename is judged by its new path, which already exists on HEAD."""
    root = _git_repo(tmp_path)
    _git(root, "mv", "tests/test_existing.py", "tests/test_renamed.py")

    issues = checks.existing_test_issues(root)

    assert [issue["kind"] for issue in issues] == ["existing-test-modified"]
    assert [issue["path"] for issue in issues] == ["tests/test_renamed.py"]


def _install_fake_scanner(root: Path) -> Path:
    """Write a scanner stub that logs every scanned path and flags secret.py."""
    scanner = root / checks.SECRET_SCANNER
    scanner.parent.mkdir(parents=True, exist_ok=True)
    scanner.write_text(
        "from pathlib import Path\n"
        "from typing import NamedTuple\n"
        "\n"
        "class Finding(NamedTuple):\n"
        "    path: str\n"
        "    rule_id: str\n"
        "    message: str\n"
        "    kind: str\n"
        "    severity: str\n"
        "    line: int\n"
        "\n"
        "def scan_file(path, strict):\n"
        "    log = Path(__file__).with_name('scan.log')\n"
        "    with open(log, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(str(path) + '\\n')\n"
        "    if Path(path).name == 'secret.py':\n"
        "        return [Finding(str(path), 'secret.test', 'SECRET: test', 'secret', 'high', 1)]\n"
        "    return []\n",
        encoding="utf-8",
    )
    return scanner.with_name("scan.log")


def test_changed_paths_scan_only_changed_existing_files(tmp_path):
    """Only changed files that still exist are scanned, deduped."""
    (tmp_path / "secret.py").write_text("x", encoding="utf-8")
    (tmp_path / "clean.py").write_text("x", encoding="utf-8")
    log = _install_fake_scanner(tmp_path)

    issues = checks.secret_issues(
        tmp_path,
        changed_paths=["secret.py", "clean.py", "secret.py", "deleted.py"],
    )

    scanned = log.read_text(encoding="utf-8").splitlines()
    assert len(scanned) == 2
    assert {Path(p).name for p in scanned} == {"secret.py", "clean.py"}
    assert len(issues) == 1
    issue = issues[0]
    assert issue["kind"] == "secret"
    assert issue["severity"] == "block"
    assert issue["path"].endswith("secret.py")
    assert issue["detail"] == "secret.test"


def test_empty_changed_paths_skip_scanning(tmp_path):
    """An empty delta scans nothing and never touches the scanner."""
    log = _install_fake_scanner(tmp_path)

    assert checks.secret_issues(tmp_path, changed_paths=[]) == []
    assert not log.exists()


def test_missing_scanner_with_changed_paths_is_not_an_error(tmp_path):
    assert checks.secret_issues(tmp_path, changed_paths=["a.py"]) == []


def test_scanner_error_with_changed_paths_is_fail_safe(tmp_path):
    scanner = tmp_path / checks.SECRET_SCANNER
    scanner.parent.mkdir(parents=True)
    scanner.write_text("raise RuntimeError('broken scanner')\n", encoding="utf-8")

    assert checks.secret_issues(tmp_path, changed_paths=["a.py"]) == []


def test_none_changed_paths_keeps_the_full_subprocess_scan(tmp_path, monkeypatch):
    """The default (None) still runs the repository scanner over the whole root."""
    scanner = tmp_path / checks.SECRET_SCANNER
    scanner.parent.mkdir(parents=True)
    scanner.write_text("# fake\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)

    assert checks.secret_issues(tmp_path) == []
    assert calls and calls[0][-1] == str(tmp_path)


def test_changed_flag_reaches_collect(tmp_path, monkeypatch, capsys):
    calls: list[dict] = []

    def fake_collect(root, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(checks, "collect", fake_collect)

    assert checks.main(["--directory", str(tmp_path), "--changed"]) == 0
    assert calls[-1]["changed_paths"] == []

    assert checks.main(["--directory", str(tmp_path), "--changed", "a.py", "b.py"]) == 0
    assert calls[-1]["changed_paths"] == ["a.py", "b.py"]
