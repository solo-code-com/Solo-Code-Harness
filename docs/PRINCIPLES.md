# Design Principles

The durable decision rules for Solo-Code Harness, in priority order. When two
principles conflict, the earlier one wins. Agents: load this file before
proposing options on any tradeoff. Humans approve changes to this file.

## P1 — Fail Closed Over Convenience

**Rule:** When guard reliability or safety enforcement conflicts with developer convenience or graceful fallback, we choose fail-closed denial.
**Because:** A silent fallback to permissive mode defeats the entire point of a safety harness; a noisy block is immediately visible and fixable.
**Example:** Missing or invalid `.harness-tier` defaults to the strictest `client` tier. Malformed or oversized (>1 MiB) JSON stdin in `guard_hook.py` / `gate-guard.js` exits with code `2` (deny).

## P2 — Stdlib-Only Runtime Over Third-Party Convenience

**Rule:** When adding an external PyPI/npm package conflicts with zero-dependency portability in `tools/` or `.github/scripts/`, we choose Python standard library only.
**Because:** The harness deploys as a single-file zipapp (`solocode.pyz`) and runs inside arbitrary target repos without polluting their virtualenvs or breaking offline environments.
**Example:** We implemented AST mutation testing (`mutate_security.py`), BM25 skill routing (`skill_router.py`), and decision checking (`decision_check.py`) in pure stdlib rather than pulling in `mutmut`, `rank-bm25`, or `pydantic`.

## P3 — Strict Harness/Project Boundary Over Auto-Fixing

**Rule:** When fixing a project bug would require editing harness files (or vice versa), we choose to keep the boundary strict and report the defect rather than cross-editing.
**Because:** Agents that weaken rules or gates to make a project test pass silently destroy governance across the entire workspace.
**Example:** `.harness.lock` explicitly separates `.kilo/`, `.opencode/`, `.gemini/`, and `[shared_files]` from project code; `PRINCIPLES.md` and `GOALS.md` are never copied from the harness repo into deployed target repos.

## P4 — Single Generation Root Over Hand-Synced Mirrors

**Rule:** When editing an engine-specific file (`.opencode/`, `.gemini/`) directly is faster than updating `.kilo/` and regenerating, we choose to edit `.kilo/` and run `generate_harness.py`.
**Because:** Hand-edited mirrors drift silently across engines and break parity between Kilo, OpenCode, and Gemini sessions.
**Example:** All 57 skills and instructions live canonically under `.kilo/`, and `checklist.py` enforces mirror freshness automatically via `ensure_mirrors_if_stale()`.

## P5 — Hard Checks Over Prose Advice

**Rule:** When a rule can be enforced mechanically by a script, test, or hook vs. written as prose in `AGENTS.md`, we choose the mechanical check.
**Because:** Prose instructions decay under long-context pressure; deterministic exit codes in CI and pre-tool hooks cannot be forgotten or talked around.
**Example:** Instead of asking agents to "avoid unconditional test skips" or "keep stdlib-only imports", we enforce them with `check_skips.py` and `check_stdlib_only.py` in `checklist.py`.

## P6 — Token Budget Discipline Over Loading Everything

**Rule:** When passing full static context or all skill bodies conflicts with keeping session token overhead low, we choose selective routing and compaction.
**Because:** Loading all 54+ skills consumes ~131k tokens before the first user turn, degrading reasoning quality and inflating API cost.
**Example:** `skill_router.py` injects at most 1–3 relevant skills per prompt under a 300-token hint cap, and `context_pack.py --compact` trims handoff size by 86.3%.

## P7 — Verified Evidence Over Speculative Promotion

**Rule:** When shipping a new rule, skill, or optimization conflicts with proving it prevents a real failure mode or improves a metric, we choose to block promotion until measured.
**Because:** Unverified rules accumulate into bloat that slows down agents without improving output quality.
**Example:** Model-generated skills stay quarantined in `.solocode/skill-proposals/` until their canary command passes and a human manually promotes them via `skill_proposal.py`.

## Changelog

- 2026-12-30 — Initial set (P1–P7), distilled from `AGENTS.md`, `harness-design-intent.md`, and `CHANGELOG.md` v4.5.1.
