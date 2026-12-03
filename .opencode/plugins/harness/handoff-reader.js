// Handoff reader - the in-process port of tools/context_pack.py's renderer.
//
// The OpenCode compaction hook cannot spawn Python, so the read, render and
// staleness decisions run here. The reference stays tools/context_pack.py: edit
// this file and that one together, because tools/test_handoff_reader_parity.py
// renders the same packs with both and fails when the block drifts by a byte.
//
// Dependency-free on purpose: node:fs only, no npm module.

import { readFileSync } from "node:fs"

// Mirror of context_pack._flat: every whitespace run collapses to one space and
// every `<` and `>` is dropped, so a field can neither break a line nor emit a
// closing tag. The block delimiters stay the only angle brackets in the text.
function flat(value) {
  return String(value)
    .split(/\s+/)
    .filter(Boolean)
    .join(" ")
    .replace(/</g, "")
    .replace(/>/g, "")
}

// Mirror of context_pack._render_target: `path[:start-end][ intent]`.
function renderTarget(target) {
  let text = flat(target?.path || "")
  const lines = target?.lines
  if (Array.isArray(lines) && lines.length === 2) text += `:${lines[0]}-${lines[1]}`
  const intent = flat(target?.intent || "")
  if (intent) text += " " + intent
  return text
}

// Render a pack as the deterministic text block a model boundary reads.
//
// Empty sections are omitted entirely, every field is flattened onto one line,
// and there is no trailing newline, so the block matches Python byte for byte.
export function renderHandoff(pack) {
  let header = "<handoff"
  for (const key of ["branch", "sha"]) {
    const value = flat(pack[key] || "")
    if (value) header += ` ${key}=${value}`
  }
  const out = [header + ">"]

  const targets = (Array.isArray(pack.targets) ? pack.targets : []).map(renderTarget)
  if (targets.length > 0) out.push("targets: " + targets.join(" ; "))

  const guards = pack.guards
  if (guards && typeof guards === "object" && !Array.isArray(guards) && Object.keys(guards).length > 0) {
    let line = "guards: tier=" + flat(guards.tier || "")
    line += " executor=" + flat(guards.executor_mode || "")
    const locked = (Array.isArray(guards.locked_paths) ? guards.locked_paths : []).map((path) => flat(path))
    if (locked.length > 0) line += " locked=" + locked.join(",")
    out.push(line)
  }

  const decisions = (Array.isArray(pack.decisions) ? pack.decisions : []).map((entry) => flat(entry))
  if (decisions.length > 0) out.push("decisions: " + decisions.join(" | "))

  const verify = (Array.isArray(pack.verify) ? pack.verify : []).map((entry) => flat(entry))
  if (verify.length > 0) out.push("verify: " + verify.join(" ; "))

  out.push("</handoff>")
  return out.join("\n")
}

// Read a checkpoint from any path, with the same fail-safe rules as
// context_pack.read_path: missing, unreadable or invalid JSON is {}, a shape
// without a schema key is the legacy v1 checkpoint normalised to schema 1, and
// an unknown schema is returned untouched so a caller can branch on it.
export function readPack(filePath) {
  let data
  try {
    data = JSON.parse(readFileSync(filePath, "utf8"))
  } catch {
    return {}
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) return {}
  if (!("schema" in data)) {
    return {
      schema: 1,
      branch: data.branch ?? null,
      sha: data.sha ?? null,
      targets: [],
      guards: {},
      decisions: [],
      verify: [],
    }
  }
  return data
}

// Mirror of context_pack._renderable, with the current HEAD passed in instead
// of re-read from .git: the pack is trusted only when it is schema 2, complete,
// and names this exact branch and commit. An unreadable git state is "-" from
// the caller, which never matches a real pack, so this fails closed as well.
export function isRenderable(pack, branch, sha) {
  if (!pack || typeof pack !== "object" || Array.isArray(pack)) return false
  if (pack.schema !== 2) return false
  if (!Array.isArray(pack.targets) || pack.targets.length === 0) return false
  if (!pack.branch || !pack.sha) return false
  if (!branch || !sha) return false
  return pack.branch === branch && pack.sha === sha
}

// What the compaction hook should do with the checkpoint it read: inject the
// rendered block when the pack provably describes this tree, leave an existing
// schema-2 pack alone when it does not, and write the legacy checkpoint only
// when there is no v2 pack to destroy.
export function compactionPlan(pack, branch, sha) {
  const isObject = Boolean(pack) && typeof pack === "object" && !Array.isArray(pack)
  if (!isObject || pack.schema !== 2) return { inject: "", writeFallback: true }
  if (!isRenderable(pack, branch, sha)) return { inject: "", writeFallback: false }
  return { inject: "\n" + renderHandoff(pack) + "\n", writeFallback: false }
}
