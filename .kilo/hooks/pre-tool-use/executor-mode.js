#!/usr/bin/env node
/**
 * executor-mode.js — PreToolUse hook for Solo-Code-Harness
 *
 * Kilo-engine equivalent of tools/guard_hook.py's executor-mode gate.
 * Default-ON: the orchestrator does not write files directly, it delegates
 * to a worker (Kilo CLI) and verifies the result. Scope is level (a) --
 * Write/Edit/MultiEdit/NotebookEdit only. Bash stays open: it is how the
 * orchestrator runs the verification gates it still owns.
 *
 * Toggle: .solocode/executor-mode (relative to process.cwd(), the project
 * root Kilo hooks are invoked from). Absent or unreadable file means the
 * gate is ENABLED -- fail closed, not open, so a fresh clone or a deleted
 * toggle does not silently disable the gate.
 *
 * Exit codes:
 *   0 = ALLOW
 *   2 = BLOCK
 */

'use strict';

const fs = require('fs');
const path = require('path');

const MAX_STDIN = 1024 * 1024;

const OFF_VALUES = new Set(['off', '0', 'disabled', 'false', 'no']);

// Scope, stated honestly: this gates Write/Edit/MultiEdit/NotebookEdit only.
// Bash stays open: it is how the orchestrator runs the verification gates it
// still owns.
const WRITE_TOOLS = new Set(['Write', 'Edit', 'MultiEdit', 'NotebookEdit']);

// ASCII-only strip. String.trim() removes U+FEFF, so a toggle written with a
// UTF-8 BOM would read as `off` here while the Python gate still sees it as ON.
function stripAscii(value) {
  return value.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, '');
}

// Delegation plumbing must stay writable, or executor mode could never be
// turned off from inside a session, and the handoff brief to Gemini/Kilo CLI
// could never be written in the first place. An entry ending with '/' matches
// as a prefix; any other entry must match the path exactly, so a stale
// `.solocode/executor-mode.bak` does not inherit the toggle's exemption.
const ALLOWED_PREFIXES = [
  '.gemini/antigravity/handoff/inbox/',
  '.solocode/executor-mode',
];

function projectRoot() {
  return process.cwd();
}

function executorModeEnabled(root) {
  const statePath = path.join(root, '.solocode', 'executor-mode');
  let raw;
  try {
    raw = fs.readFileSync(statePath, 'utf8');
  } catch {
    return true; // Absent or unreadable -> default-on.
  }
  const value = stripAscii(raw.split('#', 1)[0]).toLowerCase();
  return !OFF_VALUES.has(value);
}

function toPosix(p) {
  return p.split(path.sep).join('/');
}

// The target a write tool names. NotebookEdit writes notebook_path and has no
// file_path of its own, so a payload that carries both must be judged on
// notebook_path only -- otherwise file_path would lend it an exemption for a
// notebook it never touches. A non-string notebook_path is returned as-is, so
// the shape check below blocks it instead of falling back to file_path.
function writeTarget(toolName, toolInput) {
  if (!toolInput || typeof toolInput !== 'object') return undefined;
  if (toolName === 'NotebookEdit') return toolInput.notebook_path;
  return toolInput.file_path;
}

function executorModeExempt(filePath, root) {
  if (!filePath) return false;
  let relStr;
  try {
    const abs = path.isAbsolute(filePath) ? filePath : path.join(root, filePath);
    relStr = toPosix(path.relative(root, abs));
  } catch {
    relStr = toPosix(filePath).replace(/^\.\//, '');
  }
  return ALLOWED_PREFIXES.some(prefix =>
    prefix.endsWith('/') ? relStr.startsWith(prefix) : relStr === prefix
  );
}

let raw = '';
let truncated = false;

process.stdin.setEncoding('utf8');
process.stdin.resume();
process.stdin.on('data', chunk => {
  if (raw.length < MAX_STDIN) {
    const remaining = MAX_STDIN - raw.length;
    raw += chunk.substring(0, remaining);
    if (chunk.length > remaining) truncated = true;
  } else {
    truncated = true;
  }
});

process.stdin.on('end', () => {
  const root = projectRoot();

  // Gate state is read FIRST: when executor mode is OFF nothing below may
  // deny, so the truncation and payload-shape checks must not run ahead of it.
  // A truncated payload is not valid JSON, so it is never echoed back.
  if (!executorModeEnabled(root)) {
    if (!truncated) {
      process.stdout.write(raw);
    }
    process.exit(0);
  }

  if (truncated) {
    // The size cap decides BEFORE the exemption, and there is no exemption
    // from it: a payload past the read cap cannot be inspected, so no path it
    // names can be trusted to allow it. Reading a target out of the truncated
    // text was unsound -- a nested key or a duplicate could name the handoff
    // inbox while the write went elsewhere. An oversized handoff brief is now
    // denied here too, and must be written by a worker.
    process.stderr.write(
      '[ExecutorMode] Hook input truncated (>1MB) — blocking, cannot inspect\n'
    );
    process.exit(2);
  }

  process.stdout.write(raw);

  let input;
  try {
    input = JSON.parse(raw);
  } catch {
    process.exit(0);
  }

  // A payload that is not a JSON object, has no string tool_name, or has a
  // tool_input that is not an object cannot be inspected, so it is blocked
  // rather than left to read as ALLOW through a failed lookup. guard_hook.py
  // denies the same three shapes while the gate is on.
  if (!input || typeof input !== 'object' || Array.isArray(input)) {
    process.stderr.write(
      '[ExecutorMode] BLOCKED — tool call payload is not a JSON object, ' +
      'so it cannot be inspected.\n\n'
    );
    process.exit(2);
  }
  const toolName = input.tool_name;
  if (typeof toolName !== 'string') {
    process.stderr.write(
      '[ExecutorMode] BLOCKED — tool call payload has no string tool_name, ' +
      'so it cannot be inspected.\n\n'
    );
    process.exit(2);
  }
  const toolInput = input.tool_input === undefined || input.tool_input === null
    ? {}
    : input.tool_input;
  if (typeof toolInput !== 'object' || Array.isArray(toolInput)) {
    process.stderr.write(
      '[ExecutorMode] BLOCKED — tool call payload has no object tool_input, ' +
      'so it cannot be inspected.\n\n'
    );
    process.exit(2);
  }

  // Explicit tool-name check as defense-in-depth -- do not rely solely on the
  // hooks.json matcher to keep Bash out of this gate.
  if (!WRITE_TOOLS.has(toolName)) {
    process.exit(0);
  }

  // A write tool without a string file_path cannot be inspected, so it is
  // blocked rather than left to throw out of the exemption check.
  const filePath = writeTarget(toolName, toolInput);
  if (typeof filePath !== 'string' || filePath === '') {
    process.stderr.write(
      '[ExecutorMode] BLOCKED — write tool payload has no string file_path, ' +
      'so the target cannot be inspected.\n\n'
    );
    process.exit(2);
  }

  if (executorModeExempt(filePath, root)) {
    process.exit(0);
  }

  process.stderr.write(
    `\n[ExecutorMode] BLOCKED — executor mode is ON. The orchestrator does not ` +
    `write files directly. Route this change to a worker:\n` +
    `  python tools/kilo_cli_delegate.py "<self-contained task naming ${filePath}>" --with-tools\n` +
    `Then verify the result yourself (read the file back, run the gates) before ` +
    `accepting it. Note: workers can misreport which path they wrote -- confirm ` +
    `with git status.\n` +
    `To disable: echo off > .solocode/executor-mode\n\n`
  );
  process.exit(2);
});
