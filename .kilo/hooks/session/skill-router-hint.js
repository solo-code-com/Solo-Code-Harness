#!/usr/bin/env node
/**
 * skill-router-hint.js — UserPromptSubmit hook for Solo-Code-Harness
 *
 * Names the one to three skills worth loading for the prompt, scored by the
 * same router the OpenCode plugin uses. This hook reuses
 * `.opencode/plugins/harness/skill-router.js` by dynamic import rather than
 * copying its BM25 scoring, so the two engines cannot drift.
 *
 * The module is an ES module and this hook is CommonJS (no package.json in the
 * repo root), so it is loaded through `import()` with a `pathToFileURL` href —
 * the same call `tools/test_skill_router_parity.py` already proves on Windows.
 *
 * Emits `{ "systemMessage": ... }` only when the router actually chose a skill.
 * A missing or corrupt index, a prompt with no match, or no prompt at all all
 * yield `{}`, and nothing here may throw: a broken index must not break a turn.
 */

'use strict';

const path = require('path');
const { pathToFileURL } = require('url');

const ROUTER_PATH = path.join(
  __dirname,
  '..',
  '..',
  '..',
  '.opencode',
  'plugins',
  'harness',
  'skill-router.js'
);

/**
 * The prompt field Kilo sends. `user_prompt` is what hookify-engine.js reads
 * for a UserPromptSubmit payload; the rest are fallbacks for other shapes.
 */
function promptFrom(input) {
  if (!input || typeof input !== 'object') return '';
  const candidate =
    input.user_prompt
    || input.prompt
    || input.message
    || (input.tool_input && input.tool_input.prompt);
  return typeof candidate === 'string' ? candidate : '';
}

function emit(payload) {
  process.stdout.write(JSON.stringify(payload));
}

async function main(raw) {
  let input;
  try {
    input = JSON.parse(raw);
  } catch {
    emit({});
    return;
  }

  const prompt = promptFrom(input);
  if (!prompt) {
    emit({});
    return;
  }

  try {
    const router = await import(pathToFileURL(ROUTER_PATH).href);
    const index = router.loadIndex(process.cwd());
    if (!index) {
      emit({});
      return;
    }
    const decision = router.decide(router.scoreAll(index, prompt));
    if (decision.mode === 'none' || decision.chosen.length === 0) {
      emit({});
      return;
    }
    const hint = router.hintFor(index, prompt);
    if (hint) {
      emit({ systemMessage: `\n<skill_hint>\n${hint}\n</skill_hint>\n` });
    } else {
      emit({});
    }
  } catch {
    // a missing module or a broken index must never break a session
    emit({});
  }
}

// Last-resort guards: the hook protocol treats any nonzero exit as a failure.
process.on('uncaughtException', () => process.exit(0));
process.on('unhandledRejection', () => process.exit(0));

let raw = '';

process.stdin.setEncoding('utf8');
process.stdin.resume();
process.stdin.on('data', chunk => { raw += chunk; });
process.stdin.on('end', () => {
  // No process.exit here: on Windows a piped stdout write is asynchronous, so
  // exiting immediately could truncate the JSON. The loop drains and exits 0.
  main(raw).catch(() => { emit({}); });
});
