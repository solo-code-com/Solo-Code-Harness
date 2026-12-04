# Memory Index

High-signal context for session start. History belongs in `decisions-archive.md`.

## Project
- Branches: `feature/[slug]` or `fix/[slug]`. `AGENTS.md` is the rulebook; `.harness.lock` defines boundaries.
- `.kilo/` is the source of truth; `.opencode/` and `.agents/skills` are generated, `.gemini/` parity-checked. No Claude Code, Codex or Copilot engine remains (removed 2026-11-24).

## Rules
- Read before editing; surgical changes; verify syntax and tests.
- User input is untrusted: parameterize SQL, keep secrets in env. Ask before destructive actions, dependency installs, CI edits or deletion.
- Executor mode is ON by default; run the security scan before committing.

## Stack
- Python 3.10+ stdlib for `tools/`; pytest and ruff are dev tools. Kilo hooks are Node 18+. Pre-commit pins ruff 0.9.1.
- `.solocode/shared-state.db` holds `active_locks` and `session_log` only; the four legacy memory tables are removed when an older file is opened. This file is the memory; git log is the task history.
- `tools/portfolio.py` is a derived index of the sibling projects in the folder above
  this checkout: `sync` mirrors the scanned roots into `.solocode/portfolio.db`, `status`
  compares each project lock fingerprint with this repo, `failures` and `usage` read the
  per-arm logs. Delete the database and `sync` rebuilds it.

## Verify
`security_scan.py .` - `checklist.py .` - `check_skips.py tools/` - `garden.py` - `pytest tools` - `prose_lint.py`

## Gotchas
- TOML bare keys must precede the first table header.
- Cap is 8,000 characters, measured in characters. Move pruned text to `decisions-archive.md` verbatim.
- Never run two pytest processes; `.pytest_temp` races on Windows.
- Windows console is cp1252: use `_make_streams_encoding_safe`; `python -c` in PowerShell crashes the same way.
- The Kilo arm needs `kilo_server_manager.py ensure`; otherwise exit 7.
- `agy --allow-tools` reports another writer's edits as its own; run it only when the tree is idle.
- A Windows junction is not a symlink: use `workspace_snapshot.is_reparse_point`, never walk one.
- argv caps a brief at 32767 characters; the wrappers stop at 30,000.
- A bloated `.solocode` slows the suite: 866s with 2.8 GB of restore snapshots and 300k files, 290s after `retention --apply` and `--purge`. Run retention before blaming the tests.
- Import tools as `tools.<name>`; a bare import elsewhere creates a second module object.
- `.harness.lock` must be STAGED with the code: pre-commit stashes unstaged changes, so an unstaged lock reverts to the old fingerprint and garden-drift fails. Order: `git add <code>`, `deploy.py --root-lock`, `git add .harness.lock`.
- Pinned ruff 0.9.1 rejects `isinstance(x, (int, float))` (UP038) even when the local ruff passes it: run `pre_commit run ruff --files ...` before committing.
- `Set-Content`/`Out-File -Encoding utf8` (PS 5.1) both write a BOM, and `git commit -F` puts it in the
  subject: write the text with Set-Content (it encodes non-ASCII correctly) then strip the BOM bytes with
  Python. Piping through a PowerShell stream mangles non-ASCII first; do not use stdin.

## Decisions
- **Gemini lane restored with full write (2026-12-04):** `tools/antigravity_delegate.py` is back, read-only by default (`--allow-tools`) and writing with `--auto-approve --allow-dir`. Chosen because the paid Antigravity subscription's quota follows the account, so a run costs nothing against a token-billed API key. `--allow-control-paths` is refused together with `--auto-approve`: a writing run must not switch off the control-path gate. A brief for this lane is NOT read-only unless it says so; read the operator's decision, not the previous brief.
- **pytest warning filters (2026-12-04):** `filterwarnings = ["error::DeprecationWarning", "error::FutureWarning"]` and `tmp_path_retention_policy = "failed"` are on. Measured first: 2760 passed under both. ResourceWarnings stay excluded; 52 of 84 test files spawn subprocesses, so that noise is environmental.
- **pytest-xdist rejected (2026-12-04):** `-n auto` measured 400 s -> 103 s, but fails 2-3 tests under the full suite plus coverage (`test_hook_runner.py::test_the_runner_starts_when_python_runs_it_as_a_script`, two `test_opencode_delegate.py` fallback tests, `test_deploy.py::test_root_lock_is_reproducible_from_the_generator`). Each passes alone, so the fault is parallel-plus-coverage. Kept out of `addopts` and out of `coverage_gate.py`'s own argv; the package stays installed, unused.
- **Admission leases (2026-12-04):** writes are limited per quota lane (`freemodel`, `opencode`, ...) by `shared_state.admission_leases`. Counting `session_log` rows first failed: those rows appear when a run finishes, so a burst of starts all counted zero. A lease is taken in one `BEGIN IMMEDIATE` transaction and reclaimed when its PID is dead or its TTL expires. `free-claude` and `free-chatgpt` share the `freemodel` lane; they share one quota.
- 2026-12-03: The Antigravity CLI lane is retired and this repo declares `.harness-tier = public`.
  `tools/antigravity_delegate.py`, `antigravity_probe.py` and their tests are deleted; dispatch,
  router, gui_server and the orchestrator docs route through OpenCode instead, and the survey
  benchmark's four labels were retargeted so accuracy stayed 76.9 %. FreeModel stays an arm
  (BANNED_HOSTS empty, the 2026-11-27 directive), but `free_delegate.tier_guard` now refuses a
  `client` project unless `--allow-client-data` is passed. That guard refused THIS repo, so the
  marker was added: measured, it is not in `deploy.ROOT_FILES` and not in `.harness.lock`, so
  deploy never ships it, and the guard test was rewritten to assert "never deployed" instead of
  "never present". Independent review is a manual `review_pack.py --single-shot` round, sealed
  with `review_receipt.py record`.
- 2026-12-01: The manifest lists only what the generator owns, so a repair names an unknown file and never
  records it, and exits 1 when it could not restore something -- writing `collect()` after a run adopts the
  damage the tool exists to find.
- 2026-11-28: Claude and ChatGPT are first-class arms through `tools/free_delegate.py`.
  Measured: Claude Code resolves paths from the git root and ignores cwd, so the fence is
  stated repo-relative in the brief; `codex exec` has no `-a` (approval is `approval_policy`);
  both CLIs must bypass the Windows `.cmd` shim or a multi-line brief truncates (exit 127).
  The wrapper snapshots ROOT, exits 4 out of fence, fails closed without a snapshot, and
  strips the zero-width watermark. `dispatch.py` emits `--enforce-scope` only below the repo
  root. Claude obeys the brief's fence, ChatGPT does not: enforce for ChatGPT writes.
- 2026-11-28: FreeModel arm uses SQLite. `free_delegate` takes the shared-state
  directory lock for a writing run (per-run session token, exit 5 when held) and logs
  run_id/elapsed_s to `free_arm/runs.jsonl`; `portfolio.py` indexes that shared log once,
  the arm coming from the entry (an unlabelled entry is skipped). A missing lock module
  allows the run; a module that raises denies it - fail-open only for "no service".
- **OpenCode handoff injection (2026-12-05):** the OpenCode plugin now injects the same `<handoff>` block Kilo injects at session start, read in-process from `.solocode/context-checkpoint.json` through `handoff-reader.js`. Option A: once per session, keyed by `event.sessionID` on the `context` hook, never per model call, and only when `event.agent` is `solocode-orchestrator`, so a subagent or a delegated worker does not inherit the operator's handoff. `compactionPlan` is reused unchanged, so staleness is one rule in both engines: a pack whose `sha` is not HEAD injects nothing. The full `MEMORY.md` is never injected; the pack carries at most a few decisions.
