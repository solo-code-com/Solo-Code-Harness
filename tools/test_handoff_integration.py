#!/usr/bin/env python3
"""
Handoff Integration Tests
=========================
One end-to-end loop: the producer writes a schema-2 pack, Python renders it,
the JavaScript reader plans from the same file, and the OpenCode wrapper
prepends the block to a delegated prompt.

The producer is the approved Commit-1 API, `context_pack.pack(...)` followed by
`context_pack.write(...)`. No other entry point is exercised here, so the test
would fail if any link in the chain stopped agreeing with the reference
renderer.

The module skips when `node` is not on PATH, because the JS arm cannot run
without it.

Usage:
    python -m pytest tools/test_handoff_integration.py -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import pytest  # noqa: E402

from tools import context_pack, opencode_delegate  # noqa: E402
from tools import test_opencode_delegate_testkit as delegate_tests  # noqa: E402
from tools.test_opencode_delegate_testkit import (  # noqa: E402
    _registry_into_tmp,  # noqa: F401
    _win_sandbox_unless_a_test_forces_wsl,  # noqa: F401
)

PLUGIN = ".opencode/plugins/harness/handoff-reader.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not on PATH")

DRIVER = """\
import { pathToFileURL } from "node:url"

const [pluginPath, checkpointPath] = process.argv.slice(2)
const reader = await import(pathToFileURL(pluginPath).href)
const pack = reader.readPack(checkpointPath)
const plan = reader.compactionPlan(pack, "main", "abc1234")
process.stdout.write(JSON.stringify({ plan }))
"""


def _repo(tmp_path: Path) -> Path:
    """A workspace whose fake .git resolves main to abc1234, no subprocess."""
    ws = tmp_path / "ws"
    git = ws / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "refs" / "heads" / "main").write_text(
        "abc1234" + "0" * 33 + "\n", encoding="utf-8"
    )
    (ws / "src").mkdir()
    return ws


def _pack(
    ws: Path,
    *,
    sha: str = "abc1234",
    paths: tuple[str, ...] = ("tools/a.py", "tools/b.py"),
) -> dict:
    """Write a schema-2 pack through the producer API and read it back."""
    context_pack.write(
        context_pack.pack(
            branch="main",
            sha=sha,
            targets=[
                {"path": path, "lines": [1, 2], "intent": "step"} for path in paths
            ],
            decisions=["a settled decision"],
            verify=["python -m pytest -q"],
            tier="client",
            executor_mode="on",
            locked_paths=["AGENTS.md"],
        ),
        root=ws,
    )
    return context_pack.read(ws)


def test_write_then_render_is_the_loop(tmp_path, capsys):
    ws = _repo(tmp_path)
    packed = _pack(ws)

    assert packed["schema"] == 2
    assert len(packed["targets"]) == 2

    block = context_pack.handoff_prefix(root=ws)
    assert block.startswith("<handoff")
    assert block.endswith("\n\n")
    assert "tools/a.py" in block
    assert "tools/b.py" in block
    assert "a settled decision" in block

    assert context_pack.main(["--render", "--root", str(ws)]) == 0
    printed = capsys.readouterr().out
    assert printed.strip() == block.strip()


def test_js_plan_matches_python_render(tmp_path):
    ws = _repo(tmp_path)
    packed = _pack(ws)

    driver = tmp_path / "driver.mjs"
    driver.write_text(DRIVER, encoding="utf-8")
    checkpoint = ws / ".solocode" / "context-checkpoint.json"

    proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        [str(NODE), str(driver), str(ROOT / PLUGIN), str(checkpoint)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr.strip()}"

    plan = json.loads(proc.stdout)["plan"]
    assert plan["inject"].strip() == context_pack.render_handoff(packed).strip()
    assert plan["writeFallback"] is False


def test_wrapper_handoff_consumes_the_pack(tmp_path, monkeypatch):
    ws = _repo(tmp_path)
    _pack(ws)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    delegate_tests._reach_the_wrapper(monkeypatch, tmp_path)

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

    prompts: list[str] = []

    def fake_run(**kwargs):
        prompts.append(kwargs["prompt"])
        return delegate_tests._ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    assert opencode_delegate.main(["do it", "--directory", str(ws), "--handoff"]) == 0
    assert len(prompts) == 1
    assert "<handoff" in prompts[0]
    assert "tools/a.py" in prompts[0]
    assert "tools/b.py" in prompts[0]

    _pack(ws, sha="deadbee")

    assert opencode_delegate.main(["do it", "--directory", str(ws), "--handoff"]) == 0
    assert len(prompts) == 2
    assert "<handoff" not in prompts[1]
