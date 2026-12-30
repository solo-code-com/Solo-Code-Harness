"""Guards for the OpenCode harness plugin, static and behavioural.

The two ways the plugin broke in design are static: importing a package that may
be absent, and exporting a shape the V2 loader rejects. Both are pinned here.

Executor mode is checked by behaviour instead of by reading the source: the
plugin is JavaScript, so a small harness script imports it the way the loader
does (import(pathToFileURL(index.js)) -> default.setup(fakeCtx)) and prints the
agent permission lists the transform produced. The fake handle carries five
agents, because the gate must touch exactly one named agent and leave the other
four byte-identical. Skips cleanly without node.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / ".opencode" / "plugins" / "harness" / "index.js"

# The one agent the gate governs. Every other fake agent declares edit: deny or
# edit: allow on purpose: the gate must leave all of them alone.
GATED_AGENT = "solocode-orchestrator"

# Each fake agent's ORIGINAL permission list: what its own agent file declares.
# The gate must decide from this, so the tests compare the result against it
# instead of inferring the original from whatever the transform returned.
ORIGINALS: dict[str, list[dict]] = {
    GATED_AGENT: [{"action": "edit", "resource": "*", "effect": "deny"}],
    "planner": [{"action": "edit", "resource": "*", "effect": "deny"}],
    "architect": [{"action": "edit", "resource": "*", "effect": "deny"}],
    "code-reviewer": [{"action": "edit", "resource": "*", "effect": "allow"}],
    "code-skeptic": [
        {"action": "edit", "resource": "*", "effect": "deny"},
        {"action": "edit", "resource": "*.md", "effect": "allow"},
    ],
}

# Imports the plugin the way the V2 loader does, then runs the captured
# transform once per requested toggle state against the fake handle, snapshotting
# the permissions after each run. Only discards the session hooks (they shell out
# to git; the gate is not them).
HARNESS_JS = """
import { readFileSync, rmSync, writeFileSync } from "node:fs"
import { pathToFileURL } from "node:url"

const [directory, indexJs, statesJson] = process.argv.slice(2)
const plugin = (await import(pathToFileURL(indexJs).href)).default

const agents = __ORIGINALS__
const toggle = `${directory}/.solocode/executor-mode`

let transform = null
const handle = {
  list: () => Object.keys(agents),
  get: (id) => agents[id],
  update: (id, fn) => {
    agents[id] = fn(agents[id])
  },
  remove: () => {},
}

const ctx = {
  location: { directory },
  app: { version: "test" },
  agent: { transform: (fn) => { transform = fn }, reload: () => transform && transform(handle) },
  session: { hook: () => {} },
}

plugin.setup(ctx)
if (typeof transform !== "function") {
  console.error("setup registered no agent transform")
  process.exit(3)
}

const runs = []
for (const state of JSON.parse(statesJson)) {
  if (state === null) {
    try { rmSync(toggle) } catch {}
  } else {
    writeFileSync(toggle, state)
  }
  transform(handle)
  runs.push(JSON.parse(JSON.stringify(agents)))
}
process.stdout.write(JSON.stringify({ runs, log: readLog(directory) }))

function readLog(dir) {
  try {
    return readFileSync(`${dir}/.solocode/harness-plugin.log`, "utf8")
  } catch {
    return ""
  }
}
"""

# Captures every context hook the plugin registers and runs ALL of them, in
# registration order, for each {sessionID, agent} input. A map keyed by hook name
# would keep only the skill router's (the last registered), so the handoff hook
# would never run and every handoff assertion would pass vacuously. The leading
# newline compactionPlan adds is trimmed before matching.
HANDOFF_JS = """
import { pathToFileURL } from "node:url"

const [directory, indexJs, callsJson] = process.argv.slice(2)
const plugin = (await import(pathToFileURL(indexJs).href)).default

const hooks = {}
const ctx = {
  location: { directory },
  app: { version: "test" },
  agent: { transform: () => {}, reload: () => {} },
  session: { hook: (name, cb) => { (hooks[name] ||= []).push(cb) } },
}
plugin.setup(ctx)

const results = []
for (const { sessionID, agent } of JSON.parse(callsJson)) {
  const event = { sessionID, agent, system: [], messages: [], options: {}, tools: {} }
  for (const cb of hooks.context || []) cb(event)
  results.push(event.system.map((part) => part.text).filter((text) => text.trim().startsWith("<handoff")))
}
process.stdout.write(JSON.stringify({ results }))
"""

# Loads the plugin and calls setup with a bare context: no location, no agent,
# no session. The loader treats a throw here as a broken plugin.
SETUP_JS = """
import { pathToFileURL } from "node:url"

const [indexJs] = process.argv.slice(2)
const plugin = (await import(pathToFileURL(indexJs).href)).default
const returned = plugin.setup({})
process.stdout.write(JSON.stringify({ type: typeof returned }))
"""

# Calls the plugin's exported escape guard directly, the way the transform does.
# A test must not rewrite the module constant, so the poisoned list goes through
# this helper instead of through the file.
SAFE_PATHS_JS = """
import { pathToFileURL } from "node:url"

const [indexJs, pathsJson] = process.argv.slice(2)
const plugin = await import(pathToFileURL(indexJs).href)
process.stdout.write(JSON.stringify(plugin.safeSmallEditPaths(JSON.parse(pathsJson))))
"""


def _require_node() -> None:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")


def _matches(pattern: str, resource: str) -> bool:
    """The runtime's resource matcher, reproduced from opencode.exe.

    Metacharacters are escaped, then "*" and "?" become wildcards; the result is
    anchored and slash-normalised. "." still matches "/", which is why a "docs/**"
    pattern reaches docs/../tools/x.py instead of staying inside docs.
    """
    path = resource.replace("\\", "/")
    regex = pattern.replace("\\", "/")
    regex = re.sub(r"[.+^${}()|[\]\\]", lambda match: "\\" + match.group(0), regex)
    regex = regex.replace("*", ".*").replace("?", ".")
    if regex.endswith(" .*"):
        regex = regex[:-3] + "( .*)?"
    return re.match("^" + regex + "$", path, re.IGNORECASE | re.DOTALL) is not None


def _effect(permissions: list[dict], resource: str = "*") -> str:
    """Recompute the effective edit effect with the runtime's last-match rule."""
    effective = "allow"
    for entry in permissions:
        if entry.get("action") == "edit" and _matches(
            entry.get("resource", ""), resource
        ):
            effective = entry.get("effect", "allow")
    return effective


def _appended(effect: str) -> dict:
    """The one entry the plugin appends, marker included."""
    return {
        "action": "edit",
        "resource": "*",
        "effect": effect,
        "harness": "executor-mode",
    }


def _marked(permissions: list[dict]) -> list[dict]:
    """The entries this plugin appended, in append order."""
    return [entry for entry in permissions if entry.get("harness") == "executor-mode"]


def _run(
    tmp_path: Path,
    states: list[str | None],
    originals: dict[str, list[dict]] | None = None,
) -> list[dict[str, list[dict]]]:
    """Run the transform once per state, return the agents after each run."""
    _require_node()
    (tmp_path / ".solocode").mkdir(parents=True, exist_ok=True)
    harness = tmp_path / "harness.mjs"
    agents_js = json.dumps(
        {
            agent_id: {"permissions": permissions}
            for agent_id, permissions in (originals or ORIGINALS).items()
        }
    )
    harness.write_text(HARNESS_JS.replace("__ORIGINALS__", agents_js), encoding="utf-8")

    proc = subprocess.run(  # noqa: S603 — fixed argv, node on PATH, no shell
        ["node", str(harness), str(tmp_path), str(PLUGIN), json.dumps(states)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    runs = json.loads(proc.stdout)["runs"]
    return [
        {agent_id: agent["permissions"] for agent_id, agent in run.items()}
        for run in runs
    ]


def _run_once(
    tmp_path: Path,
    state: str | None = None,
    originals: dict[str, list[dict]] | None = None,
) -> dict[str, list[dict]]:
    return _run(tmp_path, [state], originals)[-1]


def _safe_paths(tmp_path: Path, paths: list[str]) -> list[str]:
    """Call the plugin's exported escape guard with a candidate list."""
    _require_node()
    script = tmp_path / "safe_paths.mjs"
    script.write_text(SAFE_PATHS_JS, encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 — fixed argv, node on PATH, no shell
        ["node", str(script), str(PLUGIN), json.dumps(paths)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _configured_small_edit_paths() -> list[str]:
    """The literal SMALL_EDIT_PATHS from the plugin source, which is not exported."""
    text = PLUGIN.read_text(encoding="utf-8")
    block = re.search(r"const SMALL_EDIT_PATHS = \[(.*?)\]", text, re.DOTALL)
    assert block is not None, "SMALL_EDIT_PATHS not found"
    return re.findall(r'"([^"]*)"', block.group(1))


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 — fixed argv, git on PATH, no shell
        ["git", "-C", str(directory), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(directory: Path) -> tuple[str, str]:
    """Make a real repository and return its branch and short sha.

    The <harness state> context hook shells out to git on every call, so a plain
    temporary directory would make it report "-" and the handoff hook would never
    see a matching pack.
    """
    directory.mkdir(parents=True, exist_ok=True)
    subprocess.run(  # noqa: S603 — fixed argv, git on PATH, no shell
        ["git", "init", "-q", str(directory)],
        capture_output=True,
        text=True,
        check=True,
    )
    (directory / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(  # noqa: S603 — fixed argv, git on PATH, no shell
        ["git", "-C", str(directory), "add", "seed.txt"],
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(  # noqa: S603 — fixed argv, git on PATH, no shell
        [
            "git",
            "-C",
            str(directory),
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "-m",
            "seed",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    branch = _git(directory, "rev-parse", "--abbrev-ref", "HEAD")
    sha = _git(directory, "rev-parse", "--short", "HEAD")
    return branch, sha


def _write_pack(directory: Path, branch: str, sha: str) -> None:
    (directory / ".solocode").mkdir(parents=True, exist_ok=True)
    pack = {
        "schema": 2,
        "branch": branch,
        "sha": sha,
        "targets": [{"path": "tools/context_pack.py"}],
        "guards": {},
        "decisions": ["keep the pack small"],
        "verify": [],
    }
    (directory / ".solocode" / "context-checkpoint.json").write_text(
        json.dumps(pack), encoding="utf-8"
    )


def _run_handoff(directory: Path, calls: list[dict]) -> list[list[str]]:
    """Run every context hook per call; return the <handoff blocks each produced."""
    _require_node()
    script = directory / "handoff.mjs"
    script.write_text(HANDOFF_JS, encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 — fixed argv, node on PATH, no shell
        ["node", str(script), str(directory), str(PLUGIN), json.dumps(calls)],
        capture_output=True,
        text=True,
        cwd=str(directory),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["results"]


# ── Static guards ────────────────────────────────────────────────────────


def test_plugin_exists():
    assert PLUGIN.is_file(), PLUGIN


def test_plugin_exports_the_v2_shape():
    text = PLUGIN.read_text(encoding="utf-8")
    assert 'id: "harness"' in text
    assert "setup(ctx)" in text


def test_plugin_has_no_package_dependency():
    """A missing SDK must not be able to break a session.

    The name may appear in a comment explaining why it is not imported; only an
    actual import statement would reintroduce the dependency.
    """
    for line in PLUGIN.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")) and "@opencode/plugin" in stripped:
            raise AssertionError(f"plugin imports the SDK: {stripped}")


def test_every_hook_body_is_guarded():
    """Each hook registration sits in its own try/catch and logs the failure."""
    text = PLUGIN.read_text(encoding="utf-8")
    assert text.count("catch (error)") >= 2
    assert "hook unavailable" in text


# ── Executor mode: the file toggle, enforced through permissions ─────────


def test_absent_toggle_keeps_the_gate_on(tmp_path):
    """No file means ON, so the named agent must stay denied."""
    agents = _run_once(tmp_path)
    assert _effect(agents[GATED_AGENT]) == "deny"
    assert _marked(agents[GATED_AGENT])[0] == _appended("deny")


def test_off_toggle_grants_write_where_config_denied(tmp_path):
    agents = _run_once(tmp_path, "off")
    assert agents[GATED_AGENT][-1] == _appended("allow")
    assert _effect(agents[GATED_AGENT]) == "allow"


def test_unreadable_or_empty_toggle_fails_closed(tmp_path):
    for name, state in (("empty", ""), ("comment", "  \n# re-enable later\n")):
        agents = _run_once(tmp_path / name, state)
        assert _effect(agents[GATED_AGENT]) == "deny", (state, agents[GATED_AGENT])


@pytest.mark.parametrize(
    "state, is_off",
    [
        ("off", True),
        ("0", True),
        ("disabled", True),
        ("false", True),
        ("no", True),
        ("OFF", True),
        ("enable", False),
        ("true", False),
        ("on", False),
        ("maybe", False),
    ],
)
def test_off_values_are_exactly_the_documented_set(tmp_path, state, is_off):
    agents = _run_once(tmp_path / state, state)
    if is_off:
        assert _marked(agents[GATED_AGENT])[0] == _appended("allow")
        assert _effect(agents[GATED_AGENT]) == "allow"
    else:
        assert _marked(agents[GATED_AGENT])[0] == _appended("deny")
        assert _effect(agents[GATED_AGENT]) == "deny"


def test_workers_and_reviewers_are_untouched_when_the_gate_is_on(tmp_path):
    """The gate exists to make delegation possible, so it must touch no worker."""
    for name, state in (("on", "on"), ("absent", None)):
        agents = _run_once(tmp_path / name, state)
        for agent_id, original in ORIGINALS.items():
            if agent_id == GATED_AGENT:
                continue
            assert agents[agent_id] == original, (state, agent_id, agents[agent_id])


def test_orchestrator_is_denied_when_the_gate_is_on(tmp_path):
    agents = _run_once(tmp_path, "on")
    assert _effect(agents[GATED_AGENT]) == "deny"
    assert _marked(agents[GATED_AGENT])[0] == _appended("deny")


def test_last_match_wins(tmp_path):
    """unshift, or replacing the array, would leave a later declared rule winning."""
    for name, state, intent in (("on", None, "deny"), ("off", "off", "allow")):
        agents = _run_once(tmp_path / name, state)
        touched = agents[GATED_AGENT]
        assert _marked(touched)[0]["effect"] == intent, touched
        assert _effect(touched) == intent


def test_only_the_named_agent_is_touched(tmp_path):
    """An off toggle must grant write to the orchestrator and to nobody else."""
    agents = _run_once(tmp_path, "off")
    assert agents[GATED_AGENT][-1] == _appended("allow")
    for agent_id, original in ORIGINALS.items():
        if agent_id == GATED_AGENT:
            continue
        assert agents[agent_id] == original, (agent_id, agents[agent_id])


def test_reload_is_idempotent(tmp_path):
    """A reload must start from the declaration, not from the previous append."""
    runs = _run(tmp_path, ["off", "off", "on", "on"])
    lengths = [len(run[GATED_AGENT]) for run in runs]
    assert lengths[0] == lengths[1], lengths
    assert lengths[2] == lengths[3], lengths
    assert lengths[0] == len(ORIGINALS[GATED_AGENT]) + 1, lengths
    assert [_effect(run[GATED_AGENT]) for run in runs] == [
        "allow",
        "allow",
        "deny",
        "deny",
    ]


def test_appended_entry_is_marked_and_strippable(tmp_path):
    agents = _run(tmp_path, ["off", "off"])[-1]
    marked = [
        entry
        for entry in agents[GATED_AGENT]
        if entry.get("harness") == "executor-mode"
    ]
    assert len(marked) == 1, agents[GATED_AGENT]


def test_on_denies_even_when_the_agent_declares_a_narrow_allow(tmp_path):
    """The wildcard tail wins over a narrow declared allowance while ON."""
    narrow = dict(ORIGINALS)
    narrow[GATED_AGENT] = [
        {"action": "edit", "resource": "*", "effect": "deny"},
        {"action": "edit", "resource": "*.md", "effect": "allow"},
    ]
    agents = _run_once(tmp_path, "on", narrow)
    assert _effect(agents[GATED_AGENT], "x.md") == "deny"
    assert agents[GATED_AGENT][:2] == narrow[GATED_AGENT]


# ── Executor mode: the small-edit exception ───────────────────────────────


def test_small_edit_allow_is_an_exact_file_not_a_directory_wildcard(tmp_path):
    """Only the listed prose files pass; a sibling in docs/ stays denied."""
    agents = _run_once(tmp_path, "on")
    permissions = agents[GATED_AGENT]
    assert _configured_small_edit_paths() == [
        "docs/how-harness-works.md",
        "docs/code-review-checklist.md",
    ]
    for path in _configured_small_edit_paths():
        assert _effect(permissions, path) == "allow", path
    assert _effect(permissions, "docs/some-other-file.md") == "deny"
    assert _effect(permissions, "docs/requirements/model-role-assignment.md") == "deny"


def test_traversal_path_is_not_allowed(tmp_path):
    """A configured entry must not match docs/../tools/x.py in the runtime matcher.

    The literal entries are checked as well as the resolved list: the escape guard
    would drop a wildcard at load time, so the resolved list alone cannot show that
    the entry itself reaches outside docs/.
    """
    agents = _run_once(tmp_path, "on")
    target = "docs/../tools/free_delegate.py"
    assert _effect(agents[GATED_AGENT], target) == "deny"
    for entry in _configured_small_edit_paths():
        assert not _matches(entry, target), entry


def test_small_edit_paths_are_not_appended_when_the_gate_is_off(tmp_path):
    """Off needs no exception, so only the wildcard allow is appended."""
    agents = _run_once(tmp_path, "off")
    assert _marked(agents[GATED_AGENT]) == [_appended("allow")]


def test_safe_small_edit_paths_rejects_every_escape_shape(tmp_path):
    """Only an exact relative file path with a directory survives the guard."""
    paths = [
        "docs/a.md",
        "docs/./a.md",
        "docs/a.md ",
        "docs/*.md",
        "docs/a?.md",
        "C:/x",
        "docs/..",
        "docs\\a/b.md",
        "docs/",
        "*",
        "**",
        "?",
        "",
        "C:\\x",
        "/abs.md",
        "../out.md",
        "a/../b.md",
        "bare.md",
        "docs\\a.md",
    ]
    assert _safe_paths(tmp_path, paths) == ["docs/a.md"]


def test_safe_small_edit_paths_keeps_the_real_config(tmp_path):
    """A future edit that silently drops a configured path must fail here."""
    configured = _configured_small_edit_paths()
    assert configured, "SMALL_EDIT_PATHS is empty"
    assert _safe_paths(tmp_path, configured) == configured


def test_setup_never_throws(tmp_path):
    _require_node()
    script = tmp_path / "setup_only.mjs"
    script.write_text(SETUP_JS, encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 — fixed argv, node on PATH, no shell
        ["node", str(script), str(PLUGIN)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["type"] == "function"


# ── Handoff injection: once per operator session ──────────────────────────


def test_handoff_is_injected_once_per_session(tmp_path):
    branch, sha = _init_repo(tmp_path)
    _write_pack(tmp_path, branch, sha)
    blocks = _run_handoff(
        tmp_path,
        [
            {"sessionID": "ses_a", "agent": GATED_AGENT},
            {"sessionID": "ses_a", "agent": GATED_AGENT},
            {"sessionID": "ses_b", "agent": GATED_AGENT},
        ],
    )
    assert [len(block) for block in blocks] == [1, 0, 1]


def test_handoff_is_not_injected_for_a_worker_agent(tmp_path):
    branch, sha = _init_repo(tmp_path)
    _write_pack(tmp_path, branch, sha)
    blocks = _run_handoff(
        tmp_path, [{"sessionID": "ses_w", "agent": "solo-code-engineer"}]
    )
    assert blocks == [[]]


def test_stale_handoff_is_not_injected(tmp_path):
    branch, _sha = _init_repo(tmp_path)
    _write_pack(tmp_path, branch, "deadbee")
    blocks = _run_handoff(tmp_path, [{"sessionID": "ses_s", "agent": GATED_AGENT}])
    assert blocks == [[]]


def test_missing_or_corrupt_checkpoint_injects_nothing(tmp_path):
    for name, content in (("missing", None), ("corrupt", "{not json")):
        directory = tmp_path / name
        _init_repo(directory)
        if content is not None:
            (directory / ".solocode").mkdir(parents=True, exist_ok=True)
            (directory / ".solocode" / "context-checkpoint.json").write_text(
                content, encoding="utf-8"
            )
        blocks = _run_handoff(directory, [{"sessionID": "ses_c", "agent": GATED_AGENT}])
        assert blocks == [[]], (name, blocks)


def test_context_hook_without_a_session_id_injects_nothing(tmp_path):
    branch, sha = _init_repo(tmp_path)
    _write_pack(tmp_path, branch, sha)
    blocks = _run_handoff(tmp_path, [{"agent": GATED_AGENT}])
    assert blocks == [[]]


def test_context_hook_injects_pending_mailbox_once_per_session(tmp_path):
    _require_node()
    _init_repo(tmp_path)
    mb_dir = tmp_path / ".solocode" / "mailbox"
    mb_dir.mkdir(parents=True)
    (mb_dir / "mb-1.json").write_text(
        json.dumps({"id": "mb-1", "status": "pending", "question": "Proceed?"}),
        encoding="utf-8",
    )
    # Also verify tools/solocode.pyz path is supported in plugin source
    plugin_text = PLUGIN.read_text(encoding="utf-8")
    assert '"tools", "solocode.pyz"' in plugin_text
    runner = tmp_path / "mb_check.mjs"
    runner.write_text(
        "import { pathToFileURL } from 'node:url';\n"
        "const mod = await import(pathToFileURL(process.argv[3]).href);\n"
        "const hooks = [];\n"
        "await mod.default.setup({\n"
        "  location: { directory: process.argv[2] },\n"
        "  agent: { transform: () => {} },\n"
        "  session: { hook: (name, fn) => { if (name === 'context') hooks.push(fn); } },\n"
        "});\n"
        "const runs = [];\n"
        "for (const sid of ['ses_mb', 'ses_mb']) {\n"
        "  const ev = { sessionID: sid, agent: 'solocode-orchestrator', system: [], messages: [] };\n"
        "  for (const h of hooks) await h(ev);\n"
        "  runs.push(ev.system.map((x) => x.text));\n"
        "}\n"
        "console.log(JSON.stringify(runs));\n",
        encoding="utf-8",
    )
    proc = subprocess.run(  # noqa: S603
        ["node", str(runner), str(tmp_path), str(PLUGIN)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    runs = json.loads(proc.stdout)
    assert any("<mailbox>1 pending: mb-1" in t for t in runs[0])
    assert not any("<mailbox>" in t for t in runs[1])
