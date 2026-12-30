# Research: Integrate Elemental Decide Loop into Solo-Code Harness v4.6.0

- **Date:** 2026-12-30
- **Verdict:** adopt
- **Ask from:** Solo-Code Harness v4.6.0 integration plan

## Claim

Integrating the 3 decision skills (`design-principles`, `project-goals`, `empirical-research`) and `tools/decision_check.py` enforces structured tradeoff and goal checks (G2, G4). It preserves existing target repos (P3) and stays within `solocode.pyz` size and stdlib constraints (P2, G3).

## Principles check

- **P2 (Stdlib-Only):** `tools/decision_check.py` uses Python standard library only and passes `check_stdlib_only.py`.
- **P3 (Strict Boundary):** `PRINCIPLES.md`, `GOALS.md`, and `docs/research/*.md` remain project-owned and are excluded from `deploy.py`.
- **P4 (Single Generation Root):** The 3 skills are added under `.kilo/skill/` and mirrored via `generate_harness.py`.
- **P5 (Hard Checks):** `decision_check.py` enforces structure mechanically and is wired opt-in into `.github/scripts/checklist.py`.

## Goals check

- **G2 / Subsystem Decision Governance Loop:** Structural check pass rate under `--strict` mode; guardrail: 0 breaking deploys on repos without `PRINCIPLES.md`/`GOALS.md`.
- **G3:** `solocode.pyz` archive size stays <= 170 KB (ceiling 400 KB) with `decision-check` included.
- **G4:** `bench_skill_router.py` maintains >= 90% top-3 recall, 0 negative false positives, and <= 300 hint tokens.

## Cheapest falsifying check

1. Run `python -m pytest tools/test_decision_check.py -q` and `python tools/check_stdlib_only.py`.
2. Run `python tools/generate_harness.py` and `python tools/bench_skill_router.py` after updating `research` and `spike` descriptions.
3. Run `python tools/build_pyz.py --check` to verify `solocode.pyz` size and subcommand entrypoint.

## Evidence

- `tools/test_decision_check.py`: 19/19 tests passed (including `checklist.py` opt-in & `.pyz` fallback).
- `tools/test_skill_router.py`: 16/16 tests passed (35/35 combined in 0.49s). `check_stdlib_only.py` passed with 0 errors.
- `generate_harness.py`: synced 57 skills across `.kilo/skill-index.json`, `.agents/skills`, and `.gemini/`.
- `bench_skill_router.py`: 10/10 top-1 (1.000), 18/18 top-3 recall (1.000), 0/7 negative false positives, p95 latency 1.931 ms, max hint tokens 136.1.
- `build_pyz.py --check`: `solocode.pyz` built at 158.03 KB (< 400 KB ceiling, <= 170 KB G3 target).
- `decision_check.py check . --strict`: OK (7 principles, 6 goals, 1 research note).
- `checklist.py . --full`: 15/15 checks PASSED in 101.39s.

## Verdict and next step

**Adopt.** All structural, routing, packaging, and full-checklist checks pass within guardrails.
