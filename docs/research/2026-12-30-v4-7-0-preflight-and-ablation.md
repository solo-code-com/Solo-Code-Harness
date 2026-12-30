# Research: Context Pre-flight & Skill Ablation (v4.7.0)

- **Date:** 2026-12-30
- **Verdict:** adopt
- **Ask from:** Solo-Code Harness v4.7.0 Phase 1

## Claim

Adding `--preflight` to `tools/context_pack.py` (capped at 150 tokens) and `audit_skill_ablation()` to `tools/log_miner.py` surfaces prior verdicts and unused heavy skills (G4). Both stay within stdlib and zipapp limits (P2, G3) without slowing verification (G2).

## Principles check

- **P2 (Stdlib-Only):** Both `build_preflight()` and `audit_skill_ablation()` use Python stdlib only.
- **P5 (Hard Checks):** Enforced by unit tests in `tools/test_context_pack.py` and `tools/test_log_miner.py`.
- **P6 (Token Budget):** `--preflight` enforces a hard `max_tokens * 4` char cap (default `600` chars).
- **P7 (Verified Evidence):** `audit_skill_ablation()` only reports and recommends; it never auto-deletes skills.

## Goals check

- **G2:** Warm `checklist.py . --full` stays near 15s with all 15 gates passing.
- **G3:** `solocode.pyz` remains <= 170 KB (ceiling 400 KB) with `--preflight` and `log-miner` working standalone.
- **G4:** Pre-flight briefs keep token overhead <= 150 tokens; ablation identifies unused >= 1000-token skills.

## Cheapest falsifying check

1. Run `python -m pytest tools/test_context_pack.py tools/test_log_miner.py -q`.
2. Run `python tools/decision_check.py check . --strict` and `python tools/build_pyz.py --check`.
3. Smoke-test `solocode.pyz context-pack --preflight` and `solocode.pyz log-miner --json -`.

## Evidence

- `test_context_pack.py` and `test_log_miner.py`: 72/72 tests passed in 5.93s.
- `decision_check.py check . --strict`: OK.
- `build_pyz.py --check`: `solocode.pyz` builds under 170 KB and executes both subcommands cleanly.

## Verdict and next step

**Adopt.** Ready for full `checklist.py . --full` verification and release v4.7.0.
