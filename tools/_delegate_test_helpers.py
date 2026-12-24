#!/usr/bin/env python3
"""
Delegate test helpers — shared support
======================================
Helpers shared by tools/test_opencode_delegate.py,
tools/test_antigravity_delegate.py and tools/test_kilo_cli_delegate.py.

Not collected by pytest (the module name does not start with ``test_``).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import context_pack  # noqa: E402


class _FakeProc:
    """A complete subprocess.Popen stand-in.

    Patching subprocess.Popen is process-wide, and admission reclaim reaches
    subprocess.run through session_registry._is_zombie on POSIX, so the double
    must satisfy run()'s protocol, not only the delegate's communicate() call.
    """

    def __init__(
        self,
        *args,
        stdout="",
        stderr="",
        returncode=0,
        pid=4242,
        timeout=False,
        cmd="opencode",
        **_kwargs,
    ):
        # run() reads process.args when it builds its CompletedProcess.
        self.args = args[0] if args else []
        self.cmd = cmd
        self.pid = pid
        self.returncode = None
        self._stdout = stdout
        self._stderr = stderr
        self._returncode = returncode
        self._timeout = timeout
        self._child_created = True
        self.killed = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def communicate(self, input=None, timeout: int | None = None):
        if self._timeout:
            # One-shot: in a real run the timeout path kills the tree, so the next
            # communicate() returns instead of raising again.
            self._timeout = False
            raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=timeout or 0)
        self.returncode = self._returncode
        return self._stdout, self._stderr

    def poll(self):
        return self._returncode

    def wait(self, timeout=None):
        return self._returncode

    def kill(self):
        self.killed = True


def _usage_rows(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _handoff_repo(root: Path, *, pack_sha: str = "abc1234") -> None:
    """A fake .git at HEAD abc1234 plus a schema-2 pack carrying `pack_sha`."""
    git = root / ".git" / "refs" / "heads"
    git.mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "main").write_text("abc1234" + "0" * 33 + "\n", encoding="utf-8")
    context_pack.write(
        context_pack.pack(
            branch="main",
            sha=pack_sha,
            targets=[{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}],
            decisions=[],
            verify=["cmd"],
            tier="client",
            executor_mode="on",
            locked_paths=[],
        ),
        root=root,
    )


def _control_repo(tmp_path):
    """A git repo whose control file is committed and then left dirty."""
    import subprocess as sp

    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / "sub").mkdir()
    control = repo / "tools" / "guard_rules.py"
    control.write_text("operator\n", encoding="utf-8")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@t.t"],
        ["git", "config", "user.name", "t"],
        ["git", "add", "-A"],
        ["git", "commit", "-qm", "init"],
    ):
        sp.run(cmd, cwd=repo, check=True)  # noqa: S603 - fixed git argv, no shell
    control.write_text("operator edit\n", encoding="utf-8")
    return repo, control
