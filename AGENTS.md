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

This file is the map, not the manual. **Kilo** reads `.kilo/` (the source of truth), **OpenCode** reads `.opencode/` generated from it, and **Gemini** reads `.gemini/antigravity/`. A section that names a `.kilo/` path is Kilo-specific. Other engines use their mirrored equivalent. Long operational detail lives in [docs/agents-reference.md](docs/agents-reference.md).

**Data-tier marker.** The tier gate resolves `.harness-tier` upward from the working directory: `client`, `personal` or `public`. Missing, unreadable or invalid means `client`, the strictest tier, so the default is safe. A `client` project refuses to start when a banned provider appears in its config or environment. Add `personal` or `public` only when a project must reach a provider that `client` refuses. The marker is a permission, not a preference.

**Session hooks (OpenCode v2):** `.opencode/plugins/harness/index.js` adds a `<harness state>branch=… sha=… dirty=…` block on every model call, a `<handoff>` block once per session from `.solocode/context-checkpoint.json`, and a checkpoint written before compaction. A missing `@opencode/plugin` cannot break a session, and failures land in `.solocode/harness-plugin.log`.

## Harness Boundaries (READ FIRST)

> **DO NOT CONFUSE harness files with project source code.**

| If the file path starts with... | Then it is... | Action |
|----------------------------------|---------------|--------|
| `.kilo/`, `.gemini/`, `.opencode/`, `.agents/` | Harness engine | Rules/skills/hooks for AI behavior, not project logic |
| `.contracts/` | Harness sub-agent contracts | Status contracts for delegated agents |
| `.github/`, `.vscode/`, `tools/` | **Shared** | Only the exact paths under `[shared_files]` in `.harness.lock` are harness. Everything else here is project code. |
| `AGENTS.md`, `agent.yaml`, `kilo.jsonc`, `opencode.json`, `.mcp.json`, `Makefile`, `opencode-env.ps1`, `init.sh`, `verify.sh`, `.harness.lock`, `.solocode/`, `.pre-commit-config.yaml` | Harness config | Agent behavior configuration, not application config |
| **Everything else** | **Project code** | Your actual application, which is what you modify |

**Key rule:** Never modify harness files to fix a project bug. Never modify project files to fix a harness issue. Read `.harness.lock` for the authoritative boundary list.

## Self-Verification Handshake

When asked "Is Solo-Code Harness active?" or "What rules apply here?", answer:
`Solo-Code Harness active: behavior rules, anti-hallucination rules, security rules, prose quality rules, 57 skills (.kilo/), 16 agents, hooks enabled (Kilo) and the OpenCode plugin. Use /verify to validate.`

## Request Classification (STEP 1 — BEFORE ANY TOOL)

| Type             | Trigger                                   | Action                                              |
| ---------------- | ----------------------------------------- | --------------------------------------------------- |
| **QUESTION**     | "what is", "explain", "how does"          | Text only. No tools unless reading files is essential. |
| **SIMPLE EDIT**  | Single-file fix, typo, small change       | Read → Edit → Verify                                |
| **COMPLEX TASK** | "build", "create", "refactor", multi-file | Plan → Get approval → Implement → Verify            |
| **DESTRUCTIVE**  | "delete", "rm", "drop", "force push"      | **STOP** → Ask explicit permission → Wait for "yes" |
| **REVIEW**       | "review", "audit", "check this PR"        | Load code-review-expert skill                       |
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

A-1. **Verify library existence before using it.** Check `package.json`, `requirements.txt`, `Cargo.toml`, or imports for the actual installed version. If you cannot verify, mark `// VERIFY: <lib>.<symbol> against version X` and flag the uncertainty.
A-2. **No invented function signatures, parameter names, or return types.** Never guess a library's API. If the library isn't in the project, propose installing it before writing code that depends on it. Silent stubs are worse than refusal.
A-3. **Compiling does not mean correct.** Confirm the code does what its name promises, not just what it returns. Before validating, list at least two failure modes: empty input, boundary values, or state assumptions.
A-4. **No restated-code comments.** Comments must explain WHY, not paraphrase WHAT the code does. A comment repeating the code is noise. Never write self-referential comments like "used by X flow" or "added for issue Y" — those belong in commit messages.
A-5. **Acknowledge uncertainty explicitly.** If you do not know something, say "I do not know" or "I need to verify X". Do not invent a plausible-sounding answer. When generating code with hidden trade-offs (new dependency, async pattern, data structure choice), name the trade-off in the response.
A-6. **Loop detection (DeerFlow threshold).** If the same tool is called 3+ times consecutively with the same parameters, change strategy immediately. At 5+ consecutive identical tool calls — stop, report the loop to the user, and wait for instruction. The `context-monitor.js` hook warns when a window of tool calls looks loop-like; it exits 0, so the 3+/5+ threshold above is still on you to apply.

### Prose Quality

Rules 9 to 16 cover needless words, dying metaphors, concrete terms, plain English and evidence for claims. The table and BAD→GOOD examples are in [docs/agents-reference.md](docs/agents-reference.md).

### Complex Tasks

17. **Socratic Gate:** For complex requests ("build X", "create Y", "refactor Z"), state 2-3 candidate approaches with their trade-offs and effort. Ask which one to take. Resolving ambiguity beats counting questions. Before proposing architectural or feature changes, check `docs/PRINCIPLES.md` and `docs/GOALS.md` (if present).
18. **Plan before implement:** Write numbered steps in goal-driven form — `1. [Action] → verify: [check]` — ending with `Done when: <observable success criteria>`. Present the plan. Wait for approval. Then execute.
19. **Synthesize, don't delegate blindly:** When spawning sub-agents (Task tool), read their findings and write specific implementation instructions with file paths and line numbers.
## Security Rules

See `.kilo/instruction/security-patterns.md` for full security rules — auto-loaded when editing auth, controllers, middleware, config, or `.env` files.

Key enforcement points:
- **ALL user input is untrusted** — validate type, length, format, and range
- **Use parameterized queries** for SQL — never string interpolation
- **Never hardcode credentials** — use environment variables
- **Passwords** must use bcrypt/scrypt/argon2 — never MD5/SHA1
## Delegation Lanes

Four lanes, one model each. A model on the wrong lane fails at runtime, not at review time.

| Model | Lane | Wrapper | Vendor |
|---|---|---|---|
| DeepSeek | OpenCode CLI | `tools/opencode_delegate.py` | `opencode-go` |
| Gemini | Antigravity CLI | `tools/antigravity_delegate.py` | Google Antigravity |
| ChatGPT | Codex CLI | `tools/free_delegate.py --platform chatgpt` | FreeModel |
| Claude | Claude Code CLI | `tools/free_delegate.py --platform claude` | FreeModel |

- **`tools/config/model-roles.json` holds DeepSeek ids only.** A Gemini, Claude or GPT id there resolves in no OpenCode session, so the agent fails when it runs.
- **DeepSeek never goes through Antigravity**, and Antigravity never serves anything but Gemini.

The work-shape assignment table and the `agy` rules are in [docs/agents-reference.md](docs/agents-reference.md).
## Session State and Executor Mode

- Cross-engine state lives in `.solocode/shared-state.db`, written through `tools/shared_state.py`. Log sessions at wrap-up and record settled decisions in `.kilo/memory/MEMORY.md`.
- Before a long session compacts, append any settled decision to `.kilo/memory/MEMORY.md`. A compaction summary is not durable memory.
- Executor mode is ON by default (`.solocode/executor-mode`). The orchestrator may not call `Edit`/`Write`/`MultiEdit` while it is active.
- Fail closed: an absent or unreadable toggle keeps the gate active. Kilo enforces it with a hook, OpenCode with a plugin.
- Startup, wrap-up, compaction and the per-engine enforcement detail are in [docs/agents-reference.md](docs/agents-reference.md).
## Git Commit Convention

End commit message with: `Co-Authored-By: Solo-Code <admin@solo-code.com>`

See `.kilo/skill/git-workflow-master/SKILL.md` for full commit format, types, and style rules.
## Memory System

Persistent memory at `.kilo/memory/`. The AI reads `MEMORY.md` at session start. Use `/remember` to save conventions, gotchas, and preferences that should survive across sessions.
## Known Constraints

- **No runtime bypass**: Do not use `node`, `python` to bypass bash permission restrictions
- **Windows shell**: Commands run in PowerShell, not bash. Use `; if ($?) { }` not `&&`
- **Prefer specialized tools**: Use `Read`, `Edit`, `Glob`, `Grep` — never `Get-Content`, `Set-Content`, `Select-String`
- **Security scan required**: `python .github/scripts/security_scan.py .` must pass before any commit
- **No undocumented file creation**: Never create *.md documentation unless explicitly requested
## Not Allowed

These actions are prohibited regardless of permission mode:

- Modifying `.github/workflows/` or CI/CD pipeline configuration without explicit instruction
- Installing new npm/pip/cargo dependencies without explicit instruction
- Modifying `.kilo/hooks/hooks.json` hook configuration
- Editing `.kilo/instruction/security-patterns.md` security rules
- Deleting any file without explicit user approval
- Force-pushing to `main` or `master` branches
- Using `git commit --no-verify` or `git commit -n`
## Escalation

If the agent cannot proceed without a decision that falls outside its permitted scope:

1. **Stop** — do not make assumptions or guess.
2. **Describe the blocker** — what decision is needed, what options exist, what the trade-offs are.
3. **Wait for explicit instruction** — do not proceed until the user responds.
## Verification Gates

Before marking any task complete, verify:
- [ ] `python .github/scripts/security_scan.py .` passes
- [ ] `python .github/scripts/checklist.py .` passes
- [ ] `python .github/scripts/check_skips.py tools/` passes (0 unauthorized skips)
- [ ] No console.log/debug statements in production code
- [ ] Commit message follows project conventions
## Reference Map

- [docs/agents-reference.md](docs/agents-reference.md): provider internals, escape hatch, anti-staleness, surgical-change rules, prose quality, skills list, executor mode, work-shape routing, `agy` rules, session lifecycle.
- `SPEC.md`: the harness specification.
- `.harness.lock`: the authoritative harness boundary list.
- `.kilo/memory/MEMORY.md`: conventions, gotchas and decisions that survive a session.
## Language

When user speaks Vietnamese → respond in Vietnamese. Code comments and variable names remain in English.
