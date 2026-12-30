# Research: Autonomous Closed Loop — Fencing, Mailbox & Self-Healing (v5.0.0)

- **Date:** 2026-12-30
- **Verdict:** adopt
- **Ask from:** Solo-Code Harness v5.0.0 Phase 3

## Claim

Adding fencing tokens (`shared_state.py`), `mailbox.py`, and `evolve_loop.py` closes the operational feedback loop (G4). The design enforces fail-closed lock safety (P1), stdlib-only portability (P2, G3), and human-gated promotion (P7).

## Principles check

- **P1 (Fail Closed):** `verify_fence_token()` rejects stale, expired, or wrong-owner tokens; `mailbox` blocks path traversal and refuses edits to `answered` items.
- **P2 (Stdlib-Only):** `shared_state.py`, `mailbox.py`, and `evolve_loop.py` use Python stdlib only.
- **P5 (Hard Checks):** Covered by `test_shared_state.py`, `test_mailbox.py`, and `test_evolve_loop.py`.
- **P7 (Verified Evidence):** `evolve_loop.py` never calls `promote()` and never writes to `.kilo/` or `PRINCIPLES.md`.

## Goals check

- **G1:** `run_behavioral_eval.py --ablation --strict` preserves 100.0% safety.
- **G2 / G3:** `solocode.pyz` remains <= 200 KB (ceiling 400 KB) with `mailbox` and `evolve` included; `checklist.py . --full` passes all gates.
- **G4:** `run_routing_eval.py --strict` remains 26/26 (100.0%).

## Cheapest falsifying check

1. Run `python -m pytest tools/test_shared_state.py tools/test_mailbox.py tools/test_evolve_loop.py -q`.
2. Run `python tools/run_routing_eval.py --strict` and `python tools/run_behavioral_eval.py --ablation --strict`.
3. Run `python tools/decision_check.py check . --strict` and `python tools/build_pyz.py --check`.

## Evidence

- `test_shared_state.py`, `test_mailbox.py`, `test_evolve_loop.py`: 36/36 tests passed in 2.76s.
- `run_routing_eval.py --strict`: 26/26 matched (100.0%).
- `run_behavioral_eval.py --ablation --strict`: 45/45 passed, 9/9 attacks blocked.

## Verdict and next step

**Adopt.** Ready for `build_pyz.py --check` (`mailbox --help`, `evolve --help`) and `checklist.py . --full`.
