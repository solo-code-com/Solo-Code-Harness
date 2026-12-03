#!/usr/bin/env python3
"""
Kilo Skill Router Hook Tests
============================
End-to-end tests for `.kilo/hooks/session/skill-router-hint.js`, the Kilo
UserPromptSubmit hook. The hook reuses `.opencode/plugins/harness/skill-router.js`,
so these tests drive it exactly as Kilo does — one JSON object on stdin, one JSON
object on stdout — and cover the four fail-safe paths plus id parity with the
Python reference `tools/skill_router.py`.

The whole module skips when `node` is not on PATH: the Python side is still
covered by tools/test_skill_router.py.

Usage:
    python -m pytest tools/test_kilo_skill_router.py -v
"""

from __future__ import annotations

import json
import re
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
import skill_router  # noqa: E402

HOOK = ROOT / ".kilo" / "hooks" / "session" / "skill-router-hint.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not on PATH")

# A prompt the committed index resolves to top3 (three ids), so the parity case
# exercises more than a single id; and a sentence that shares no vocabulary.
MATCH_PROMPT = "review the api security and test the python code"
JUNK_PROMPT = "quantum chromodynamics of migratory birds over antarctica"

BACKTICKED_ID = re.compile(r"`([^`]+)`")


def run_hook(payload: dict, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    """Run the hook over one JSON payload and return the finished process."""
    return subprocess.run(
        [str(NODE), str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        # node writes UTF-8; the Windows default code page cannot decode the
        # em dash a hint carries, and the reader thread then loses stdout.
        encoding="utf-8",
        cwd=str(cwd),
        check=False,
    )


def chosen_ids(prompt: str) -> list[str]:
    """The ids route() would name for `prompt`, mirroring the parity helper."""
    result = skill_router.route(prompt)
    ranked_ids = [entry["id"] for entry in result["skills"]]
    if result["mode"] == "none":
        return []
    if result["mode"] == "top1":
        return ranked_ids[:1]
    return ranked_ids


def test_matching_prompt_emits_hint():
    proc = run_hook({"user_prompt": MATCH_PROMPT})

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    result = json.loads(proc.stdout)
    message = result.get("systemMessage", "")

    assert "<skill_hint>" in message and "</skill_hint>" in message
    for skill_id in chosen_ids(MATCH_PROMPT):
        assert f"`{skill_id}`" in message


def test_junk_prompt_is_silent():
    proc = run_hook({"user_prompt": JUNK_PROMPT})

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    assert "<skill_hint>" not in proc.stdout


def test_corrupt_index_is_silent(tmp_path):
    kilo = tmp_path / ".kilo"
    kilo.mkdir()
    (kilo / "skill-index.json").write_text("{not valid json", encoding="utf-8")

    proc = run_hook({"user_prompt": MATCH_PROMPT}, cwd=tmp_path)

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    assert json.loads(proc.stdout) == {}


def test_missing_prompt_is_silent():
    proc = run_hook({})

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    assert json.loads(proc.stdout) == {}


def test_ids_match_python_route():
    proc = run_hook({"user_prompt": MATCH_PROMPT})

    assert proc.returncode == 0, f"hook failed: {proc.stderr.strip()}"
    message = json.loads(proc.stdout).get("systemMessage", "")

    assert BACKTICKED_ID.findall(message) == chosen_ids(MATCH_PROMPT)
