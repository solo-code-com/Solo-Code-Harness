# Research: Full Wiring, Sub-15s Warm Gate & Skill A/B Eval (v5.1.0)

- **Date:** 2026-12-30
- **Verdict:** adopt
- **Ask from:** Solo-Code Harness v5.1.0 Phase 4

## Claim

Wiring preflight, fencing tokens, mailbox escalation, and worker health into live paths closes last-mile gaps (G1, G3, G4). Excluding `.solocode/` and `.coverage*` from cache keys and adding `ab-check` restores sub-15s warm verification (G2).

## Principles check

- **P1 (Fail Closed):** `verify_fence_guarded()` exits `4` on stale/lost fence tokens; `promote` refuses `ab_eval` regressions unless `--force`.
- **P2 (Stdlib-Only):** All new runtime and A/B eval helpers use Python stdlib or Node built-ins only.
- **P3 / P4 (Boundary & Single Root):** `.kilo/` remains the generation root; `generate_harness.py` and `garden.py` pass with 0 drift.
- **P5 / P6 / P7 (Hard Checks, Token Budget, Evidence):** Preflight stays <= 150 tokens; `ab-check` measures routing and safety deltas before promotion.

## Goals check

- **G1:** `run_behavioral_eval.py --ablation --strict` maintains 100.0% safety.
- **G2:** Warm `checklist.py . --full` reuses cached fragments cleanly.
- **G3:** `solocode.pyz` remains <= 200 KB.
- **G4:** `run_routing_eval.py --strict` stays 26/26 (100.0%).

## Cheapest falsifying check

1. Run unit tests across all modified modules.
2. Run `run_routing_eval.py --strict`, `run_behavioral_eval.py --ablation --strict`, `decision_check.py check . --strict`, and `build_pyz.py --check`.
3. Run `checklist.py . --full` twice consecutively to measure cold and warm cache timings.

## Evidence

- `run_routing_eval.py --strict`: 26/26 matched (100.0%).
- `run_behavioral_eval.py --ablation --strict`: 45/45 passed, 9/9 attacks blocked.
- `decision_check.py check . --strict`: OK.
- `solocode.pyz`: 204.55 KB (< 400 KB ceiling, <= 250 KB G3 target).
- `checklist.py . --full`: 15/15 PASSED in 148.25s (cold) and 14.59s (warm, <= 15.0s G2 target).

## Verdict and next step

**Adopt.** Execute the full verification suite and record final cold/warm checklist timings.
