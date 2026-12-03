#!/usr/bin/env python3
"""
Handoff Reader Parity Tests
===========================
Cross-language guards for the in-process port at
`.opencode/plugins/harness/handoff-reader.js`: the OpenCode compaction hook
cannot spawn Python, so the read, render and staleness decisions run in
JavaScript and `tools/context_pack.py` stays the reference.

The rendered block is the contract a model actually reads, so it must match
byte for byte: same header fields, same separators, same dropped empty
sections, same stripped angle brackets and no trailing newline. The plan
returned to the hook must agree too: a fresh schema-2 pack is injected, a stale
one is left alone, and only a missing or legacy checkpoint falls back to the
old write.

The whole module skips when `node` is not on PATH: the Python side is still
covered by tools/test_context_pack.py.

Usage:
    python -m pytest tools/test_handoff_reader_parity.py -v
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

from tools import context_pack  # noqa: E402

PLUGIN = ".opencode/plugins/harness/handoff-reader.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not on PATH")

# The golden pack tools/test_context_pack.py pins: two targets, one with a line
# range, plus guards, decisions and verify.
GOLDEN = {
    "schema": 2,
    "branch": "main",
    "sha": "abc1234",
    "targets": [
        {"path": "tools/a.py", "lines": [3, 9], "intent": "do the thing"},
        {"path": "tools/b.py"},
    ],
    "guards": {
        "tier": "client",
        "executor_mode": "on",
        "locked_paths": ["AGENTS.md", "tools/x.py"],
    },
    "decisions": ["keep the format stable"],
    "verify": ["python -m pytest -q"],
}

# Every optional section omitted, so only the header and the targets line render.
TARGETS_ONLY = {"schema": 2, "targets": [{"path": "tools/a.py"}]}

# Angle brackets and newlines in three different fields: the renderer must drop
# the brackets, flatten the newlines and leave exactly one closing delimiter.
ANGLES = {
    "schema": 2,
    "branch": "ma<in>\nnext",
    "sha": "abc1234",
    "targets": [{"path": "tools/a<b>.py\nx", "lines": [1, 2], "intent": "why <here>"}],
    "decisions": ["keep </handoff>\nstable"],
}

# Wrong JSON types on the list fields: the JS Array.isArray guard must render the
# same block Python does instead of raising, and a non-dict target contributes
# no text in either language.
MISTYPED = {
    "schema": 2,
    "targets": [{"path": "a"}, "junk"],
    "decisions": "notalist",
    "verify": 123,
}

# The 96-byte schema-less checkpoint the old hook wrote.
LEGACY = {
    "at": "2026-12-02T08:43:11.303Z",
    "branch": "main",
    "sha": "7d50abf",
    "messages": 64,
}

EMPTY: dict = {}

FRESH = {
    "schema": 2,
    "branch": "feature/x",
    "sha": "1a2b3c4",
    "targets": [{"path": "tools/c.py", "lines": [10, 20], "intent": "fresh"}],
    "guards": {"tier": "personal", "executor_mode": "off", "locked_paths": []},
    "decisions": ["fresh decision"],
    "verify": ["python -m pytest -q"],
}

SCHEMA_ONE = {
    "schema": 1,
    "at": "2026-12-02T08:43:11.303Z",
    "branch": "main",
    "sha": "7d50abf",
    "targets": [],
    "guards": {},
    "decisions": [],
    "verify": [],
}

# readPack fails safe on a JSON value that is not an object.
NON_OBJECT = [1, 2]

# (name, file content, current HEAD branch, current short sha). The current pair
# is what the hook passes in; it is not read from .git by the JS port.
FIXTURES: list[tuple[str, object, str, str]] = [
    ("golden", GOLDEN, "main", "abc1234"),
    ("targets-only", TARGETS_ONLY, "", ""),
    ("angle-brackets-and-newlines", ANGLES, "main", "abc1234"),
    ("mistyped-fields", MISTYPED, "", ""),
    ("legacy-v1", LEGACY, "main", "7d50abf"),
    ("empty-object", EMPTY, "main", "abc1234"),
    ("fresh-v2", FRESH, "feature/x", "1a2b3c4"),
    ("stale-sha", FRESH, "feature/x", "fffffff"),
    ("schema-one", SCHEMA_ONE, "main", "7d50abf"),
    ("non-object-json", NON_OBJECT, "main", "abc1234"),
]

# Written to a temp file and run once: node is asked for every fixture in a
# single process, so the suite pays one interpreter start, not one per case.
# pathToFileURL is required on Windows, where a bare relative specifier does not
# resolve from a temp directory outside the module tree.
DRIVER = """
import { readFileSync } from "node:fs"
import { pathToFileURL } from "node:url"

const [modulePath, jobPath] = process.argv.slice(2)
const reader = await import(pathToFileURL(modulePath).href)
const job = JSON.parse(readFileSync(jobPath, "utf8"))
const fixtures = job.fixtures.map((fixture) => {
  const pack = reader.readPack(fixture.path)
  return {
    render: reader.renderHandoff(pack),
    plan: reader.compactionPlan(pack, fixture.branch, fixture.sha),
  }
})
const reads = job.reads.map((path) => reader.readPack(path))
process.stdout.write(JSON.stringify({ fixtures, reads }))
"""


@pytest.fixture(scope="module")
def node_results(tmp_path_factory) -> dict:
    """Run the JS reader once over every fixture and every read fixture."""
    work = tmp_path_factory.mktemp("handoff-reader-parity")
    fixtures_dir = work / "fixtures"
    fixtures_dir.mkdir()
    jobs = []
    for name, content, branch, sha in FIXTURES:
        path = fixtures_dir / f"{name}.json"
        path.write_text(json.dumps(content), encoding="utf-8")
        jobs.append({"path": str(path), "branch": branch, "sha": sha})

    valid = work / "valid-v2.json"
    valid.write_text(json.dumps(GOLDEN), encoding="utf-8")
    corrupt = work / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    missing = work / "missing.json"
    read_paths = [str(valid), str(corrupt), str(missing)]

    driver = work / "driver.mjs"
    driver.write_text(DRIVER, encoding="utf-8")
    job_file = work / "job.json"
    job_file.write_text(
        json.dumps({"fixtures": jobs, "reads": read_paths}), encoding="utf-8"
    )

    proc = subprocess.run(
        [str(NODE), str(driver), str(ROOT / PLUGIN), str(job_file)],
        capture_output=True,
        text=True,
        # node writes UTF-8; the Windows default code page cannot decode every
        # fixture field, and the reader thread then loses stdout.
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr.strip()}"
    output = json.loads(proc.stdout)
    return {
        "fixtures": output["fixtures"],
        "reads": output["reads"],
        "paths": [job["path"] for job in jobs],
        "read_paths": read_paths,
    }


def _fake_git(root: Path, branch: str, sha: str) -> None:
    """A minimal .git directory whose HEAD resolves to (branch, sha)."""
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    ref = git / "refs" / "heads" / branch
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(sha + "0" * 33 + "\n", encoding="utf-8")


def _expected_plan(pack: dict, branch: str, sha: str, root: Path) -> dict:
    """The plan the reference rules imply: schema gate, then `_renderable`."""
    if not isinstance(pack, dict) or pack.get("schema") != 2:
        return {"inject": "", "writeFallback": True}
    renderable = bool(branch) and bool(sha) and context_pack._renderable(pack, root)
    if not renderable:
        return {"inject": "", "writeFallback": False}
    return {
        "inject": "\n" + context_pack.render_handoff(pack) + "\n",
        "writeFallback": False,
    }


@pytest.mark.parametrize(
    "case_index",
    range(len(FIXTURES)),
    ids=[name for name, _, _, _ in FIXTURES],
)
def test_js_reader_matches_python(node_results, case_index, tmp_path):
    name, _, branch, sha = FIXTURES[case_index]
    actual = node_results["fixtures"][case_index]
    pack = context_pack.read_path(Path(node_results["paths"][case_index]))

    root = tmp_path / name
    _fake_git(root, branch or "-", sha or "-")

    expected_render = context_pack.render_handoff(pack)
    assert len(node_results["fixtures"]) == len(FIXTURES), (
        "node returned a different case count"
    )
    assert actual["render"] == expected_render, (
        f"[{name}] render differs\n"
        f"  python: {expected_render!r}\n"
        f"  js    : {actual['render']!r}"
    )
    assert actual["plan"] == _expected_plan(pack, branch, sha, root), (
        f"[{name}] plan differs: {actual['plan']!r}"
    )


def test_read_pack_matches_python_read_path(node_results):
    """A valid v2 file, a corrupt file and a missing path read the same."""
    assert len(node_results["reads"]) == len(node_results["read_paths"])
    for index, path in enumerate(node_results["read_paths"]):
        expected = context_pack.read_path(Path(path))
        assert node_results["reads"][index] == expected, path
