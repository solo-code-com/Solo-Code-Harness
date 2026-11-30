# Model Roles and Lane Assignment Review Log

Commit `6c8cc4d` (`feat(models): assign model roles per lane, not per file`) updated 16 files to enforce single-vendor lanes across OpenCode (`deepseek`), Antigravity (`gemini`), and FreeModel (`claude`, `chatgpt`) without hardcoding role-to-model pins in tests. The 16 files are `AGENTS.md`, `opencode.json`, `docs/how-harness-works.md`, `.harness.lock`, `.kilo/memory/MEMORY.md`, `.kilo/memory/decisions-archive.md`, `tools/config/dispatch.json`, `tools/config/model-pricing.json`, `tools/config/model-roles.json`, `tools/dispatch.py`, `tools/router.py`, `tools/test_claude_guard.py`, `tools/test_dispatch_plan.py`, `tools/test_generate_harness.py`, `tools/test_model_roles.py`, and `tools/test_router.py`.

## Review rounds

All listed `.solocode/audit/` transcripts and `.solocode/reviews/*.json` receipts were readable. Receipt `1bdeced17253a483a480c4e24bf93ce5ac37680524aaf9e9419c44c16711ddc0.json` (2026-11-30, `gemini-4-hydrogen-high`, 16 files, 1,181 lines) records the final pass for `6c8cc4d`.

| Source file | Numbered findings | Severities | What the round was about |
|---|---|---|---|
| `review-roles.txt` | 3 | 1 high, 2 medium | Early audit of `roles-diff.txt` (`dispatch.json`, `test_model_roles.py`, `test_claude_guard.py`) |
| `review-lanes-gemini.txt` | 5 | 2 high, 2 medium, 1 low | Lane isolation across `model-roles.json`, `router.py`, `dispatch.py`, and catalogs |
| `final-gemini.txt` | 7 | 1 high, 4 medium, 2 low | Initial R1-R10 requirement audit of the model-role and lane change |
| `final-gemini-2.txt` | 5 | 1 high, 2 medium, 2 low | Re-check of round 1 plus advisor routing, lane defaults, and R3 pins |
| `final-gemini-3.txt` | 5 | 1 high, 2 medium, 2 low | Verification of fixes A-E plus `plan()` `--model None`, catalog pins, and `_accept_worker` |
| `final-gemini-4.txt` | 5 | 0 high, 3 medium, 2 low | Verification of fixes A-E plus unknown-id filtering, `cost` fallback, and `_WORKER_VENDOR` |
| `final-gemini-5.txt` | 6 | 2 high, 2 medium, 2 low | Verification of lane/catalog fixes plus script `sys.path`, early stops, and default vendor |
| `final-gemini-6.txt` | 3 | 0 high, 1 medium, 2 low | Verification of fixes A-F plus early-stop test gaps and empty defaults |
| `final-gemini-7.txt` | 1 | 0 high, 1 medium, 0 low | Final check of early-stop test assertions and `dispatch.json` regression sweep |
| `review-gemini-high.txt` | 4 | 0 high, 1 medium, 3 low | Prior `dispatch-diff.txt` fallback change (commit `4aeb9c2`, receipts `f5cbba52`, `e6ee5e77`) |
| `review-gemini-high-2.txt` | 1 | 0 high, 1 medium, 0 low | Follow-up on `4aeb9c2` flagging stale `.harness.lock` `content_fingerprint` |
| `review-gemini-confirm.txt` | 0 | 4 prose sections | Prior guard-regex parity check (`guard-design-decision.md`, outside model-roles) |
| `review-secret.txt` | 5 | 2 high, 3 medium | Prior `secret-scan.js` hook review (`secret-diff.txt`, commit `0ac1e4e`) |
| `review-secret-2.txt` | 7 | 2 high, 5 medium | Prior `secret-scan.js` round 2 (`secret-diff.txt`) |
| `review-secret-3.txt` | 7 | 3 high, 3 medium, 1 low | Prior `secret-scan.js` round 3 (`secret-diff.txt`) |
| `review-secret-4.txt` | 4 | 3 high, 0 medium, 1 low | Prior `secret-scan.js` round 4 (`secret-diff.txt`) |
| `review-secret-5.txt` | 0 | none ("No findings.") | Prior repo-wide false-positive scan for `secret-scan.js` |

## Most consequential defects

- **high** — `tools/config/dispatch.json` set `families.claude.models.code` to `"claude-sonnet-5.5"` (OpenCode dot notation) instead of `"claude-sonnet-5-5"`, passing an unprobed id to the Claude CLI (`review-roles.txt`).
- **high** — `tools/config/model-roles.json` left `routing_brains[1]` as `"opencode-go/claude-haiku-5-5"`, silently routing `solocode-orchestrator` onto Claude Haiku when `jev-router` was absent while test and catalog checks skipped `routing_brains` (`review-lanes-gemini.txt`).
- **high** — `tools/router.py` paired `"survey"` (`cli:antigravity`) with `fast-broad` (`review-lanes-gemini.txt`), and later let `decide_route()` and `jev_route()` overwrite `worker` with an advisor choice without checking `_worker_lane_mismatch`, emitting DeepSeek models for Antigravity (`final-gemini-2.txt`).
- **high** — `tools/dispatch.py` `plan()` did not skip a candidate arm when `pick_model()` returned `None` for an off-lane model, formatting `--model None` into the emitted command (`final-gemini-3.txt`).
- **high** — `tools/dispatch.py` `_deepseek_ids()` imported `tools.opencode_engine` without adding `ROOT` to `sys.path`, so direct script runs returned an empty set and accepted invented `opencode-go/deepseek-*` ids (`final-gemini-5.txt`).
- **high** — `tools/router.py` left `model` set on all four `decide_route()` early-stop paths returning `worker: "none"`, keeping a DeepSeek model attached to a stopped route (`final-gemini-5.txt`).
- **medium** — `tools/router.py` defaulted unknown workers to `_DEFAULT_WORKER_VENDOR = "deepseek"`, silently misclassifying any future non-DeepSeek worker added to `DECLARED_WORKERS` (`final-gemini-5.txt`).
- **medium** — `tools/test_model_roles.py` and `tools/test_generate_harness.py` pinned `orchestrator` to a literal (`final-gemini-2.txt`), and `OPENCODE_REACHABLE` omitted three DeepSeek catalog variants, blocking config-only reassignment under R3 (`final-gemini-3.txt`).

## Six were introduced by the fixes

Section `Post-fix verification (2026-11-30)` of `docs/requirements/model-role-assignment.md` states that six of 23 defects came from the fixes themselves and records the closed safeguards: explicit `_WORKER_VENDOR` mapping, clearing `model` on `worker: "none"` early stops, resolving and failing closed in `model_exists_for_lane`, and deriving `OPENCODE_REACHABLE`. That section summarizes the closed work rather than enumerating six separate defect titles.

In the audit transcripts (`final-gemini-2.txt` through `final-gemini-6.txt`), the concrete defects introduced by prior fixes are:
1. New `test_every_cost_entry_is_on_its_family_lane` checked lane prefixes without catalog membership, passing `"gpt-6.2-bogus"` (`final-gemini-2.txt` #4).
2. Replacement self-guard regex in `test_model_roles.py` hardcoded `opencode-go/` (`final-gemini-2.txt` #5).
3. Making `pick_model()` return `None` on off-lane defaults caused `plan()` to emit `--model None` (`final-gemini-3.txt` #1).
4. New `_accept_worker()` had a stale docstring and its lane note was overwritten by callers (`final-gemini-3.txt` #4).
5. New `_deepseek_ids()` catalog check failed silently when `dispatch.py` ran as a script (`final-gemini-5.txt` #1).
6. New `_DEFAULT_WORKER_VENDOR = "deepseek"` misclassified future non-DeepSeek workers, with a comment citing a nonexistent test (`final-gemini-5.txt` #3, #5); round 6 also flagged incomplete assertion coverage in new `test_every_early_stop_clears_the_model` and empty-string default handling in `pick_model()` (`final-gemini-6.txt` #1, #2).

## Why the count differs from 23

The 7 `final-gemini*.txt` files hold **32** numbered findings (`5 high, 15 medium, 12 low`), whereas `docs/requirements/model-role-assignment.md` (`Post-fix verification (2026-11-30)`) and receipt `1bdeced1...json` report **23 defects over five rounds** (with the receipt noting `"Round 8 (this report) found one missing assertion"`). Two factors separate these counts:

1. **Round window:** Seven `final-gemini*.txt` files exist (`7+5+5+5+6+3+1 = 32`). Rounds 2-6 (`final-gemini-2.txt` through `final-gemini-6.txt`) sum to 24 raw findings, and rounds 1-5 sum to 28, so the 5-round "23" cannot be matched to one contiguous 5-file slice from the transcripts alone.
2. **Surviving restatements:** Eight of the 32 entries restate all or part of an earlier finding that survived a partial fix:
   - `final-gemini-2.txt` #1 repeats the `decide_route`/`jev_route` half of `final-gemini.txt` #3.
   - `final-gemini-2.txt` #2 repeats the family-default and `pricing["family"]` halves of `final-gemini.txt` #4 and #6.
   - `final-gemini-3.txt` #2 restates `final-gemini-2.txt` #2 and #4 (`test_dispatch_plan.py` checks).
   - `final-gemini-3.txt` #5 repeats `final-gemini-2.txt` #5 verbatim (`opencode-go/` self-guard regex).
   - `final-gemini-4.txt` #2 repeats the unfixed `cost` silent-skip half of `final-gemini.txt` #4.
   - `final-gemini-5.txt` #2 repeats the unfixed `worker="none"` early-stop paths from `final-gemini-4.txt` #3.
   - `final-gemini-5.txt` #4 repeats `final-gemini.txt` #1 (missing R4 `scenarios`, open by design).
   - `final-gemini-7.txt` #1 repeats the unfixed `unsafe_noul` assertion gap from `final-gemini-6.txt` #1.

Removing those 8 restatements leaves **24** distinct numbered findings across the 7 files (**22** if also excluding the 2 non-code R4/R7 feature notes in `final-gemini.txt` #1 and #7). Because the receipt does not map "five rounds = 23" to named files, the best-supported deduplicated range across `final-gemini*.txt` is **22 to 24** (specifically **24** distinct findings). Separately, R10 in `docs/requirements/model-role-assignment.md` cites 12 defects across three rounds on an earlier change; no `.solocode/reviews/*.json` receipt records 12 findings (`38fa3165...json` records 9 across three audits, while `review-roles.txt` [3], `review-lanes-gemini.txt` [5], and `review-gemini-high.txt` [4] sum to 12 across different diffs).

The transcripts are local only; this file is the durable record.
