// harness plugin - the wrapper-independent part of the retired Claude hooks.
//
// Deliberately dependency-free: it exports a plain { id, setup } definition the
// V2 loader accepts ("must export a default definition with an id and an effect
// or setup function"), so it cannot fail because @opencode/plugin is missing.
// Every hook body is guarded: a harness bug must never block a session.
//
// Executor mode (.solocode/executor-mode) has ONE meaning in both engines: ON
// means the orchestrator delegates its writes instead of editing files itself.
// Kilo enforces that with a PreToolUse hook, which gates the orchestrator's own
// tool call while the worker runs as a separate, ungated process; this engine
// has no hook layer, so the same file is enforced through one agent's permission
// list. The gate governs exactly one agent, GATED_AGENT below: every reviewer
// also declares edit: deny, so keying it on "any denying agent" would unlock
// them all. Absent, unreadable or empty is ON (fail closed, so a fresh clone or
// a deleted toggle cannot silently disable the gate); exactly off, 0, disabled,
// false or no (case-insensitive, a trailing "# comment" stripped) turns it off.
// Permission lists resolve last-match-wins, which is why appending one
// { action: "edit", resource: "*", effect } entry to the tail overrides the
// declaration the orchestrator file put before it.

import { execFileSync } from "node:child_process"
import { appendFileSync, mkdirSync, readFileSync, writeFileSync } from "node:fs"
import { join } from "node:path"

const STATE_DIR = ".solocode"

function note(directory, line) {
  try {
    mkdirSync(join(directory, STATE_DIR), { recursive: true })
    appendFileSync(join(directory, STATE_DIR, "harness-plugin.log"), `${new Date().toISOString()} ${line}\n`)
  } catch {
    // logging is best effort
  }
}

// A branch name or a dirty-path listing is attacker-influenced input once it is
// pasted into a system block, so only a conservative alphabet survives.
function safe(value) {
  return String(value).replace(/[^A-Za-z0-9._\/ -]/g, "_")
}

function git(directory, args) {
  try {
    return execFileSync("git", ["-C", directory, ...args], { encoding: "utf8", windowsHide: true }).trim()
  } catch {
    return "-"
  }
}

// Verbatim copy of OFF_VALUES in .kilo/hooks/pre-tool-use/executor-mode.js: two
// engines reading one file must not disagree about what "off" means.
const OFF_VALUES = new Set(["off", "0", "disabled", "false", "no"])

// The agent this gate governs. Named, not inferred: every reviewer also declares
// `edit: * deny`, so "any denying agent" would unlock the reviewers too. A
// renamed orchestrator needs this constant updated; AGENTS.md, "Executor mode",
// documents that requirement.
const GATED_AGENT = "solocode-orchestrator"

// Marks an entry this plugin appended. The runtime resolves a permission list
// with findLast((entry) => entry.action === action && entry.resource matches)
// and reads entry.effect, so it never consults any other key: the extra property
// is inert to the runtime and exists only so the next run can strip this
// plugin's own append instead of mistaking it for the agent's declaration.
const GATE_MARKER = "executor-mode"

// Absent or unreadable is ENABLED. Failing closed is the point: deleting the
// toggle must not be a quieter way to grant the orchestrator write access.
function executorModeEnabled(directory) {
  let raw
  try {
    raw = readFileSync(join(directory, STATE_DIR, "executor-mode"), "utf8")
  } catch {
    return true
  }
  const value = raw.split("#", 1)[0].trim().toLowerCase()
  return !OFF_VALUES.has(value)
}

function agentIds(handle) {
  const entries = handle?.list() ?? []
  return entries
    .map((entry) => (typeof entry === "string" ? entry : (entry?.id ?? entry?.name)))
    .filter(Boolean)
}

// Exported so a caller that just wrote the toggle can re-run the decision after
// ctx.agent.reload(); setup calls it once, nothing calls it per model call.
export function applyExecutorMode(ctx) {
  const directory = ctx?.location?.directory ?? process.cwd()

  // Read the toggle when the transform RUNS, not when it is registered: reload()
  // re-runs this chain, and a reload after `echo off` is the documented remedy.
  // Idempotence comes from stripping this plugin's own marked entry below, not
  // from inspecting the current tail: a previous decision must never be read
  // back as the agent's declaration.
  //
  // No per-path exemption here, unlike the Kilo hook: this gate only exists in
  // the agent config, so the blocked write is the edit itself and the remedy is
  // the shell command that writes the toggle -- shell is never gated. Kilo
  // needed its exemption because a blocked write could never flip the toggle
  // from inside a session.
  ctx.agent.transform((handle) => {
    try {
      const enabled = executorModeEnabled(directory)
      const effect = enabled ? "deny" : "allow"
      const ids = agentIds(handle)
      if (ids.length === 0) {
        note(directory, "executor-mode: agent list empty or unnamed, nothing to gate")
        return
      }
      for (const id of ids) {
        // Every other agent is left byte-identical in both toggle states: the
        // reviewers deny edit on purpose, and this gate must not unlock them.
        if (id !== GATED_AGENT) continue
        // A per-agent failure is contained: one frozen agent or a throwing
        // update must not abort the loop or the session.
        try {
          if (!handle.get(id)) {
            note(directory, `executor-mode: ${GATED_AGENT} missing, skipped`)
            continue
          }
          handle.update(id, (agent) => {
            if (!agent) return agent
            const permissions = Array.isArray(agent.permissions) ? agent.permissions : []
            // Strip only this plugin's own previous append; the declared entries
            // are never read or rewritten, so each run starts from the agent
            // file rather than from a previous decision and the list never grows.
            const declared = permissions.filter((entry) => entry?.harness !== GATE_MARKER)
            // A single wildcard entry, deliberately coarser than the agent's own
            // list, because the orchestrator is either allowed to edit or it is
            // not. Narrow declared rules stay untouched underneath and simply
            // lose to this tail entry under last-match-wins.
            agent.permissions = [
              ...declared,
              { action: "edit", resource: "*", effect, harness: GATE_MARKER },
            ]
            return agent
          })
          note(directory, `executor-mode ${enabled ? "on" : "off"}: ${GATED_AGENT} edit ${effect}`)
        } catch (error) {
          note(directory, `executor-mode: ${id} update failed: ${error}`)
        }
      }
    } catch (error) {
      note(directory, `executor-mode transform failed: ${error}`)
    }
  })
}

export default {
  id: "harness",
  setup(ctx) {
    // The loader treats a throwing setup as a broken plugin, so the whole body
    // is guarded. "." is the last-resort directory: note() swallows its own
    // failures, so a session still loads even when nothing is writable.
    let directory = "."
    try {
      directory = ctx?.location?.directory ?? "."
      note(directory, `setup ok (opencode ${ctx?.app?.version ?? "unknown"})`)

      // Replaces the session_start hook: give every model call the branch, the
      // short sha and the dirty count, which is what the old hook injected.
      try {
        ctx.session.hook("context", (event) => {
          const branch = git(directory, ["rev-parse", "--abbrev-ref", "HEAD"])
          const sha = git(directory, ["rev-parse", "--short", "HEAD"])
          const dirty = git(directory, ["status", "--porcelain"]).split("\n").filter(Boolean).length
          event.system.push({
            type: "text",
            text: `<harness state>branch=${safe(branch)} sha=${safe(sha)} dirty=${dirty}</harness state>`,
          })
        })
      } catch (error) {
        note(directory, `context hook unavailable: ${error}`)
      }

      // Replaces the pre_compact hook: leave a checkpoint the next session can read.
      try {
        ctx.session.hook("compaction", (event) => {
          try {
            const checkpoint = {
              at: new Date().toISOString(),
              branch: git(directory, ["rev-parse", "--abbrev-ref", "HEAD"]),
              sha: git(directory, ["rev-parse", "--short", "HEAD"]),
              messages: Array.isArray(event?.messages) ? event.messages.length : null,
            }
            writeFileSync(join(directory, STATE_DIR, "context-checkpoint.json"), JSON.stringify(checkpoint, null, 2))
            note(directory, "compaction checkpoint written")
          } catch (error) {
            note(directory, `checkpoint failed: ${error}`)
          }
        })
      } catch (error) {
        note(directory, `compaction hook unavailable: ${error}`)
      }

      // Executor mode lives in the permission lists here, because there is no
      // hook layer to inspect a tool call. Guarded like every other hook body.
      try {
        applyExecutorMode(ctx)
      } catch (error) {
        note(directory, `executor-mode gate unavailable: ${error}`)
      }
    } catch (error) {
      note(directory, `setup failed: ${error}`)
    }

    return () => note(directory, "unloaded")
  },
}