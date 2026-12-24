#!/usr/bin/env python3
"""Focused unit tests for tools/_common.py."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import _common  # noqa: E402


def test_sha256_file_matches_hashlib_over_chunk_boundary(tmp_path: Path) -> None:
    data = bytes(range(256)) * 300
    target = tmp_path / "blob.bin"
    target.write_bytes(data)

    assert _common.sha256_file(target) == hashlib.sha256(data).hexdigest()


def test_write_text_atomically_writes_lf_and_leaves_no_temp(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"

    _common.write_text_atomically(target, "first\nsecond\n")

    assert target.read_bytes() == b"first\nsecond\n"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["out.txt"]


def test_write_bytes_atomically_cleans_up_temp_on_replace_error(
    tmp_path: Path, monkeypatch
) -> None:
    target = tmp_path / "out.bin"

    def boom(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(_common.os, "replace", boom)

    with pytest.raises(OSError, match="replace failed"):
        _common.write_bytes_atomically(target, b"payload")

    assert list(tmp_path.iterdir()) == []


def test_write_bytes_atomically_supports_injected_os_module(tmp_path: Path) -> None:
    target = tmp_path / "out.bin"
    replaced: list[tuple[Path, Path]] = []

    class _FakeOs:
        fdopen = staticmethod(_common.os.fdopen)
        fsync = staticmethod(_common.os.fsync)

        @staticmethod
        def replace(src, dst):
            replaced.append((src, dst))
            _common.os.replace(src, dst)

    _common.write_bytes_atomically(target, b"injected", os_module=_FakeOs)

    assert target.read_bytes() == b"injected"
    assert replaced and replaced[0][1] == target
    assert sorted(path.name for path in tmp_path.iterdir()) == ["out.bin"]


def test_load_sibling_returns_a_package_sibling() -> None:
    module = _common.load_sibling("workspace_snapshot", TOOLS)

    assert module.__name__ == "tools.workspace_snapshot"


def test_load_sibling_falls_back_to_a_bare_sibling(tmp_path: Path, monkeypatch) -> None:
    tools_dir = tmp_path / "siblings"
    tools_dir.mkdir()
    (tools_dir / "common_probe_sibling.py").write_text("VALUE = 42\n", encoding="utf-8")
    monkeypatch.setattr(sys, "path", list(sys.path))
    sys.modules.pop("common_probe_sibling", None)
    try:
        module = _common.load_sibling("common_probe_sibling", tools_dir)
        assert module.VALUE == 42
        assert module.__name__ == "common_probe_sibling"
    finally:
        sys.modules.pop("common_probe_sibling", None)


def test_git_run_uses_dash_c_and_returns_completed_process(
    tmp_path: Path, monkeypatch
) -> None:
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(_common.subprocess, "run", fake_run)

    result = _common.git_run(tmp_path, "status", "--porcelain", timeout=7)

    assert result.stdout == "ok"
    assert seen["argv"] == ["git", "-C", str(tmp_path), "status", "--porcelain"]
    assert seen["kwargs"]["timeout"] == 7
    assert seen["kwargs"]["capture_output"] is True
    assert seen["kwargs"]["text"] is True
    assert seen["kwargs"]["check"] is False


def test_git_porcelain_returns_stdout_on_success(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        _common,
        "git_run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=" M a.py\n"),
    )

    assert _common.git_porcelain(tmp_path) == " M a.py\n"


def test_git_porcelain_swallows_failure_and_nonzero_exit(
    tmp_path: Path, monkeypatch
) -> None:
    def boom(*_args, **_kwargs):
        raise OSError("git unavailable")

    monkeypatch.setattr(_common, "git_run", boom)
    assert _common.git_porcelain(tmp_path) == ""

    monkeypatch.setattr(
        _common,
        "git_run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout="ignored"),
    )
    assert _common.git_porcelain(tmp_path) == ""


def test_git_porcelain_swallows_timeout(tmp_path: Path, monkeypatch) -> None:
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=30)

    monkeypatch.setattr(_common, "git_run", timeout)

    assert _common.git_porcelain(tmp_path) == ""
