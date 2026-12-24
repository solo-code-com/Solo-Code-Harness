#!/usr/bin/env python3
"""
Kilo Handoff Injection Hook Tests
=================================
End-to-end tests for `.kilo/hooks/session/handoff-inject.js`, the Kilo
SessionStart hook. The hook shells out to `tools/context_pack.py --render`, so
these tests drive it exactly as Kilo does -- pipe one JSON object on stdin,
read one JSON object from stdout -- against a throwaway repo with a fake `.git`
and a real schema-2 checkpoint written by `context_pack.write`.

The hook resolves its repo root from its own location, not from the working
directory, so each test copies the hook and the CLI it calls into `tmp_path`.
Nothing here writes into the real `.solocode/`.

The whole module skips when `node` is not on PATH.

Usage:
    python -m pytest tools/test_kilo_handoff_hook.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import context_pack  # noqa: E402
import pytest  # noqa: E402

HOOK = ROOT / ".kilo" / "hooks" / "session" / "handoff-inject.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not on PATH")

FULL_SHA = "a" * 40
SHA = FULL_SHA[:7]


def make_repo(tmp_path: Path) -> Path:
    """A throwaway repo with the hook, the CLI and a matching fake `.git`."""
    hook = tmp_path / ".kilo" / "hooks" / "session" / "handoff-inject.js"
    hook.parent.mkdir(parents=True)
    shutil.copyfile(HOOK, hook)

    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    shutil.copyfile(TOOLS / "context_pack.py", tools_dir / "context_pack.py")
    shutil.copyfile(TOOLS / "_common.py", tools_dir / "_common.py")

    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git_dir / "refs" / "heads" / "main").write_text(FULL_SHA + "\n", encoding="utf-8")
    return hook


def write_checkpoint(root: Path, sha: str = SHA) -> None:
    packed = context_pack.pack(
        branch="main",
        sha=sha,
        targets=[
            {"path": "tools/context_pack.py", "lines": [1, 10], "intent": "handoff"}
        ],
        decisions=[],
        verify=["python -m pytest -q"],
        tier="client",
        executor_mode="on",
        locked_paths=[],
    )
    context_pack.write(packed, root=root)


def run_hook(hook: Path, cwd: Path) -> subprocess.CompletedProcess:
    """Run the hook over one JSON payload and return the finished process."""
    return subprocess.run(
        [str(NODE), str(hook)],
        input=json.dumps({}),
        capture_output=True,
        encoding="utf-8",
        cwd=str(cwd),
        # Pin the interpreter so the hook never depends on PATH resolution.
        env={**os.environ, "PYTHON": sys.executable},
        check=False,
    )


def test_fresh_checkpoint_emits_the_handoff_block(tmp_path):
    hook = make_repo(tmp_path)
    write_checkpoint(tmp_path)

    proc = run_hook(hook, tmp_path)

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    message = json.loads(proc.stdout).get("systemMessage", "")
    assert message.startswith("\n")
    assert "</handoff>" in message


def test_stale_checkpoint_is_silent(tmp_path):
    hook = make_repo(tmp_path)
    write_checkpoint(tmp_path, sha="0" * 7)

    proc = run_hook(hook, tmp_path)

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    assert json.loads(proc.stdout) == {}


def test_missing_checkpoint_is_silent(tmp_path):
    hook = make_repo(tmp_path)

    proc = run_hook(hook, tmp_path)

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    assert json.loads(proc.stdout) == {}


def test_corrupt_checkpoint_is_silent(tmp_path):
    hook = make_repo(tmp_path)
    checkpoint = tmp_path / ".solocode" / "context-checkpoint.json"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text("{not valid json", encoding="utf-8")

    proc = run_hook(hook, tmp_path)

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    assert json.loads(proc.stdout) == {}
