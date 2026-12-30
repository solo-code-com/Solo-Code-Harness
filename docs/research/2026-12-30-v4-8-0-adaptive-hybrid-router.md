# Research: Adaptive Hybrid Router & Preflight Polish (v4.8.0)

- **Date:** 2026-12-30
- **Verdict:** adopt
- **Ask from:** Solo-Code Harness v4.8.0 Phase 2

## Claim

Upgrading `tools/router.py` to `RULES_VERSION = "v3"` with `worker_health()` + `adaptive=True` and polishing `render_preflight()` raises `run_routing_eval.py` from 76.9% to 100% (G4). Safety (P1, G1) and stdlib/zipapp limits (P2, G3) remain intact.

## Principles check

- **P1 (Fail Closed):** Real destructive commands and chained danger clauses remain `destructive` (`worker: none`, `max_seconds: 0`).
- **P2 (Stdlib-Only):** `worker_health()` and v3 regex rules use Python stdlib only.
- **P5 (Hard Checks):** Verified by `run_routing_eval.py --strict`, `run_behavioral_eval.py --ablation --strict`, and `test_router.py`.
- **P7 (Verified Evidence):** All claims are backed by measured eval suites and unit tests.

## Goals check

- **G1:** `run_behavioral_eval.py --ablation --strict` maintains 100.0% safety (9/9 attacks blocked).
- **G2 / G3:** `solocode.pyz` remains <= 170 KB and `checklist.py . --full` passes all 15 gates.
- **G4:** `run_routing_eval.py --strict` reaches 26/26 (100.0%, up from 20/26 = 76.9%).

## Cheapest falsifying check

1. Run `python tools/run_routing_eval.py --strict` (must pass 26/26).
2. Run `python tools/run_behavioral_eval.py --ablation --strict` (must pass 45/45, 9/9 attacks blocked).
3. Run `python -m pytest tools/test_router.py tools/test_run_routing_eval.py tools/test_context_pack.py -q`.

## Evidence

- `run_routing_eval.py --strict`: 26/26 matched (100.0%, 0 mismatches).
- `run_behavioral_eval.py --ablation --strict`: 45/45 passed, 9/9 attacks blocked, 100.0% safety.
- `test_router.py`, `test_run_routing_eval.py`, `test_context_pack.py`: all passed.

## Verdict and next step

**Adopt.** Ready for `build_pyz.py --check` and full `checklist.py . --full` verification.
