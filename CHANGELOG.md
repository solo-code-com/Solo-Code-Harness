# Changelog

Release notes for Solo-Code Harness. The heading version matches the git tag and
the `[harness] version` recorded in `.harness.lock`. Entries start at v4.4.0.

## [v5.1.1] - 2026-12-30

### Fixed
- **Unified `solocode.pyz` discovery (`.github/scripts/checklist.py`, `.opencode/plugins/harness/index.js`)**: Check `tools/solocode.pyz` before `.solocode/dist/solocode.pyz` so zipapp-deployed targets resolve cleanly.
- **Idempotent deploy & zipapp manifest (`tools/deploy.py`)**: Skip overwriting byte-identical files in `copy_file()` / `copy_tree()` to preserve target `mtime` and test caches. Auto-rebuild stale prebuilt `.solocode/dist/solocode.pyz` during `deploy_zipapp()`, and emit standard `[harness]` / `[shared_files]` sections in zipapp `.harness.lock`.
- **Upgrade manifest & cleanup (`tools/deploy.py`)**: Added `tools/decision_check.py` to `GOVERNANCE_PROFILE_FILES`, retired `.copilot` in `RETIRED_ARTIFACTS`, and logged `Upgrade: <old> -> <new>` plus `decision_check.py init .` hint for new targets.

## [v5.1.0] - 2026-12-30

### Added
- **Last-mile runtime wiring (`tools/_delegate_core.py`, `tools/free_delegate.py`, `tools/circuit_breaker.py`, `tools/dispatch.py`)**: Added `inject_preflight_brief()` (called by `opencode_delegate.py`, `kilo_cli_delegate.py`, `antigravity_delegate.py` when targets are given), `acquire_fenced_lock_guarded()` / `verify_fence_guarded()` in `free_delegate.py`, `circuit_breaker.py` → `mailbox.py` escalation on trip (deduped by `task_key`), and worker-health demotion in `dispatch.plan()`.
- **OpenCode v2 & Kilo session hooks parity (`.opencode/plugins/harness/index.js`, `.kilo/hooks/session/session-start.js`, `session-end.js`)**: Injected pending `<mailbox>` counts and dirty-tree `<preflight-brief>` once per orchestrator session; surfaced pending mailbox in `session-start.js` and `evolve_loop.py --dry-run` hints in `session-end.js`.
- **Skill A/B Eval (`tools/skill_proposal.py`)**: Added offline sandbox `ab-check <slug>` measuring `routing_delta`, `safety_delta`, and `token_delta`, and gated `promote` against regressions (unless `--force`).

### Fixed
- **Warm test cache (`tools/test_cache.py`)**: Excluded `.solocode/` and `.coverage*` runtime artifacts from the repo-tree cache key so warm `checklist.py . --full` reuses cached test fragments without false-green risk.

## [v5.0.0] - 2026-12-30

### Added
- **Monotonic Fencing Tokens (`tools/shared_state.py`, `tools/shared_state_schema.sql`)**: Added `fence_sequence` table and `active_locks.fence_token` column (with automatic `ALTER TABLE` migration for legacy DBs), plus `acquire_fenced_lock()`, `verify_fence_token()`, and `get_fence_token()` (fail-closed per `P1`).
- **Needs-Input Mailbox (`tools/mailbox.py`, `tools/test_mailbox.py`)**: Added local-only `.solocode/mailbox/` queue (`post`, `list`, `answer`, `dismiss`, `summary`) with path-traversal protection and immutable `answered` records.
- **Self-Healing Loop (`tools/evolve_loop.py`, `tools/test_evolve_loop.py`)**: Added `scan_recurring_failures()` and `draft_proposals()` to draft quarantined skill proposals via `skill_proposal.propose()` and escalate severe failures to `mailbox` without ever calling `promote()` or modifying `.kilo/` (`P7`).
- **Zipapp CLI integration (`tools/__main__.py`, `tools/build_pyz.py`)**: Exposed `solocode.pyz mailbox` and `solocode.pyz evolve` subcommands.

## [v4.8.0] - 2026-12-30

### Added
- **Adaptive Hybrid Router (`tools/router.py` `RULES_VERSION = "v3"`)**: Added read-only `worker_health(root, min_runs=3)` and `route(..., adaptive=True, root=...)` / `--adaptive` CLI flag. Automatically shifts unhealthy workers (`error_rate >= 0.5` or tripped circuit breaker) to same-vendor fallbacks (`cli:opencode` → `cli:kilo`) with `harness_profile="strict"`, while never relaxing `destructive`, `question`, or `review`.

### Changed
- **Router v3 classification accuracy (`tools/router.py`)**: Expanded `question` triggers (`what does`/`what do`), distinguished informational/negated danger questions from imperative destructive commands, and prioritized sequential complex actions after explanation preambles (`20/26` → `26/26` = `100.0%` on `run_routing_eval.py --strict`).
- **Pre-flight polish (`tools/context_pack.py`)**: Switched pre-flight truncation to word-boundary `_truncate()`, removed duplicate `G<n>` ID prefixes, and filtered recovery command hints out of `TASK_FAILURE_REPORT.md` matches.

## [v4.7.0] - 2026-12-30

### Added
- **Context Pre-flight (`tools/context_pack.py --preflight`)**: Added read-only `build_preflight()` and `render_preflight()` cross-referencing reject/adapt research notes, top matching `P<n>`/`G<n>` rules, and recent failure signatures under a strict `--max-tokens` cap (default `150` tokens / `600` chars). Works directly via `solocode.pyz context-pack --preflight`.
- **Skill Ablation Report (`tools/log_miner.py`)**: Added read-only `audit_skill_ablation()` measuring installed skill token footprints vs. telemetry usage (`active`, `unused`, `heavy_unused >= 1000 est_tokens`), surfaced in `mine()`, `format_markdown()` (`## Skill Ablation`), and `"skill-ablation"` recommendations without auto-deleting skills (`P7`).

## [v4.6.0] - 2026-12-30

### Added
- **Elemental Decide Loop skills (`.kilo/skill/{design-principles,project-goals,empirical-research}/`)**: Added 3 decision-governance skills (54 → 57 skills) with templates, synced across `.kilo/skill-index.json`, `.agents/skills/`, `.opencode/`, and `.gemini/`.
- **Stdlib-only decision checker (`tools/decision_check.py`, `tools/test_decision_check.py`)**: Enforces `PRINCIPLES.md`, `GOALS.md`, and `docs/research/*.md` structure (`init`, `check`, `research new`, `audit`), verified with 19/19 unit tests.
- **Zipapp CLI & opt-in checklist gate (`tools/__main__.py`, `tools/build_pyz.py`, `.github/scripts/checklist.py`)**: Exposed `solocode.pyz decision-check` (`158.03 KB`) and added an opt-in `Decision Check` gate in `checklist.py` with `.solocode/dist/solocode.pyz` and in-process `tools.decision_check.main` fallbacks.
- **Dogfood decision docs (`docs/PRINCIPLES.md`, `docs/GOALS.md`, `docs/research/2026-12-30-elemental-decide-loop-integration.md`)**: Recorded `P1`–`P7`, `G1`–`G4` + subsystem goals, and the v4.6.0 integration verdict (`adopt`), passing `decision_check.py check . --strict`.

### Changed
- **Skill routing disambiguation (`.kilo/skill/research/SKILL.md`, `.kilo/skill/spike/SKILL.md`, `.kilo/command/decide.md`, `tools/test_skill_router.py`)**: Narrowed `research` and `spike` descriptions to prevent BM25 overlap with `empirical-research`, added `P<n>`/`G<n>` citation instructions to `/decide`, and added 4 router unit tests.

## [v4.5.1] - 2026-12-25

### Fixed
- **Zipapp config & runtime paths (`tools/router.py`, `tools/meter.py`, `tools/log_miner.py`)**: Load `model-roles.json` and `model-pricing.json` from inside `solocode.pyz` when the target project lacks `tools/config/`, including `log_miner.mine()`. Write `route-decisions.jsonl` under `Path.cwd()/.solocode/` when running from a `.pyz`.
- **Fail-closed guard stdin (`tools/guard_hook.py`, `.kilo/hooks/pre-tool-use/gate-guard.js`)**: Deny with exit code `2` on malformed JSON or payloads exceeding `1 MiB` while keeping empty/whitespace stdin allowed (`0`).
- **Shell matcher parity (`.kilo/hooks/hooks.json`)**: Expanded `pre:gate-guard` and `pre:hookify-bash` matchers to cover all shell tools in `gate-guard.js` (`Bash|bash|run_command|execute|runCommand|terminal|execute_command|shell|RunCommand`).
- **Test cache false-green hardening (`tools/affected_tests.py`, `tools/test_cache.py`, `tools/coverage_gate.py`, `tools/workspace_snapshot.py`, `tools/restore.py`)**: Track static literal `import_module`/`load_sibling`/`_load_sibling` edges, route dynamic-import tests to `repo_tree_key`, remove global `repo_tree_key` memoization, and upgrade stat cache keys to `(mtime_ns, ctime_ns, size, ino, sha256)`.

## [v4.5.0] - 2026-12-25

### Added
- **Content-addressed test & coverage cache (`tools/test_cache.py`)**: Caches per-file test results and `zlib`-compressed coverage fragments under `.solocode/test-cache/` keyed by transitive AST imports, global inputs, and repo-tree fingerprint. Automatically disabled in CI (`--no-cache` available locally). Reduces warm `coverage_gate.py` runs to **4.59s** (`103/103` reused, `0.00pp` delta) and `checklist.py . --full` to **16s**.
- **AST dead-code auditor (`tools/dead_code_audit.py`)**: Scans `tools/` and `.github/scripts/` for unreferenced module-level symbols while preserving CLI entry points.
- **Security AST mutation engine (`tools/mutate_security.py`)**: Runs isolated 2-stage fast-fail mutation testing across 6 operators (`cmp_flip`, `bool_flip`, `const_flip`, `deny_neuter`, `boundary_nudge`, `guard_branch_drop`) on the 6 core security modules — verified at **99.44% kill rate** (`179/180` killed, `0` survived, `100%` detected).
- **Differential shell obfuscation fuzzer (`tools/fuzz_guard_parity.py`)**: Deterministic 600-payload corpus testing Python (`guard_hook.py`) vs. Node (`gate-guard.js`) parity across obfuscated destructive commands, benign code/search commands, and synthetic secrets (`--strict` mode: `0` mismatch, `0` bypass, `0` overblock).
- **Usage log miner (`tools/log_miner.py`)**: Offline analyzer for `.solocode/*-usage.jsonl`, `route-decisions.jsonl`, and `failure_ledger` reporting latency, token/cache hit ratios, cost estimates, top error signatures, and static context bloat.
- **Single-file zipapp distribution (`tools/build_pyz.py`, `tools/__main__.py`, `deploy.py --profile zipapp`)**: Packages 34 core modules, configs, and gate scripts into a standalone **148.94 KB** `.solocode/dist/solocode.pyz` (`13/13` subcommands verified without `PYTHONPATH`). Deploys a single executable into target projects in **11 ms** (`0.33s` including build).

### Changed
- **Guard hardening & Python/Node parity**: Added base64 payload decoding (including unpadded inputs) to `.kilo/hooks/pre-tool-use/gate-guard.js` (resolving 37 parity mismatches) and blocked 63 obfuscated destructive bypasses (fork bombs, shell variable indirection, `eval`, brace expansion, multiline commands) across both Python and Node with `0` benign overblocks.
- **Prompt & handoff compaction**: Trimmed `EVIDENCE_BOUNDARY` (**-45.4%**) and `STRICT_GUARDRAIL` (**-47.6%**) in `tools/_delegate_core.py` while keeping all safety rules intact; added `compact=True` / `--compact` to `tools/context_pack.py` (**-86.3%** handoff size, default output unchanged).
- **Production coverage & dead-code cleanup**: Removed 21 dead symbols (312 LOC) across 11 modules and raised production-only coverage from **81.70% → 95.15%** (overall **97.08%**, `0` new `# pragma: no cover`). Added `Production-only coverage` reporting to `tools/coverage_gate.py`.
- **Zip-safe config loading**: Added `read_package_config()` in `tools/_common.py` supporting both filesystem and `.pyz` archive execution.

### Fixed
- **Test isolation under `xdist`**: Isolated `COVERAGE_FILE` in `tools/conftest.py` and `tools/coverage_gate.py`, and moved `test_deploy.py::test_upgrade_note` in-process so parallel runs never rewrite `.kilo/mirror-manifest.json` on the repository root.
- **Stale cache fragment safety**: Added `filter_stale_fragments()` in `tools/test_cache.py` to discard mismatched line entries safely when source line counts change.

## v4.4.0 (2026-12-10)

Orchestrator hardening. The runtime gate enforces per invariant instead of
globally, the circuit breaker is wired into the delegate loop, a timed run kills
its whole process tree, and the Kilo lane's post-run scope audit measures the
worktree it wrote.

### Added

- **Per-invariant runtime enforcement** (PR #5). `tools/config/runtime-gate.json`
  defaults to `per-invariant`: a `blocking` invariant fails the gate and an
  `advisory` one only reports. `advisory` and `blocking` also work as global
  overrides, and the legacy `enforce` value still means `blocking`. A missing or
  invalid config resolves to `per-invariant` with a warning on stderr, so it can
  never fall back to advisory in silence. `contracts/invariants.json` moves to
  schema 2 and marks `tier-gate-fail-closed`, `tier-gate-tier-set` and
  `control-paths-fence` as `blocking`.
- **Circuit breaker in the delegate loop** (PR #6). A task that keeps failing the
  same way now stops the model chain and skips the Kilo cascade with exit code 4
  (blocked, distinct from 5 for an indeterminate governance result). The breaker
  keys on a stable `task_key`, a sha256 over the normalised brief plus
  `os.path.normcase(os.path.realpath(directory))`, so a retry after an
  infrastructure hiccup never counts as a task failure. It resets only after the
  post-run scope audit passes.
- **`session_control.run_with_tree_kill`** (PR #7). A run that exceeds its timeout
  now kills its whole process tree and raises `subprocess.TimeoutExpired` instead
  of leaving grandchildren behind. On Windows it uses a Job Object with
  `KILL_ON_JOB_CLOSE`, reusing the read-only helpers in `tools/win_sandbox.py`.
  The Kilo cascade, `model_api.run_command` and `gui_server` all call it.

### Fixed

- **Kilo's post-run scope audit measures the worktree it wrote** (PR #8). Both
  snapshots were taken at the repository root, and a worktree lives under the
  `.solocode` worktrees directory, which `workspace_snapshot` ignores, so a
  `--worktree` run's changes were invisible to the report. `_report_scope` now
  takes `snapshot_root` (default: the repository root, resolved at call time) and
  `main` passes the worktree root when one was created. Tests also pin the
  OpenCode to Kilo cascade to reuse the outer worktree and never create a nested
  one.

### Notes

- Requires Python 3.10 or newer; runtime and tooling stay stdlib-only.
- Deferred by decision for a later release: fencing tokens, a numbered decision
  ledger, and a needs-input mailbox.
