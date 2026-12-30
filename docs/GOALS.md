# Project Goals

How success is measured, overall and per subsystem. Every goal has a metric,
a baseline, a target, a guardrail, and a method.
Ordering = priority when goals conflict.

## Project goals

### G1 — Zero Escaped Security & Guard Bypasses

- **Metric:** Security mutation kill rate (%) and Python/Node guard parity mismatches (count)
- **Baseline:** 99.44% kill rate (179/180 killed, 0 survived) and 0/600 parity mismatches, measured 2026-12-25
- **Target:** >= 99.5% kill rate with 0 survived mutants and 0 parity mismatches by v4.6.0
- **Guardrail:** 0 benign command overblocks on the 600-payload corpus (false-positive rate = 0%)
- **Method:** `python tools/mutate_security.py` and `python tools/fuzz_guard_parity.py --strict`

### G2 — Fast Local Verification Loop

- **Metric:** Warm wall-clock duration of full master checklist (seconds)
- **Baseline:** 16.0s for `checklist.py . --full` and 4.59s for warm `coverage_gate.py`, measured 2026-12-25
- **Target:** <= 15.0s for `checklist.py . --full` (including `decision_check.py`) by v4.6.0
- **Guardrail:** Production-only test coverage must stay >= 95.0% with 0 unauthorized test skips (`check_skips.py` = 0)
- **Method:** `python .github/scripts/checklist.py . --full` and `python tools/coverage_gate.py`

### G3 — Lightweight Single-File Distribution

- **Metric:** Packaged `solocode.pyz` archive size (KB) and deploy latency (ms)
- **Baseline:** 204.55 KB archive size (with `decision-check`, `mailbox`, `evolve`, `ab-check`), measured 2026-12-30
- **Target:** <= 250 KB archive size and <= 20 ms deploy time by v5.1.1
- **Guardrail:** 0 third-party imports (`check_stdlib_only.py` = 0 errors), ceiling 400 KB, and 100% subcommand smoke tests pass without `PYTHONPATH`
- **Method:** `python tools/build_pyz.py --check` and `python tools/check_stdlib_only.py`

### G4 — Accurate Low-Overhead Skill Routing

- **Metric:** Skill router top-1/top-3 accuracy on `bench_skill_router.py` and task router accuracy on `run_routing_eval.py` (%)
- **Baseline:** 100.0% top-1 accuracy (10/10), 100.0% top-3 recall (18/18), 0/7 negative false positives, p95 latency 1.931 ms, max 136.1 hint tokens; task router 100.0% (26/26 matched on `rules:v3`), measured 2026-12-30
- **Target:** >= 90% top-3 recall and 0 confusion between `research` and `empirical-research` by v4.6.0
- **Guardrail:** Router hint output must stay <= 300 tokens (`HINT_TOKEN_LIMIT`) and skill routing latency must not regress > 10%
- **Method:** `python tools/run_routing_eval.py` and `python tools/bench_skill_router.py`

### G5 — Antigravity CLI & Desktop Parity With Zero Cross-Engine Regression

- **Metric:** Cross-engine parity checks, routing/behavioral eval pass rate, and guard/lock/recursion safety across OpenCode v2 and Antigravity CLI/Desktop (%)
- **Baseline:** 26/26 routing eval (`rules:v4`), 45/45 behavioral eval (`100.0%` safety), 0/600 guard parity mismatches, measured 2026-12-30
- **Target:** 100% parity pass across OpenCode v2 and Antigravity CLI/Desktop with 0 cross-engine regressions, 0 drift, and fail-closed dir-lock + recursion guard by v5.1.1
- **Guardrail:** Keep `model-roles.json` DeepSeek-only (`R2`), preserve `G1`–`G4` targets, and never break `--allow-tools`/`--auto-approve`/`--allow-control-paths` safety fences
- **Method:** `python tools/garden.py`, `python tools/decision_check.py check . --strict`, `python tools/fuzz_guard_parity.py --strict`, `python tools/antigravity_probe.py --json`, and `python .github/scripts/checklist.py . --full`

## Subsystem goals

### Decision Governance Loop (`tools/decision_check.py`) → serves G2

- **Metric:** Structural check pass rate across `docs/PRINCIPLES.md`, `docs/GOALS.md`, and `docs/research/*.md` (%)
- **Baseline:** 100% pass under `--strict` (7 principles, 6 goals, 1 research note; 19/19 unit tests), measured 2026-12-30
- **Target:** 100% pass under `--strict` mode with < 0.5s runtime overhead in `checklist.py` by v4.6.0
- **Guardrail:** Existing target repos without `PRINCIPLES.md`/`GOALS.md` must exit 0 (opt-in only, 0 breaking deploys)
- **Method:** `python tools/decision_check.py check . --strict`

### Harness Eval & Static Integrity (`.github/scripts/eval_harness.py`) → serves G1

- **Metric:** Harness self-eval pass count and security scan findings
- **Baseline:** 59/59 evals pass, 0 security findings, 0 Ruff errors, measured 2026-12-25
- **Target:** 100% evals pass (expanded to include elemental skills & decision checker) with 0 security findings by v4.6.0
- **Guardrail:** 0 new `# pragma: no cover` or `# noqa` suppressions without explicit justification
- **Method:** `python .github/scripts/eval_harness.py . --suite all` and `python .github/scripts/security_scan.py .`

## Met goals

- 2026-12-31 — G5 Antigravity CLI & Desktop Parity met: `checklist.py . --full` 15/15 PASSED, `solocode.pyz` 205.52 KB (`<= 250 KB`), `agy plugin validate .gemini/antigravity/plugin --strict --json` exit 0, `--sandbox --model gemini-helium-medium` smoke test exit 0 (`READY 0`), and 0 OpenCode/Kilo regressions.
- 2026-12-30 — G2 Fast Local Verification Loop met at `14.59s` warm `checklist.py . --full` (`<= 15.0s`, 15/15 PASSED) in v5.1.0.
- 2026-12-30 — Autonomous Closed Loop (`shared_state.py` fencing tokens, `mailbox.py`, `evolve_loop.py`) met at 15/15 `checklist.py . --full` and `175.09 KB` `solocode.pyz` (`<= 200 KB` G3) in v5.0.0.
- 2026-12-30 — Router v3 (`tools/router.py`) met at 100.0% (26/26 matched on `run_routing_eval.py --strict`, 0 safety regressions on `run_behavioral_eval.py --ablation --strict`) in v4.8.0.
- 2026-12-30 — Decision Governance Loop (`tools/decision_check.py`) met at 100% pass under `--strict` (`checklist.py . --full` 15/15 PASSED in 101.39s, `solocode.pyz` 158.03 KB) in v4.6.0.
- 2026-12-25 — Production-only coverage raised from 81.70% to 95.15% (overall 97.08%) with 21 dead symbols removed in v4.5.0.
- 2026-12-25 — Prompt/handoff compaction reduced `context_pack.py --compact` size by 86.3% and `EVIDENCE_BOUNDARY` by 45.4% in v4.5.0.
