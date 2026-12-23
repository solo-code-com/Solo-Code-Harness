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
def test_a_cat_file_failure_is_not_a_finding(tmp_path, monkeypatch):
    """A diff entry whose base version cannot be read is skipped, not reported."""
    root = _git_repo(tmp_path)
    (root / "tests" / "test_existing.py").write_text(
        "def test_ok():\n    assert False\n", encoding="utf-8"
    )

    def fake_run(argv, **_kwargs):
        if "diff" in argv:
            return SimpleNamespace(returncode=0, stdout="tests/test_existing.py\n")
        raise OSError("cat-file is not available")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)

    assert checks.existing_test_issues(root) == []
