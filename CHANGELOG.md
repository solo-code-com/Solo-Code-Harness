# Changelog

Release notes for Solo-Code Harness. The heading version matches the git tag and
the `[harness] version` recorded in `.harness.lock`. Entries start at v4.4.0.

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
