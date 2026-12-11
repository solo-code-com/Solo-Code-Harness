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
- **Runtime contracts adopted (2026-12-09):** runtime verification moves behaviour from prose into `contracts/feature-map.json` (module -> probes) and `contracts/invariants.json` (named invariants -> probe). `contracts/` is a CONTROL_PATH so a worker cannot edit its own tests. Probe reports key on the git index tree SHA (`git write-tree`), which stays stable in CI, while receipts keep their change-set `tree_hash` and gain that same index tree in schema 3. Receipts stay schema-2-valid and write schema 3 only when a feature map exists; the runtime gate starts advisory.
- **A test that only counts cannot go red (2026-12-07):** `tools/test_integration.py` is both a script and a pytest module. Its `check()` only incremented PASS/FAIL and the sole reader of FAIL was `main()`, so under pytest a `.vscode/mcp.json` without `servers`, or a shared-state DB failing `integrity_check`, passed. `check()` now raises `AssertionError` at the failing label and `main()` runs each group in its own `try/except` so the summary line and exit code survive (032c7fa). An AST scan of all 2277 test functions found 7 without an assert or `pytest.raises`; 5 of those still fail by raising, which is enough.

- **A test must not snapshot the checkout (2026-12-07):** `tools/opencode_delegate.py` captures the `--directory` tree before a run that can write, and that flag defaults to the cwd. Eleven tests in `tools/test_opencode_delegate.py` called `main()` without it, so a single `pytest tools/` run copied this repository ten times and left 108.5 MB in `.solocode/restore`. An autouse fixture in `tools/conftest.py` now patches `capture` on both module objects, `tools.restore` and the bare `restore`. A capture aimed at the checkout returns a stand-in, while a capture aimed at a test's own tree still runs for real.

- **Phase close (2026-12-07):** the build phase ends at `81d6ebd`. Three 2026-12-05 decisions moved to `decisions-archive.md` to get under the memory cap, which frees about 1.9 KB for the next phase. Four items stay deferred by decision: splitting the 2545-line `test_opencode_delegate.py`, driving the lint budget from 22 to zero, a global coverage floor, and a Gemini hook layer. `AGENTS.md` sits at 27.9 KB of a 32,768-byte cap, so it is left alone.

- **v4.4.0 orchestrator hardening (2026-12-10):** four merged PRs. #6 (PR #5): `tools/config/runtime-gate.json` defaults to `per-invariant` (advisory = global force-off, blocking = global force-on, legacy `enforce` means blocking; a missing/invalid config resolves to per-invariant with a warning, never silently advisory); `contracts/invariants.json` schema 2 marks `tier-gate-fail-closed`, `tier-gate-tier-set` and `control-paths-fence` as `blocking`. #5a (PR #6): `circuit_breaker` is wired in-process into the delegate loop, exits 4 (blocked, not 5 indeterminate), uses a stable `task_key` = sha256 over the normalised brief and `os.path.normcase(os.path.realpath(directory))`, never counts infra/provider failures, and resets only after the scope audit passes. #1 (PR #7): `session_control.run_with_tree_kill` kills the whole tree on timeout (Windows Job Object `KILL_ON_JOB_CLOSE` reusing `win_sandbox` read-only; raises `TimeoutExpired`), used by the Kilo cascade, `model_api.run_command` and `gui_server`. #3-parity (PR #8): Kilo's post-run scope audit now snapshots the worktree root instead of `ROOT`, because `.solocode` is snapshot-ignored.

- **FreeHand-inspired upgrades (2026-12-11):** `tools/compaction.py` owns `strip_control_sequences`/`spill_output` (three wrappers keep `SPILL_CHARS`/`PREVIEW_CHARS`/`REPORT_DIR`, delegating preview), with `tail_chars=500` not 1000 since three tests assert output <3000 chars. `tools/meter.py` sets `total_tokens=input+output+reasoning+cached` (ignoring provider totals) and `cache_hit_pct` over `input+cached` (not `input`). Totals for kilo 100879 (633+92+442+99712, cache included) vs antigravity 336867 (300744+36123, 2272307 cache reads excluded) conflicted. Dividing by `input` alone gave 795.3% and 12126%. In `tools/router.py`, `_VENDOR_PREFIX` stays unchanged and `_FAMILY_PREFIX` is separate (`_worker_lane_mismatch` reads `_VENDOR_PREFIX`, so `"deepseek-"` flips `("cli:opencode","deepseek-flash")` True->False); `_family_for` strips `model.rsplit("/", 1)[-1]` so `openrouter/claude-sonnet-5-5` resolves and unknowns fail safe to strict. Commits landed meter, compaction, gui, router (77317b8, 69020aa, 6be3344, bd558c2). CI 48812218014 passed 10 jobs, Python 3.10-3.13 Win/Ubuntu. Each commit regenerated `.harness.lock`, as it only declares indexed files (meter first). Pre-commit `garden-drift` checks staged trees, so last-only failed first three. Gotcha: pre-commit pins ruff v0.9.1 vs local 0.15.15 so local `ruff format` rewrites mid-commit; run `python -m pre_commit run ruff-format --files <paths>` before staging.
