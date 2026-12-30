# Requirement: model role assignment per scenario

Status: ACTIVE. This file is the requirement, not the design. Check it before
changing a role; check it again after, to see whether the change answers it.

Written 2026-11-29 from the operator's own words over one session. Where a claim
here was measured, the measurement is recorded; where it was not, it says so.

---

## R1. Four lanes, one vendor each

A model belongs to exactly one transport. Putting it on the wrong lane fails at
runtime, silently.

| Model | Lane | Wrapper | Vendor |
|---|---|---|---|
| DeepSeek | OpenCode CLI | `tools/opencode_delegate.py` | `opencode-go` |
| Gemini | Antigravity CLI (`agy.exe`) & GUI Handoff | `tools/antigravity_delegate.py` (CLI; default from `tools/config/gemini-roles.json`) + `.gemini/antigravity/handoff/` (GUI) | Google Antigravity |
| ChatGPT | Codex CLI | `tools/free_delegate.py --platform chatgpt` | FreeModel |
| Claude | Claude Code CLI | `tools/free_delegate.py --platform claude` | FreeModel |

DeepSeek never travels through Antigravity. Antigravity never serves anything but
Gemini. Also accepted on the OpenCode lane: `beam` and `qwen`, because those are
models the operator tests by hand there -- they are not roles in the config.

**Measured 2026-11-29:** `opencode-go` answered `deepseek-v4.1-flash`,
`claude-haiku-5-5`, `gemini-4-argon`, `qwen3.8-flash`, `glm-5.3`, `qwen3.8-max`
and `mimo-v2.6-pro`, and refused `claude-sonnet-5.5`, `claude-opus-5.5`,
`gpt-6-astra` and `gpt-6.1-sol` with `Unknown error`.

## R2. `model-roles.json` holds DeepSeek ids only

It feeds the OpenCode agents (`tools/opencode_engine._build_agent_models`). A
Gemini, Claude or GPT id there resolves in no OpenCode session.

`routing_brains` is part of that file and is subject to the same rule: measured
2026-11-29, it still named `opencode-go/claude-haiku-5-5`, and with `jev-router`
absent the orchestrator fell to Haiku. That is R2 violated inside the file R2
governs.

## R3. Role assignment is config, not code

Changing which model a role runs must be a config edit. It must not require
editing a test, a script, or any `.py` file.

A test may assert a property (the id is reachable on that lane, the tier suits the
role). A test must not pin the value of a role, because a pinned value turns every
deliberate re-assignment into a code change.

**Closed 2026-11-29.** The `approved` dict is gone. The guard is a property now:
each id resolves on the lane, no cheap model sits in an exacting role, the brain
chain has a distinct fallback, and this module holds no role->model literal.
Measured: moving `mechanical` to a different valid model passes without a test
edit; pointing it at a GPT id fails (3 tests); a cheap model in `independent-review`
fails (3 tests).

## R4. Scenarios select roles by situation

Four task roles exist today (`code`, `review`, `discuss`, `fast`). They describe
the kind of work, not the situation. The operator asked for scenarios: "before a
merge use the strongest reviewer", "when quota is gone use the cheapest", "credit
expires in 30 days so spend it".

**Gap at the time of writing:** no `scenarios` block exists in
`tools/config/dispatch.json`. Not implemented. Open question for the operator:
whether the scenario layer is wanted at all, given that a project override in
`.solocode/dispatch.json` already changes a role's model without touching code.

## R5. Model lists change; the harness must not treat that as drift

Providers add and remove models continuously. A configured model that the
provider's `/v1/models` does not list is not necessarily wrong:
`gpt-6.2-sol` and `gpt-6.2-astra` answer a live request while being absent from
`GET https://api.freemodel.dev/v1/models` (measured 2026-11-29).

So: the static list in `tools/config/model-pricing.json` is the source of truth
for the FreeModel lane, not the probe cache at `.solocode/free_arm/models.json`.
The cache is for "what does the vendor advertise today", never for validating a
dispatch id.

## R6. A model must not appear in config without a recorded decision

`qwen3.8-flash` entered `model-roles.json` through commit `2c70ee5`, authored by
`Review Receipt Tests <tests@example.com>` -- a bulk provider migration, no
benchmark, no rationale, and `deep-reasoning` fell from Opus to Haiku in the same
commit. Nobody chose it.

The guard is not "forbid unusual models": testing `beam` or `qwen` by hand is
legitimate and never touches this file. The guard is that this file changes only
when a person decides.

## R7. Budgets are shared and expiring

- FreeModel: `$132/week` covering **both** Claude and ChatGPT, plus `$20/5h`.
- `opencode-go`: `$100` prepaid, a free daily quota that absorbs most work, and a
  **30-day expiry**.
- `commandcode`: `$100` prepaid, **no free tier**, same 30-day expiry.
- Gemini: four Pro accounts, quota resets every 5 hours.

Consequence: underspending is the failure mode, not overspending. Measured lifetime
FreeModel spend was `$102.56` against a `$572/month` cap -- 1.6 percent used.

Because `commandcode` has no free tier it drains faster per unit of work, so it
should be allowed to sit **lower** than `opencode-go`, which can still run at zero
credit.

## R8. Unknown daily quota on opencode-go

The operator reports a daily free allowance of unknown size. Measured: 9,596
steps on `opencode-go/deepseek-v4.1-flash` with 3,759M cache reads and `$0.00`
charged. The size of the allowance is **not known** and is not asserted here.

## R9. Context must survive a session

The harness stores history in several places. The operator's concern, in their
words: an agent that opens a session as if new, when the project keeps files
specifically to prevent that.

| Store | Size at 2026-11-29 | Loaded automatically |
|---|---|---|
| `.kilo/memory/MEMORY.md` | 7,880 chars | yes, capped at 8,000 |
| `.kilo/memory/decisions-archive.md` | 102,730 chars | no |
| `.kilo/memory/harness-design-intent.md` | 3,106 chars | no |
| `.solocode/shared-state.db` | 1,000 `session_log` rows | only if queried |
| `.solocode/portfolio.db` | 370 runs | only if queried |

**Gap at the time of writing:** the architectural knowledge most needed at session
start (which lane carries which model) existed in none of these, which is why it
was re-derived wrongly three times in one session. The lane table is now in
`AGENTS.md`; whether that is enough is open.

## R10. Verification is a gate, not a courtesy

Every non-trivial change is reviewed by a model other than the one that wrote it,
and the review is recorded as a receipt. Measured over a single change: three
review rounds found 12 defects a green 493-test suite did not.

---

## Post-fix verification (2026-11-29)

Two lane violations were found by an independent review and are now closed:

- `router.py` paired `survey` with `cli:antigravity` and the `fast-broad` role,
  which resolves to a DeepSeek id: `router.route("survey the codebase")` printed
  `worker: cli:antigravity, model: opencode-go/deepseek-v4.1-flash`. A survey route
  now carries no role; the Antigravity wrapper supplies its own Gemini default.
  Mutation-tested: restoring the role fails `test_router.py`.
- `dispatch.py` accepted a cross-lane project override and emitted
  `antigravity_delegate.py ... --model opencode-go/deepseek-v4.1-flash`. Overrides
  are now checked against the family's namespace and a mismatched one is refused
  with a warning, falling back to the family default. Three tests pin it.
- `routing_brains` named `opencode-go/claude-haiku-5-5`, which is the Claude lane
  spent through FreeModel, not the DeepSeek lane. With `jev-router` absent the
  orchestrator fell to it. Now `deepseek-v4-pro` (probed: answers on that lane).

## Post-fix verification (2026-11-30)

Five review rounds over one change found 23 defects; a green suite found none of
them. Six of the 23 were introduced by the fixes themselves, which is the pattern
worth recording: every fix adds a code path or a guard, and the next round reviews
that new code with fresh eyes. The durable lesson is to fix at the chokepoint
rather than at each call site, and to make a guard fail closed instead of
defaulting.

Closed by this round:

- `router.py` paired a worker with another vendor's model on three paths, not one:
  `route(force_worker=...)`, and both advisor paths in `decide_route`/`jev_route`.
  All three now go through one lane check, and every declared worker is classified
  explicitly (`_WORKER_VENDOR`), so an unclassified worker accepts no model.
  Mutation-tested: dropping any worker from the map, or any of the four
  `worker: none` early stops losing `"model": None`, fails `test_router.py`.
- `dispatch.py` checked the lane prefix but not the catalogue, so
  `gemini-4-hydrogen-unknown` reached `--model`. `model_exists_for_lane` now
  requires both, on the cost tier, the project override and the family default.
  The DeepSeek catalogue resolves when `dispatch.py` runs as a script, and an
  unreadable catalogue refuses the arm instead of permitting any id.
  Mutation-tested: reverting any of the three call sites to the lane-only check
  fails `test_dispatch_plan.py`.
- `test_model_roles.py` pinned the orchestrator to one literal and listed three of
  the six DeepSeek ids the catalog declares. Both are derived now.
  **Command:** set `roles.orchestrator` to `opencode-go/deepseek-v4.1-flash-fast`
  and run `pytest tools/test_model_roles.py tools/test_generate_harness.py` — 40
  pass, no test edit. That is R3.

## What "answers the requirement" means

A change answers this requirement when all of the following hold. Each is
falsifiable by a command, and a claim without one is not evidence.

1. Every id in `model-roles.json` (including `routing_brains`) resolves on the
   OpenCode lane. **Command:** `python -m pytest tools/test_model_roles.py`.
2. Every id in `dispatch.json` exists for the CLI its family names.
   **Command:** `python -m pytest tools/test_dispatch_plan.py`.
3. Re-assigning a role needs a config edit only -- no test edit.
   **Command:** change a role, run pytest, expect green.
4. A scenario can be selected without editing code. **Command:** pending R4.
5. Gates green. **Command:** `python .github/scripts/checklist.py .`.

R3 is closed (measured 2026-11-30: a role moved to another legal DeepSeek id
needs no test edit). R4 and R9 remain open. Do not report this requirement as met
while either is.

## Recorded Decision (2026-12-30): `review` -> `cli:antigravity` & `gemini-roles.json` (R2, R3, R6)

- `tools/router.py` (`RULES_VERSION = "v4"`) routes `review` to `cli:antigravity` (with `harness_profile = "strict"`, while `survey` stays `"lean"`). `subagent:code-reviewer` remains in `DECLARED_WORKERS` for explicit `force_worker`.
- Gemini lane defaults live in `tools/config/gemini-roles.json` (`review`/`survey` = `gemini-4-hydrogen-medium`, `escalation.review` = `gemini-4-hydrogen-high`), keeping `tools/config/model-roles.json` DeepSeek-only (R2).
- `tools/antigravity_delegate.py` resolves `--model` -> `.env` `SOLOCODE_MODEL_ANTIGRAVITY` -> `gemini-roles.json` -> fallback, and `tools/antigravity_probe.py` reads `expected_models` from `gemini-roles.json`.
- **Migration condition to `gemini-4-helium-medium`:** Only update `gemini-roles.json`, `dispatch.json`, and `model-pricing.json` after `python tools/antigravity_probe.py --json` (`agy.exe models`) confirms the account serves `gemini-4-helium-medium`.
- **Migrated to `gemini-helium-*` (2026-12-30, R3 & R6):** `python tools/antigravity_probe.py --json` confirmed `agy.exe` serves `gemini-helium-{low,medium,high,xhigh}` (without `-4-`), and `python tools/antigravity_delegate.py "Reply READY only" --model gemini-helium-medium` passed (`exit=0`, `READY`, `13.9s`). Updated `gemini-roles.json`, `dispatch.json`, and `model-pricing.json` (keeping `gemini-4-hydrogen-*` for historical metering) via config-only edits.
