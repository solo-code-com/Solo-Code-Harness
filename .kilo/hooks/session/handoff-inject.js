#!/usr/bin/env node
/**
 * handoff-inject.js — SessionStart hook for Solo-Code-Harness
 *
 * Prints the `<handoff ...>` block a prior session left in
 * `.solocode/context-checkpoint.json` as the system message Kilo appends to the
 * next turn. There is no PreCompact event in Kilo, so the checkpoint is read at
 * SessionStart instead.
 *
 * The rendering lives in `tools/context_pack.py --render`: it is fail-closed
 * (a stale, missing, v1 or corrupt checkpoint prints nothing) and always exits
 * 0, so this hook shells out rather than porting the renderer and letting the
 * two drift.
 *
 * Emits `{ "systemMessage": ... }` only when the CLI printed a handoff block.
 * A nonzero status, a spawn error, empty output or a broken CLI all yield `{}`,
 * and nothing here may throw: a broken checkpoint must not break a session.
 */

'use strict';

const path = require('path');
const { spawnSync } = require('child_process');

const ROOT = path.resolve(__dirname, '..', '..', '..');
const SCRIPT = path.join(ROOT, 'tools', 'context_pack.py');

function emit(payload) {
  process.stdout.write(JSON.stringify(payload));
}

function main() {
  let result;
  try {
    result = spawnSync(
      process.env.PYTHON || 'python',
      [SCRIPT, '--render', '--root', ROOT],
      {
        cwd: ROOT,
        encoding: 'utf8',
        timeout: 8000,
        windowsHide: true,
        shell: process.platform === 'win32',
      }
    );
  } catch {
    emit({});
    return;
  }

  if (!result || result.error || result.status !== 0) {
    emit({});
    return;
  }

  const stdout = typeof result.stdout === 'string' ? result.stdout : '';
  if (!stdout.trim().startsWith('<handoff')) {
    emit({});
    return;
  }

  emit({ systemMessage: '\n' + stdout + '\n' });
}

// Last-resort guards: the hook protocol treats any nonzero exit as a failure.
process.on('uncaughtException', () => process.exit(0));
process.on('unhandledRejection', () => process.exit(0));

main();
