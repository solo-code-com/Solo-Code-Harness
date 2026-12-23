#!/usr/bin/env python3
"""
OpenCode Delegate — shared test support
=======================================
Fixtures and helpers shared by tools/test_opencode_delegate.py,
tools/test_opencode_delegate_wsl.py and tools/test_opencode_delegate_cascade.py.

Not collected by pytest (the module name does not start with ``test_``).
"""

from __future__ import annotations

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

import session_registry  # noqa: E402

from tools import opencode_delegate  # noqa: E402

#: Captured before any fixture replaces it, so one test can call the real arm.
_REAL_RUN_KILO_FALLBACK = opencode_delegate._run_kilo_fallback


@pytest.fixture(autouse=True)
def no_real_kilo_arm(monkeypatch):
    """Keep every test single-arm unless it opts in.

    The cascade spawns tools/kilo_cli_delegate.py, and that wrapper can start a
    Kilo server when --ensure-server is in play. A test that merely exercises an
    error path must not do that, so the arm is replaced by a spy that records the
    call and reports the arm unavailable. Tests that need a result patch over it.
    """
    calls: list[str] = []

    def spy(prompt, _args, *extra, **kw):
        calls.append(prompt)
        return None

    monkeypatch.setattr(opencode_delegate, "_run_kilo_fallback", spy)
    return calls


@pytest.fixture(autouse=True)
def _registry_into_tmp(tmp_path, monkeypatch):
    """No unit test may write session records into the repo's .solocode/."""
    monkeypatch.setattr(session_registry, "SESSION_DIR", tmp_path)


@pytest.fixture(autouse=True)
def _win_sandbox_unless_a_test_forces_wsl(monkeypatch):
    """`auto` must not probe the real WSL install unless a test asks it to."""
    real_which = shutil.which
    monkeypatch.setattr(
        opencode_delegate.shutil,
        "which",
        lambda name: None if name in ("wsl", "wsl.exe") else real_which(name),
    )


@pytest.fixture(autouse=True)
def _stub_post_run_checks(request, monkeypatch):
    """Keep tests from running the real post-run checks.

    A test that specializes in post_run_checks opts out by requesting the
    ``real_post_run_checks`` fixture.
    """
    if "real_post_run_checks" in request.fixturenames:
        return
    modules: list[object] = []
    try:
        import post_run_checks as top_level

        modules.append(top_level)
    except ImportError:  # pragma: no cover - script-dir import path
        pass
    try:
        from tools import post_run_checks as packaged

        modules.append(packaged)
    except ImportError:  # pragma: no cover - defensive
        pass
    for module in modules:
        monkeypatch.setattr(module, "main", lambda _argv=None: 0, raising=False)


@pytest.fixture
def real_post_run_checks():
    """Opt out of _stub_post_run_checks for tests that exercise the checker."""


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
        **_kwargs,
    ):
        # run() reads process.args when it builds its CompletedProcess.
        self.args = args[0] if args else []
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
            raise subprocess.TimeoutExpired(cmd="opencode", timeout=timeout or 0)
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


# ── post-run scope report ────────────────────────────────────────────────────


def _reach_the_wrapper(monkeypatch, tmp_path):
    """main() without .env, a real binary, or a repo-local usage log."""
    monkeypatch.setattr(
        opencode_delegate, "USAGE_LOG", tmp_path / "opencode-usage.jsonl"
    )
    monkeypatch.setattr(opencode_delegate, "find_opencode_binary", lambda: "opencode")
    monkeypatch.setattr(opencode_delegate, "_load_project_env", lambda: None)
    monkeypatch.setattr(
        opencode_delegate,
        "resolve_model",
        lambda **kw: kw.get("model") or opencode_delegate.DEFAULT_MODEL,
    )


def _ok_result() -> dict:
    return {
        "text": "PONG",
        "events": [],
        "session_id": None,
        "tokens": None,
        "cost": None,
        "error": None,
    }


def _scope_argv(ws: Path) -> list[str]:
    # Single arm: these tests exercise the OpenCode path itself, and a cascade
    # would spawn the real Kilo wrapper on every error case they cover.
    return [
        "do it",
        "--no-guardrail",
        "--cascade",
        "off",
        "--directory",
        str(ws / "src"),
    ]
