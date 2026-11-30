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

# Loads the plugin and calls setup with a bare context: no location, no agent,
# no session. The loader treats a throw here as a broken plugin.
SETUP_JS = """
import { pathToFileURL } from "node:url"

const [indexJs] = process.argv.slice(2)
const plugin = (await import(pathToFileURL(indexJs).href)).default
const returned = plugin.setup({})
process.stdout.write(JSON.stringify({ type: typeof returned }))
"""


def _require_node() -> None:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")


def _matches(pattern: str, resource: str) -> bool:
    """The subset of the runtime's resource matching these fakes use."""
    if pattern == "*":
        return True
    if pattern.startswith("*."):
        return resource.endswith(pattern[1:])
    return pattern == resource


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
    assert agents[GATED_AGENT][-1] == _appended("deny")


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
        assert agents[GATED_AGENT][-1] == _appended("allow")
        assert _effect(agents[GATED_AGENT]) == "allow"
    else:
        assert agents[GATED_AGENT][-1] == _appended("deny")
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
    assert agents[GATED_AGENT][-1] == _appended("deny")


def test_last_match_wins(tmp_path):
    """unshift, or replacing the array, would leave a later declared rule winning."""
    for name, state, intent in (("on", None, "deny"), ("off", "off", "allow")):
        agents = _run_once(tmp_path / name, state)
        touched = agents[GATED_AGENT]
        assert touched[-1]["effect"] == intent, touched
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
