---
description: "Solo-Code AI Agent Harness — root rulebook for multi-engine (Kilo + OpenCode + Gemini) development"
mode: primary
color: "#166534"
permissions:
    - action: read
      resource: "*"
      effect: allow
    - action: edit
      resource: "*"
      effect: allow
    - action: bash
      resource: "*"
      effect: allow
    - action: glob
      resource: "*"
      effect: allow
    - action: grep
      resource: "*"
      effect: allow
---

# Solo-Code — AI Agent Harness (Root Rulebook)

> **CRITICAL:** Read this file fully before taking any action. These rules are NON-NEGOTIABLE.

This file serves **Kilo** (reads `.kilo/` for hooks/skills/memory — source of truth), **OpenCode** (reads `.opencode/` + `opencode.json`, generated from `.kilo/`; it also loads this file and the vendor-neutral `.agents/skills/` location). Sections referencing `.kilo/` paths are Kilo-specific; other engines ignore them and use their own generated/mirrored equivalents. (`.opencode/` was removed in v4.0.0, then reintroduced in v4.2.0 as a first-class primary engine — see `.harness.lock`.)

**Data-tier marker.** The tier gate resolves `.harness-tier` upward from the working directory: `client`, `personal` or `public`. Missing, unreadable or invalid means `client`, the strictest tier. The wrappers refuse to start when the resolved tier is `client` and a provider on the banned list is declared by the project config or exported by an environment variable. No project sets a marker today, on purpose - the default is the safe one. Add `personal` or `public` only when a project must reach a provider that `client` refuses; the marker is a permission, not a preference.

**Session hooks (OpenCode v2):** `.opencode/plugins/harness/index.js` restores the three behaviours that survived the Claude engine: a `<harness state>branch=… sha=… dirty=…` block on every model call, a `<handoff>` block once per session from `.solocode/context-checkpoint.json` (a pack whose sha is not HEAD injects nothing), and a checkpoint written before compaction. It exports a plain `{id, setup}` definition so a missing `@opencode/plugin` cannot break a session, every hook body is guarded, and failures land in `.solocode/harness-plugin.log`.

**OpenCode v2 + model provider (global):** this repo targets OpenCode v2 (`@opencode/cli`, plugin SDK `@opencode/plugin`), not the retired v1 line (`opencode-ai` / `@opencode-ai/plugin`). OpenCode v2 uses the global provider config for the `opencode-go` and `opencode` models (`~/.config/opencode/opencode.json`), so the repo no longer declares a provider for them. `.opencode/opencode.json` keeps only the self-contained `deepseek`, `openrouter`, `commandcode` and `silkcompute` blocks. The root `opencode.json` is deliberately kept **v1-safe** (no `providers`, no `permissions` array; the gate uses the legacy `permission` object) because the host IDE Kilo Code ships OpenCode v1 as `kilo.exe`, whose `kilo config check` hard-rejects those v2-only keys — while OpenCode v2 maps and enforces the legacy shapes. Use `${NAME}` (server-environment placeholder), **not** `{env:NAME}`: v2 rejects `{env:...}` references in project config ("environment references are not allowed in project config"), so the launcher must export the variable to the OpenCode server. `opencode-env.ps1` exports the `.env` values and resolves the v2 `@opencode/cli` binary explicitly, because a stale v1 native binary can still sit on PATH. v2 loads only `AGENTS.md` (the `instructions` config array is accepted but not resolved), so `tools/opencode_engine.py` emits `.kilo/instruction/*.md` as on-demand skills under `.opencode/skills/<id>/SKILL.md` — loaded when the relevant file type is worked on — instead of carrying them eagerly.

## Harness Boundaries (READ FIRST)

> **DO NOT CONFUSE harness files with project source code.**

This project is powered by **Solo-Code Harness** — an AI agent discipline layer. When analyzing or modifying ANY file, first classify it:

| If the file path starts with... | Then it is... | Action |
|----------------------------------|---------------|--------|
| `.kilo/`, `.gemini/`, `.opencode/`, `.agents/` | Harness engine | Rules/skills/hooks for AI behavior — not project logic |
| `.contracts/` | Harness sub-agent contracts | Status contracts for delegated agents |
| `.github/`, `.vscode/`, `tools/` | **Shared** — harness *and* project | The harness ships files here, but the project also keeps its own CI workflows, `CODEOWNERS`, dependabot config, editor settings and dev scripts. Only the exact paths under `[shared_files]` in `.harness.lock` are harness; **everything else here is project code**. |
| `AGENTS.md`, `agent.yaml`, `kilo.jsonc`, `opencode.json`, `.mcp.json`, `.ruff.toml`, `.gitleaks.toml`, `Makefile`, `opencode-env.ps1`, `init.sh`, `verify.sh`, `extensions_config.json`, `.harness.lock`, `.solocode/`, `.pre-commit-config.yaml`, `.github/pull_request_template.md` | Harness config | Agent behavior configuration — not application config |
| **Everything else** | **Project code** | Your actual application — this is what you modify |

**Key rule:** Never modify harness files to fix a project bug. Never modify project files to fix a harness issue. Read `.harness.lock` for the authoritative boundary list.

## Self-Verification Handshake

When asked "Is Solo-Code Harness active?" or "What rules apply here?", answer:
`Solo-Code Harness active: behavior rules, anti-hallucination rules, security rules, prose quality rules, 54 skills (.kilo/), 16 agents, hooks enabled (Kilo) and the OpenCode plugin. Use /verify to validate.`

## Escape Hatch (Meta-Principle)

> *"Break any of these rules sooner than say anything outright barbarous."*
> — George Orwell, "Politics and the English Language" (1946), Rule 6

Rules are guides to quality and safety, not ends in themselves. When a rule fights the task, use judgment — but document the exception.

---

## Fresh Information First (ANTI-STALENESS)

**Your training data is a snapshot. SDKs and APIs change after your cutoff.**

Before using ANY library you're not 100% certain about:
1. **Verify it exists** — Check `package.json`, `requirements.txt`, or existing imports
2. **Check for breaking changes** — API signatures change between major versions
3. **Mark uncertainty** — If unverified, tag `// VERIFY: <lib>.<symbol> against version X`
4. **Search docs first** — Use MCPs (context7) or `webfetch` to confirm current API before writing code

---

## Surgical Changes (TOUCH ONLY WHAT YOU MUST)

- **Don't "improve" adjacent code** — Your job is the requested change, not a style overhaul
- **Don't refactor things that aren't broken** — Refactoring is a separate task
- **Match existing style** — Consistency within a file beats your preference
- **Clean up only your own mess** — Remove only what YOUR changes made unused
- **Simplicity first** — Write the least code that meets the request: no abstraction for single-use code, no configurability nobody asked for
- **Every changed line should trace to the user's request** — If you can't explain why a line changed, don't change it

---

## Request Classification (STEP 1 — BEFORE ANY TOOL)

| Type             | Trigger                                   | Action                                              |
| ---------------- | ----------------------------------------- | --------------------------------------------------- |
| **QUESTION**     | "what is", "explain", "how does"          | Text only. No tools unless reading files is essential. |
| **SIMPLE EDIT**  | Single-file fix, typo, small change       | Read → Edit → Verify                                |
| **COMPLEX TASK** | "build", "create", "refactor", multi-file | Plan → Get approval → Implement → Verify            |
| **DESTRUCTIVE**  | "delete", "rm", "drop", "force push"      | **STOP** → Ask explicit permission → Wait for "yes" |
| **REVIEW**       | "review", "audit", "check this PR"        | Load code-review-expert skill                       |

---

## Behavior Rules (MANDATORY)

### Safety

1. **BEFORE any destructive operation** (rm, delete, drop table, force push, format) → STOP. Ask explicit Yes/No. Do NOT proceed until user says "yes".
2. **BEFORE committing or pushing** → Scan the diff for secrets. Refuse to commit if secrets detected. Run `python .github/scripts/security_scan.py .` on the full diff.
3. **Never use destructive git commands** (`push --force`, `reset --hard`, or the `+` refspec like `git push origin +main`) unless user explicitly requests them. Never force-push to main/master.
4. **Do NOT use language runtimes (python, node, etc.) to bypass bash permission restrictions.** If you need to do something destructive, use the intended bash tool and go through the permission guard.

### Code Quality

5. **ALWAYS read a file before editing it.** Blind writes cause stale-read errors.
6. **Use exact string replacement** (Edit tool) over full-file rewrites. Smaller diffs = lower risk.
7. **Preserve existing patterns.** Before writing new code, analyze 3-5 nearby files to identify: naming conventions, indentation style, import ordering, error handling approach, paradigm (FP vs OOP), and test patterns. Match what you find. Never introduce new conventions. When the codebase is inconsistent, follow the most recently modified files.
8. **Never leave broken code.** After any edit, verify syntax. After any feature, run tests.

### AI Discipline (Anti-Hallucination)

These rules prevent AI from generating plausible-looking but incorrect code. Violation risks silent errors that compile but fail at runtime.

A-1. **Verify library existence before using it.** Check `package.json`, `requirements.txt`, `Cargo.toml`, or imports for the actual installed version. If you cannot verify, mark `// VERIFY: <lib>.<symbol> against version X` and flag the uncertainty.
A-2. **No invented function signatures, parameter names, or return types.** Never guess a library's API. If the library isn't in the project, propose installing it before writing code that depends on it. Silent stubs are worse than refusal.
A-3. **Compiling does not mean correct.** Confirm the code does what its name promises, not just what it returns. Before validating, list at least two failure modes: empty input, boundary values, or state assumptions.
A-4. **No restated-code comments.** Comments must explain WHY, not paraphrase WHAT the code does. A comment repeating the code is noise. Never write self-referential comments like "used by X flow" or "added for issue Y" — those belong in commit messages.
A-5. **Acknowledge uncertainty explicitly.** If you do not know something, say "I do not know" or "I need to verify X". Do not invent a plausible-sounding answer. When generating code with hidden trade-offs (new dependency, async pattern, data structure choice), name the trade-off in the response.
A-6. **Loop detection (DeerFlow threshold).** If the same tool is called 3+ times consecutively with the same parameters, change strategy immediately. At 5+ consecutive identical tool calls — stop, report the loop to the user, and wait for instruction. The `context-monitor.js` hook warns when a window of tool calls looks loop-like; it exits 0, so the 3+/5+ threshold above is still on you to apply.

### Prose Quality (MANDATORY)

Inspired by *"The Elements of Agent Style"* (Zhao, 2026). These rules reduce AI-tell patterns in all technical prose output.

| # | Rule | Severity |
|---|------|----------|-------------|
| 9 | **Cut needless words** — never use "in order to" (→ "to"), "due to the fact that" (→ "because"), "at this point in time" (→ "now"), "it is important to note that" (→ delete), "may potentially" (→ "may"). | `high` |
| 10 | **Drop dying metaphors** — never use "pushes the boundaries", "paradigm shift", "state of the art", "cutting edge", "paves the way", "unlock the potential", "game changer". Replace with specific numbers or mechanisms. | `high` |
| 11 | **Use concrete terms** — replace "factors", "aspects", "considerations" with the specific items they refer to. "Performance issues" → "p95 latency rose from 120ms to 450ms". | `high` |
| 12 | **Prefer plain English** — "use" over "leverage"/"utilize"; "method" over "methodology"; "feature" over "functionality"; "because" over "due to the fact that". | `medium` |
| 13 | **No transition-word openers** — avoid "Additionally", "Furthermore", "Moreover", "In addition" at sentence start. | `medium` |
| 14 | **Varied sentence starts** — never open two consecutive sentences with the same word (especially "This", "It", "We", "The"). | `medium` |
| 15 | **Support claims with evidence** — never write "prior work shows" or "recent studies suggest" without naming the source. Never fabricate citations. Mark unverified claims `[UNVERIFIED]`. | `critical` |
| 16 | **Split long sentences** — split sentences over 30 words. Vary sentence length across paragraphs (mix short declarative with longer qualifying ones). | `high` |

#### BAD → GOOD Examples

- BAD: `This PR makes minor adjustments to fix an issue causing test failures.`
- GOOD: `Fixes a null-pointer crash in test_checkout_flow when the cart has a single item.`
- BAD: `We leverage state-of-the-art embedding models to unlock the retrieval pipeline's potential.`
- GOOD: `We use text-embedding-3-large, raising recall@10 by 7 points over ada-002.`

### Skills

Auto-loaded skills: `code-review-expert`, `file-editor-pro`, `git-workflow-master`, `permission-guard`, `systematic-debugging`, `brainstorming`, `testing-patterns`, `api-patterns`, `solo-code-harness`. Load via `kilo.json` instructions or context matching.

### Complex Tasks

17. **Socratic Gate:** For complex requests ("build X", "create Y", "refactor Z"), state 2-3 candidate approaches with their trade-offs and effort. Ask which one to take. Resolving ambiguity beats counting questions.
18. **Plan before implement:** Write numbered steps in goal-driven form — `1. [Action] → verify: [check]` — ending with `Done when: <observable success criteria>`. Present the plan. Wait for approval. Then execute.
19. **Synthesize, don't delegate blindly:** When spawning sub-agents (Task tool), read their findings and write specific implementation instructions with file paths and line numbers.

---

## Security Rules

See `.kilo/instruction/security-patterns.md` for full security rules — auto-loaded when editing auth, controllers, middleware, config, or `.env` files.

Key enforcement points:
- **ALL user input is untrusted** — validate type, length, format, and range
- **Use parameterized queries** for SQL — never string interpolation
- **Never hardcode credentials** — use environment variables
- **Passwords** must use bcrypt/scrypt/argon2 — never MD5/SHA1

---

## Session State Lifecycle (shared state)

Cross-engine session state lives in `.solocode/shared-state.db` (SQLite, local-only,
never committed), read and written through `tools/shared_state.py`'s `SharedState`
class. Engines with a lifecycle hook write it automatically; the rest call
`SharedState.add_session_entry` directly.

**Feature/task tracking is NOT in SQLite.** Those tables were removed on 2026-11-25,
because nothing ever wrote them. Track tasks with `git log`; record conventions,
gotchas and decisions in `.kilo/memory/MEMORY.md`.

### Startup

1. Session start surfaces a harness state block (`branch`, `sha`, `dirty`), written by the
   OpenCode plugin (`.opencode/plugins/harness/index.js`) on every model call and by the Kilo
   `session-start` hook (`.kilo/hooks/session/session-start.js`); the plugin also writes
   `.solocode/context-checkpoint.json` before a compaction.
2. Read `git log --oneline -10` and `.kilo/memory/MEMORY.md` for what is in progress.
   There is no `in-progress` feature row to wait for.

### Wrap-Up (before ending session)

1. Log the session: `state.add_session_entry(engine=..., model=..., summary="...")`.
   This is an audit trail, not memory. Nothing reads it at session start, so the
   newest entries do not reach the next session by themselves; read them on demand
   with `python tools/shared_state.py sessions`. The structured columns
   (`files_changed`, `commits`, `verification`) stay even though a caller may leave
   them empty: empty means that writer did not record them, not that nothing
   happened. Each engine calls `tools/shared_state.py` itself.
2. Record settled decisions in `.kilo/memory/MEMORY.md`'s `## Decisions` section.

### Context Compaction Continuity (CRITICAL)

A compaction summary lives only in the current context - it is NOT written to durable
memory. **Append any settled architectural or scope decision to
`.kilo/memory/MEMORY.md`'s `## Decisions` BEFORE it exists only inside a
soon-to-be-compacted summary.**

1. A real decision - architecture choice, engine/tool adoption, a fix that changes
   established behavior, a policy change - gets one bullet immediately, not at end of
   session.
2. One run of `python tools/generate_harness.py` (any `--harness` value) syncs the
   instruction, agent and skill-body mirrors; nothing is copied by hand. `.kilo/memory/`
   is the only copy of MEMORY.md.
3. The OpenCode plugin writes an objective checkpoint (branch, sha, message count) to
   `.solocode/context-checkpoint.json` before compaction, and `.opencode/plugins/harness`
   logs its own failures. A checkpoint is a reminder, not the decision: writing the bullet
   above is still yours to do.
4. Engines without such a hook apply the rule by hand: when a session runs long,
   checkpoint to `MEMORY.md` instead of trusting the engine's own summarization.

### Executor mode (write gate, default ON)

`.solocode/executor-mode` toggles whether the orchestrator may call
`Edit`/`Write`/`MultiEdit` directly. **Default is ON**: an absent or unreadable state
file keeps the gate active - fail closed, so a fresh clone or a deleted toggle cannot
disable it. Bash is never gated; the orchestrator still runs its own verification gates.

Enforcement differs per engine:

- **Kilo Code**: `.kilo/hooks/pre-tool-use/executor-mode.js` blocks the tool call with
  exit 2. `.gemini/antigravity/handoff/inbox/` and `.solocode/executor-mode` are exempt,
  so a gated session can still hand off a plan and switch the gate off.
- **OpenCode**: no hook layer, so `.opencode/plugins/harness/index.js` registers an
  `agent.transform` that re-reads the toggle and appends a wildcard deny on ONE agent,
  `GATED_AGENT` (`solocode-orchestrator`), then a short list of exact-file allows after
  it. Renaming that agent means updating that constant. Permission lists resolve
  last-match-wins, so the appended tail wins. Every other agent is untouched: the
  reviewers also declare `edit: * deny`, so "any denying agent" would unlock all of them.
  The appended entries carry `harness: "executor-mode"` and are stripped before the next
  append, so a reload never grows the list. `tools/opencode_delegate.py` still omits
  `--auto` for the orchestrator, so the split holds without the plugin. There is a
  per-path exemption (`SMALL_EDIT_PATHS`) and no block message here.

A small-edit exception keeps the gate affordable. The plugin cannot express "one line",
so the exception is a short list of exact file paths, appended as allows after the deny.
Each is a prose file whose edits the gates still check, and none is a wildcard. It is
listed in the plugin as `SMALL_EDIT_PATHS` and stays a human-reviewed list.

Disable with `echo off > .solocode/executor-mode`. Accepted off-values: `off`, `0`,
`disabled`, `false`, `no` (case-insensitive, trailing `# comment` ignored). Anything
else, including an empty file, keeps the gate closed.

## Delegation lanes

Four lanes, one model each. A model on the wrong lane fails at runtime, not at review
time, so check this table before editing `tools/config/model-roles.json` or
`tools/config/dispatch.json`.

| Model | Lane | Wrapper | Vendor |
|---|---|---|---|
| DeepSeek | OpenCode CLI | `tools/opencode_delegate.py` | `opencode-go` |
| Gemini | Antigravity CLI | `tools/antigravity_delegate.py` | Google Antigravity |
| ChatGPT | Codex CLI | `tools/free_delegate.py --platform chatgpt` | FreeModel |
| Claude | Claude Code CLI | `tools/free_delegate.py --platform claude` | FreeModel |

- **`tools/config/model-roles.json` feeds OpenCode agents, so it holds DeepSeek
  ids only.** A Gemini, Claude or GPT id there resolves in no OpenCode session and
  the agent fails when it runs. `tools/test_model_roles.py` pins the reachable set.
- **DeepSeek never goes through Antigravity**, and Antigravity never serves
  anything but Gemini. Measured 2026-11-29: `opencode-go` answered
  `deepseek-v4.1-flash` but refused `claude-sonnet-5.5`, `claude-opus-5.5`,
  `gpt-6-astra` and `gpt-6.1-sol` with `Unknown error`.

Claude and ChatGPT share one FreeModel quota: `$132/week` covers both, and
`$20 per 5h` applies to the pair.

**Independent review:** `tools/antigravity_delegate.py` and `tools/free_delegate.py` (Claude/ChatGPT; refuses a `tier=client` project unless `--allow-client-data` is passed) provide automated second-opinion lanes, while `python tools/review_pack.py --out <dir> --single-shot` writes a single-shot prompt for manual rounds sealed with `python tools/review_receipt.py record --reviewer ... --model ... --findings ...`.

### Which work goes to which lane

Propose a worker **proactively** when the work fits; availability depends on the
environment, and that is a prompt to consider delegation, not to always delegate.

OpenCode CLI, Kilo CLI and Antigravity CLI are headless. **OpenCode CLI is the primary
narrow executor and the orchestrator that plans and routes work**; Antigravity CLI takes
read-heavy or broad scopes. Writes require `--auto-approve` and an explicit `--allow-dir`;
the wrapper locks the shared-state directory and checks the post-run workspace scope.

| Work shape | Route to | Why |
|---|---|---|
| Read >5 files, then summarize/compare/audit | **Antigravity CLI** | Large context through a headless worker |
| Repo-wide survey — "where else does X appear?" | **Antigravity CLI** | Breadth is exactly its edge |
| Independent review of a design or diff | **Antigravity CLI** | A second model catches different things |
| Generate a CRUD module per entity | **OpenCode CLI**, one delegation per entity | One module per run; write the schema into the brief |
| Implement an API from a written spec | **OpenCode CLI**, one delegation per endpoint group | Endpoint groups do not depend on each other |
| Migrate data files to a new schema | **Antigravity CLI** with `--auto-approve --allow-dir` | One file per item, explicit output path |
| Audit code or docs against rules | **Antigravity CLI** (read-only) | Parallel per directory, large context |
| Implement a feature with adversarial review | **OpenCode CLI** to implement, **Antigravity CLI** to review | The reviewer is a different model from the author |
| UI verification, screenshots, recordings | **Antigravity GUI handoff** | The CLI cannot verify a rendered UI |
| Small mechanical edit, boilerplate, one test | **OpenCode CLI** | Headless — costs the user nothing |
| Scoped code writing behind an explicit fence | Antigravity CLI if broad, OpenCode CLI if narrow | Both need the fence stated in writing |
| Architecture / product / security decisions | **Neither — do it here** | Judgment is not delegable; the native advisor tool pairs the main model with a stronger model for a second opinion. |
| Anything needing this conversation's history | **Neither — do it here** | Workers are context-blind |

**Delegation, not workflow.** The native Workflow tool went with the Claude Code engine (removed 2026-11-24), so there is no `parallel()`/`pipeline()` runtime: parallel work is *parallel delegations*, one wrapper call per item, run concurrently, each with its own fence, and `.agents/workflows/*.js` are designs to copy into a brief, never runnable commands. Thresholds: **one delegation** under ~200 items with the brief inside one context; **split it** above that, or when each item needs its own fence.

**Verification is mandatory.** Every controlled test of worker engines produced at least
one error invisible in its own self-summary: the evidence is reliable, the self-assessment
is not. Re-run the commands, run the real gates, and mutation-test any new check.
- In an A/B drill, keep the verifier outside every worker's readable tree: a worker rooted
  at the drill directory reads a sibling `verifier/` folder and runs the suite itself, so
  only an arm fenced to its own subdirectory stays blind.
- Re-count a worker's evidence table, not just its verdict: one PASS review with a real
  command per row still reported 10 tests for a 5-test file.

### Antigravity as a CLI worker

**solocode-orchestrator runs in OpenCode: it dispatches and verifies the diff, reaching
Gemini through `agy`** alongside the OpenCode and Kilo CLI lanes. Four more facts:

- `--auto-approve` and `--allow-tools` are mutually exclusive; combining them exits 2.
- `--allow-dir` is resolved relative to `--target-dir`, not the repo root, and must be a
  proper subdirectory; `.` is rejected. A repo-root file therefore has no fence: setting
  `--target-dir` to the parent only works when that parent is small, because the wrapper
  snapshots the whole target.
- A write into a control path (`tools/`, `.kilo/hooks/`, `.github/scripts/`, `AGENTS.md`)
  is refused with exit 3 unless `--allow-control-paths` is passed. Pass it only when the
  task is maintaining this harness.
- Tier: `gemini-4-hydrogen-medium` is the floor; `-high` for review and any merge-gating
  verdict. `-low` is for read-only lookups only, never for edits or behind
  `--auto-approve`. If Hydrogen is unavailable the run fails rather than downgrading to a
  retired id. A timeout is a budget failure, not a quality one: 600 s generation-only,
  900 s with commands.

GUI handoff for rendered UI: plan to `.gemini/antigravity/handoff/inbox/<slug>-plan.md`.
Full guides: `.gemini/antigravity/orchestrators/cli-worker-delegation.md` and
`.kilo/skill/gemini-delegation/SKILL.md`.

## Git Commit Convention

End commit message with: `Co-Authored-By: Solo-Code <admin@solo-code.com>`

See `.kilo/skill/git-workflow-master/SKILL.md` for full commit format, types, and style rules.

---

## Memory System

Persistent memory at `.kilo/memory/`. The AI reads `MEMORY.md` at session start. Use `/remember` to save conventions, gotchas, and preferences that should survive across sessions.

---

## Known Constraints

- **No runtime bypass**: Do not use `node`, `python` to bypass bash permission restrictions
- **Windows shell**: Commands run in PowerShell, not bash. Use `; if ($?) { }` not `&&`
- **Prefer specialized tools**: Use `Read`, `Edit`, `Glob`, `Grep` — never `Get-Content`, `Set-Content`, `Select-String`
- **Security scan required**: `python .github/scripts/security_scan.py .` must pass before any commit
- **No undocumented file creation**: Never create *.md documentation unless explicitly requested

---

## Not Allowed

These actions are prohibited regardless of permission mode:

- Modifying `.github/workflows/` or CI/CD pipeline configuration without explicit instruction
- Installing new npm/pip/cargo dependencies without explicit instruction
- Modifying `.kilo/hooks/hooks.json` hook configuration
- Editing `.kilo/instruction/security-patterns.md` security rules
- Deleting any file without explicit user approval
- Force-pushing to `main` or `master` branches
- Using `git commit --no-verify` or `git commit -n`

---

## Escalation

If the agent cannot proceed without a decision that falls outside its permitted scope:

1. **Stop** — do not make assumptions or guess.
2. **Describe the blocker** — what decision is needed, what options exist, what the trade-offs are.
3. **Wait for explicit instruction** — do not proceed until the user responds.

---

## Verification Gates

Before marking any task complete, verify:
- [ ] `python .github/scripts/security_scan.py .` passes
- [ ] `python .github/scripts/checklist.py .` passes
- [ ] `python .github/scripts/check_skips.py tools/` passes (0 unauthorized skips)
- [ ] No console.log/debug statements in production code
- [ ] Commit message follows project conventions

---

## Language

When user speaks Vietnamese → respond in Vietnamese. Code comments and variable names remain in English.
