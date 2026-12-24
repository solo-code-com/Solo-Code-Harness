#!/usr/bin/env python3
"""Shared stdlib-only helpers for the harness tools."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_CREATE_NO_WINDOW = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
)


def load_sibling(name: str, tools_dir: Path | str):
    """Import `name` from `tools_dir`, package form first then bare fallback.

    The package import goes through `__import__("tools", ...)` so tests that
    block the package form exercise the bare fallback, as the original
    `from tools import ...` / `import ...` pairs did.
    """
    tools_path = Path(tools_dir)
    for entry in (str(tools_path.parent), str(tools_path)):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    try:
        package = __import__("tools", fromlist=[name])
        return getattr(package, name)
    except (ImportError, AttributeError):
        return importlib.import_module(name)


def sha256_file(path: Path | str) -> str:
    """Return the sha256 hex digest of a file, read in 64 KB chunks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_bytes_atomically(
    target: Path | str, data: bytes, *, os_module: object | None = None
) -> None:
    """Write `data` to `target` via a temp file in the same directory."""
    target_path = Path(target)
    os_ref = os_module or os
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os_ref.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os_ref.fsync(handle.fileno())
        os_ref.replace(tmp_path, target_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def write_text_atomically(
    target: Path | str, text: str, *, os_module: object | None = None
) -> None:
    """Write UTF-8 `text` to `target` atomically with LF line endings."""
    write_bytes_atomically(target, text.encode("utf-8"), os_module=os_module)


def git_run(root: Path | str, *args: str, timeout: int = 30):
    """Run `git -C root ...` and return the CompletedProcess."""
    return subprocess.run(  # noqa: S603 - fixed git argv, no shell
        ["git", "-C", str(root), *args],  # noqa: S607 - git resolved from PATH
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )


def git_porcelain(root: Path | str) -> str:
    """Return `git status --porcelain` for `root`, or "" on failure."""
    try:
        proc = git_run(root, "status", "--porcelain")
    except (OSError, subprocess.SubprocessError, TypeError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout
