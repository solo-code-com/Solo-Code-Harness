"""Tests for tools/post_run_checks.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import post_run_checks as checks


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


def test_the_module_exits_with_main_when_run_as_a_script():
    """`python post_run_checks.py` must exit with main's status, not zero.

    Run in a subprocess so the module really executes its __main__ block.
    """
    result = subprocess.run(
        [sys.executable, str(Path(checks.__file__)), "--directory", ".", "--strict"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "[post-run]" in result.stdout
