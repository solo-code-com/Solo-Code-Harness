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
// Permission lists resolve last-match-wins, which is why appending a wildcard
// { action: "edit", resource: "*", effect } entry to the tail overrides the
// declaration the orchestrator file put before it. A short, explicit allow list
// appended after that wildcard is the one exception: the small-edit paths below.

import { execFileSync } from "node:child_process"
import { appendFileSync, existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs"
import { join } from "node:path"

import { compactionPlan, readPack } from "./handoff-reader.js"
import { hintFor, loadIndex } from "./skill-router.js"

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

// ASCII-only strip, byte-identical to stripAscii in the Kilo hook. A full
// Unicode trim also removes U+FEFF and U+00A0, so a toggle of `off` followed by
// a non-ASCII space would read as off here while the other engines keep the gate
// ON. Both strip space, tab, CR and LF, and nothing else.
function stripAscii(value) {
  return value.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, "")
}

// The agent this gate governs. Named, not inferred: every reviewer also declares
// `edit: * deny`, so "any denying agent" would unlock the reviewers too. A
// renamed orchestrator needs this constant updated; AGENTS.md, "Executor mode",
// documents that requirement.
const GATED_AGENT = "solocode-orchestrator"

// Exact paths the orchestrator may still edit while the gate is on. Kept as an
// explicit list, not a glob: a wildcard here is a hole, and a path that is not
// listed stays denied. Every entry is one prose file whose edits the gates still
// check, so the exception stays as narrow as the reason given for it. Add a line
// only for a file whose change is mechanical and covered by a test. A path that
// is later deleted simply matches nothing; that is not an error, so no existence
// check is done here.
const SMALL_EDIT_PATHS = [
  "docs/how-harness-works.md",
  "docs/code-review-checklist.md",
]

// Exported so the escape guard can be tested without rewriting this module. The
// list is exact paths, so a wildcard, a drive letter, a traversal segment or a
// bare filename is a config mistake and is dropped rather than trusted: "*" and
// "?" become runtime wildcards, "C:\\x" normalises to "C:/x", and an entry with
// no "/" would match that filename anywhere in the tree.
//
// Several guards below overlap on purpose: "*" is caught by both
// !path.includes("*") and path.includes("/"), and "C:\\x" by both the backslash
// rule and the drive rule. The overlap is deliberate because the list is
// hand-edited, so an edit that removes one guard must not silently open a shape
// the other guard was never meant to cover alone.
export function safeSmallEditPaths(paths) {
  return paths.filter(
    (path) =>
      typeof path === "string" &&
      path.length > 0 &&
      !path.includes("..") &&
      !path.includes("\\") &&
      !path.includes("*") &&
      !path.includes("?") &&
      !path.startsWith("/") &&
      !/^[A-Za-z]:/.test(path) &&
      // A redundant "." segment or stray whitespace would make the entry match
      // nothing at runtime, so it is rejected as a config mistake instead of
      // becoming a rule that silently does not apply.
      !path.includes("./") &&
      path.trim() === path &&
      path.includes("/") &&
      // A trailing slash names a directory, not a file: it would grant a whole
      // subtree through what is supposed to be an exact-file list.
      !path.endsWith("/"),
  )
}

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
  const value = stripAscii(raw.split("#", 1)[0]).toLowerCase()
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
  // The only per-path exemption is SMALL_EDIT_PATHS, and it is deliberately
  // small: shell is never gated, so flipping the toggle never needs an edit
  // exemption here. Kilo's hook needed one because a blocked write could never
  // flip its own toggle from inside a session.
  ctx.agent.transform((handle) => {
    try {
      const enabled = executorModeEnabled(directory)
      const effect = enabled ? "deny" : "allow"
      // Filtered once per run, not per agent: an unsafe entry is dropped and
      // logged so a later edit to the constant cannot become a path escape.
      const smallEditPaths = safeSmallEditPaths(SMALL_EDIT_PATHS)
      if (smallEditPaths.length !== SMALL_EDIT_PATHS.length) {
        note(directory, "executor-mode: dropped unsafe small-edit path(s)")
      }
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
            // The wildcard is deliberately coarser than the agent's own list:
            // while ON the orchestrator is otherwise not allowed to edit at all.
            // Narrow declared rules stay untouched underneath and lose to it under
            // last-match-wins. The small-edit allows follow it, so only those paths
            // survive the deny; when OFF they are not appended at all.
            const appended = [{ action: "edit", resource: "*", effect, harness: GATE_MARKER }]
            if (enabled) {
              for (const resource of smallEditPaths) {
                appended.push({ action: "edit", resource, effect: "allow", harness: GATE_MARKER })
              }
            }
            agent.permissions = [...declared, ...appended]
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

// Session ids whose handoff block has already been served, so it is injected
// once per session instead of on every model call. Capped: when it exceeds 200
// entries it is cleared, and a re-injection after a clear is harmless because by
// then the pack is stale anyway.
const injected = new Set()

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

      // Once per session, inject the same rendered handoff Kilo emits at session
      // start. Restricted to the operator's agent so a subagent or a delegated
      // worker does not inherit it, and staleness needs no new code: a pack whose
      // sha is not HEAD makes compactionPlan return an empty inject. The id is
      // recorded before injection so one bad pack cannot make this retry forever.
      try {
        ctx.session.hook("context", (event) => {
          try {
            if (typeof event?.sessionID !== "string" || !event.sessionID) return
            if (event.agent !== GATED_AGENT) return
            if (injected.has(event.sessionID)) return
            if (injected.size > 200) injected.clear()
            injected.add(event.sessionID)
            const branch = git(directory, ["rev-parse", "--abbrev-ref", "HEAD"])
            const sha = git(directory, ["rev-parse", "--short", "HEAD"])
            const pack = readPack(join(directory, STATE_DIR, "context-checkpoint.json"))
            const plan = compactionPlan(pack, branch, sha)
            if (plan.inject && Array.isArray(event?.system)) {
              event.system.push({ type: "text", text: plan.inject })
            }
            if (Array.isArray(event?.system)) {
              try {
                const mbDir = join(directory, STATE_DIR, "mailbox")
                if (existsSync(mbDir)) {
                  const pendingIds = []
                  for (const name of readdirSync(mbDir).sort()) {
                    if (!name.endsWith(".json")) continue
                    try {
                      const item = JSON.parse(readFileSync(join(mbDir, name), "utf8"))
                      if (item?.status === "pending" && item?.id) pendingIds.push(item.id)
                    } catch {}
                  }
                  if (pendingIds.length > 0) {
                    const preview = pendingIds.slice(0, 3).join(", ")
                    event.system.push({
                      type: "text",
                      text: `<mailbox>${pendingIds.length} pending: ${preview} — run solocode.pyz mailbox list</mailbox>`,
                    })
                  }
                }
              } catch {}
              try {
                const dirty = git(directory, ["status", "--porcelain"]).split("\n").filter(Boolean).length
                if (dirty > 0) {
                  const toolsPyz = join(directory, "tools", "solocode.pyz")
                  const distPyz = join(directory, STATE_DIR, "dist", "solocode.pyz")
                  const script = join(directory, "tools", "context_pack.py")
                  const argv = existsSync(toolsPyz)
                    ? [toolsPyz, "context-pack", "--preflight", "--root", directory]
                    : existsSync(distPyz)
                      ? [distPyz, "context-pack", "--preflight", "--root", directory]
                      : existsSync(script)
                        ? [script, "--preflight", "--root", directory]
                        : null
                  if (argv) {
                    const out = execFileSync(process.env.PYTHON || "python", argv, {
                      cwd: directory,
                      encoding: "utf8",
                      timeout: 2000,
                      stdio: ["ignore", "pipe", "ignore"],
                    }).trim()
                    if (out.startsWith("<preflight-brief")) {
                      event.system.push({ type: "text", text: out })
                    }
                  }
                }
              } catch {}
            }
          } catch (error) {
            note(directory, "handoff hook unavailable: " + error)
          }
        })
      } catch (error) {
        note(directory, `handoff hook unavailable: ${error}`)
      }

      // The skill router: name the one to three skills worth loading for this
      // turn. Scored in-process because spawning Python for it costs more than
      // this hook's whole budget. The body swallows every error - a missing or
      // broken index must never break a session - and appends nothing when
      // there is no hint to give.
      try {
        ctx.session.hook("context", (event) => {
          try {
            const messages = Array.isArray(event?.messages) ? event.messages : []
            const prompts = messages.filter((entry) => entry?.role === "user")
            const last = prompts[prompts.length - 1]
            if (!last) return
            const prompt = (Array.isArray(last.content) ? last.content : [])
              .filter((part) => part?.type === "text")
              .map((part) => part.text)
              .join("")
            const hint = hintFor(loadIndex(directory), prompt)
            if (hint) {
              event.system.push({ type: "text", text: `\n<skill_hint>\n${hint}\n</skill_hint>\n` })
            }
          } catch {
            // a broken index must not break a session
          }
        })
      } catch (error) {
        note(directory, `skill router hook unavailable: ${error}`)
      }

      // Replaces the pre_compact hook: leave a checkpoint the next session can read.
      try {
        ctx.session.hook("compaction", (event) => {
          try {
            const branch = git(directory, ["rev-parse", "--abbrev-ref", "HEAD"])
            const sha = git(directory, ["rev-parse", "--short", "HEAD"])
            const pack = readPack(join(directory, STATE_DIR, "context-checkpoint.json"))
            const plan = compactionPlan(pack, branch, sha)
            if (plan.inject && Array.isArray(event?.system)) {
              event.system.push({ type: "text", text: plan.inject })
            }
            if (Array.isArray(event?.system)) {
              try {
                const mbDir = join(directory, STATE_DIR, "mailbox")
                if (existsSync(mbDir)) {
                  const pendingIds = []
                  for (const name of readdirSync(mbDir).sort()) {
                    if (!name.endsWith(".json")) continue
                    try {
                      const item = JSON.parse(readFileSync(join(mbDir, name), "utf8"))
                      if (item?.status === "pending" && item?.id) pendingIds.push(item.id)
                    } catch {}
                  }
                  if (pendingIds.length > 0) {
                    const preview = pendingIds.slice(0, 3).join(", ")
                    event.system.push({
                      type: "text",
                      text: `<mailbox>${pendingIds.length} pending: ${preview} — run solocode.pyz mailbox list</mailbox>`,
                    })
                  }
                }
              } catch {}
              try {
                const dirty = git(directory, ["status", "--porcelain"]).split("\n").filter(Boolean).length
                if (dirty > 0) {
                  const toolsPyz = join(directory, "tools", "solocode.pyz")
                  const distPyz = join(directory, STATE_DIR, "dist", "solocode.pyz")
                  const script = join(directory, "tools", "context_pack.py")
                  const argv = existsSync(toolsPyz)
                    ? [toolsPyz, "context-pack", "--preflight", "--root", directory]
                    : existsSync(distPyz)
                      ? [distPyz, "context-pack", "--preflight", "--root", directory]
                      : existsSync(script)
                        ? [script, "--preflight", "--root", directory]
                        : null
                  if (argv) {
                    const out = execFileSync(process.env.PYTHON || "python", argv, {
                      cwd: directory,
                      encoding: "utf8",
                      timeout: 2000,
                      stdio: ["ignore", "pipe", "ignore"],
                    }).trim()
                    if (out.startsWith("<preflight-brief")) {
                      event.system.push({ type: "text", text: out })
                    }
                  }
                }
              } catch {}
            }
            if (plan.writeFallback) {
              const checkpoint = {
                at: new Date().toISOString(),
                branch,
                sha,
                messages: Array.isArray(event?.messages) ? event.messages.length : null,
              }
              writeFileSync(join(directory, STATE_DIR, "context-checkpoint.json"), JSON.stringify(checkpoint, null, 2))
              note(directory, "compaction checkpoint written")
            }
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