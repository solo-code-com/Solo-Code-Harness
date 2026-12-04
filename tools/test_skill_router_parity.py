#!/usr/bin/env python3
"""
Skill Router Parity Tests
=========================
Cross-language guards for the in-process port at
`.opencode/plugins/harness/skill-router.js`: the OpenCode context hook cannot
afford to spawn Python (80.8-96.6 ms measured here), so the scoring runs in
JavaScript and `tools/skill_router.py` stays the reference.

The hint is the contract an agent actually reads, so it must match byte for
byte: same mode, same ids in the same order, same ellipsis, same `Closest:` and
`Or ask for a skill by name:` lines. Every prompt in
`tools/bench_skill_router.py` is checked, plus five hand-written edges: no
match, many matches, the empty string, accented Vietnamese, and a prompt that
names a skill id verbatim.

The whole module skips when `node` is not on PATH: the Python side is still
covered by tools/test_skill_router.py.

Usage:
    python -m pytest tools/test_skill_router_parity.py -v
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
import skill_router  # noqa: E402

from tools.bench_skill_router import PROMPTS  # noqa: E402

PLUGIN = ".opencode/plugins/harness/skill-router.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not on PATH")

# Edges the benchmark does not carry: each one walks a branch of the hint
# builder (a `none` hint with no candidate, one with many candidates, the
# empty query, a non-ASCII query and an id-bonus decision).
EDGE_CASES: list[tuple[str, str]] = [
    (
        "edge-no-match",
        "quantum chromodynamics of migratory birds over antarctica",
    ),
    (
        "edge-many-matches",
        "test the python code, review the deploy, audit security and refactor the api",
    ),
    ("edge-empty", ""),
    ("edge-vietnamese", "sửa lỗi kiểm thử giao diện và tối ưu hiệu năng"),
    ("edge-skill-id", "please use api-patterns for this change"),
]

CASES: list[tuple[str, str]] = [
    (case["group"], case["prompt"]) for case in PROMPTS
] + EDGE_CASES

# Written to a temp file and run once: node is asked for every prompt in a
# single process, so the suite pays one interpreter start, not one per case.
# pathToFileURL is required on Windows, where a bare relative specifier does not
# resolve from a temp directory outside the module tree.
DRIVER = """
import { readFileSync } from "node:fs"
import { pathToFileURL } from "node:url"

const [modulePath, directory, promptsPath] = process.argv.slice(2)
const router = await import(pathToFileURL(modulePath).href)
const index = router.loadIndex(directory)
const prompts = JSON.parse(readFileSync(promptsPath, "utf8"))
const results = prompts.map((prompt) => {
  const decision = router.decide(router.scoreAll(index, prompt))
  return { mode: decision.mode, chosen: decision.chosen, hint: router.hintFor(index, prompt) }
})
process.stdout.write(JSON.stringify(results))
"""


@pytest.fixture(scope="module")
def node_results(tmp_path_factory) -> list[dict]:
    """Run the JS router once over every case; return its per-prompt results."""
    work = tmp_path_factory.mktemp("skill-router-parity")
    driver = work / "driver.mjs"
    driver.write_text(DRIVER, encoding="utf-8")
    payload = work / "prompts.json"
    payload.write_text(json.dumps([prompt for _, prompt in CASES]), encoding="utf-8")

    proc = subprocess.run(
        [
            str(NODE),
            str(driver),
            str(ROOT / PLUGIN),
            str(ROOT),
            str(payload),
        ],
        capture_output=True,
        text=True,
        # node writes UTF-8; the Windows default code page cannot decode the
        # em dash a hint carries, and the reader thread then loses stdout.
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr.strip()}"
    return json.loads(proc.stdout)


def _python_expectation(prompt: str) -> tuple[str, list[str], str]:
    """The hint route() gives, plus the ids that hint names (its `chosen`)."""
    result = skill_router.route(prompt)
    ranked_ids = [entry["id"] for entry in result["skills"]]
    if result["mode"] == "none":
        chosen: list[str] = []
    elif result["mode"] == "top1":
        chosen = ranked_ids[:1]
    else:
        chosen = ranked_ids
    return result["mode"], chosen, result["hint"]


@pytest.mark.parametrize(
    "case_index",
    range(len(CASES)),
    ids=[f"{group}-{index}" for index, (group, _) in enumerate(CASES)],
)
def test_js_router_matches_python(node_results, case_index):
    group, prompt = CASES[case_index]
    mode, chosen, hint = _python_expectation(prompt)
    actual = node_results[case_index]

    assert len(node_results) == len(CASES), "node returned a different case count"
    assert actual["mode"] == mode, f"[{group}] mode differs for {prompt!r}"
    assert actual["chosen"] == chosen, f"[{group}] ids differ for {prompt!r}"
    assert actual["hint"] == hint, (
        f"[{group}] hint differs for {prompt!r}\n"
        f"  python: {hint!r}\n"
        f"  js    : {actual['hint']!r}"
    )


def test_js_router_matches_python_mixed_case_id(tmp_path):
    """Mixed-case skill ids must match case-insensitively in both Python and JS."""
    index = {
        "schema": 1,
        "skills": [{"id": "My-Skill", "description": "desc", "keywords": []}],
    }
    prompt = "use My-Skill"
    py_result = skill_router.route(prompt, index)
    py_chosen = [entry["id"] for entry in py_result["skills"][:1]]

    script = (
        'import { pathToFileURL } from "node:url"\n'
        "const [modPath, idxJson, prompt] = process.argv.slice(2)\n"
        "const router = await import(pathToFileURL(modPath).href)\n"
        "const idx = JSON.parse(idxJson)\n"
        "const dec = router.decide(router.scoreAll(idx, prompt))\n"
        "process.stdout.write(JSON.stringify({mode: dec.mode, chosen: dec.chosen, hint: router.hintFor(idx, prompt)}))\n"
    )
    driver = tmp_path / "mixed_case_driver.mjs"
    driver.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [
            str(NODE),
            str(driver),
            str(ROOT / PLUGIN),
            json.dumps(index),
            prompt,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr.strip()}"
    actual = json.loads(proc.stdout)
    assert actual["mode"] == py_result["mode"] == "top1"
    assert actual["chosen"] == py_chosen == ["My-Skill"]
    assert actual["hint"] == py_result["hint"]
