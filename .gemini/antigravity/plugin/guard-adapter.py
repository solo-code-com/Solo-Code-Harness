#!/usr/bin/env python3
"""Thin Antigravity CLI hook adapter delegating to repo `tools/guard_hook.py`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    cwd_hook = Path.cwd() / "tools" / "guard_hook.py"
    repo_hook = Path(__file__).resolve().parents[3] / "tools" / "guard_hook.py"
    hook = cwd_hook if cwd_hook.is_file() else repo_hook
    if not hook.is_file():
        return 0
    raw_stdin = sys.stdin.buffer.read()
    proc = subprocess.run(  # noqa: S603 - fixed local hook path
        [sys.executable, str(hook)],
        input=raw_stdin,
        check=False,
    )
    return int(proc.returncode)


if __name__ == "__main__":
    sys.exit(main())
