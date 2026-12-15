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
- **A test must not snapshot the checkout (2026-12-07):** `tools/opencode_delegate.py` captures the `--directory` tree before a run that can write, and that flag defaults to the cwd. Eleven tests in `tools/test_opencode_delegate.py` called `main()` without it, so a single `pytest tools/` run copied this repository ten times and left 108.5 MB in `.solocode/restore`. An autouse fixture in `tools/conftest.py` now patches `capture` on both module objects, `tools.restore` and the bare `restore`. A capture aimed at the checkout returns a stand-in, while a capture aimed at a test's own tree still runs for real.

- **v4.4.0 orchestrator hardening (2026-12-10):** four merged PRs. #6 (PR #5): `tools/config/runtime-gate.json` defaults to `per-invariant` (advisory = global force-off, blocking = global force-on, legacy `enforce` means blocking; a missing/invalid config resolves to per-invariant with a warning, never silently advisory); `contracts/invariants.json` schema 2 marks `tier-gate-fail-closed`, `tier-gate-tier-set` and `control-paths-fence` as `blocking`. #5a (PR #6): `circuit_breaker` is wired in-process into the delegate loop, exits 4 (blocked, not 5 indeterminate), uses a stable `task_key` = sha256 over the normalised brief and `os.path.normcase(os.path.realpath(directory))`, never counts infra/provider failures, and resets only after the scope audit passes. #1 (PR #7): `session_control.run_with_tree_kill` kills the whole tree on timeout (Windows Job Object `KILL_ON_JOB_CLOSE` reusing `win_sandbox` read-only; raises `TimeoutExpired`), used by the Kilo cascade, `model_api.run_command` and `gui_server`. #3-parity (PR #8): Kilo's post-run scope audit now snapshots the worktree root instead of `ROOT`, because `.solocode` is snapshot-ignored.

- **Security rules match identifiers, not substrings (2026-12-14):** `code.eval` and `code.exec` carry a `(?<![A-Za-z0-9_])` lookbehind, so `run_eval(` and `foo_exec(` no longer fire; `.eval(` still does, because `window.eval(` is the real JS vector (6959f2a).

- **Global coverage floor and split delegate tests (2026-12-15):** `tools/coverage_gate.py` reads coverage.json's `totals` block into `LAST_TOTAL_COVERAGE`. `_full_ratchet` fails when `min_total.<platform>` is above it. A monkeypatched `run_coverage` that measured no total prints a SKIP note instead of passing silently. `run_coverage` still returns a plain dict. Floors: win32 89.0 (measured 89.77%), linux 87.0 (measured 87.80%). `tools/test_opencode_delegate.py` was split into core, `_wsl` and `_cascade` modules plus `test_opencode_delegate_testkit.py`. The kit's `test_` prefix is what lets `check_stdlib_only.py` allow `pytest`. Each test module must import the three autouse fixtures by name because pytest only auto-applies fixtures in its own namespace.

- **Gemini answer-secret gate and exit codes (2026-12-15):** `tools/antigravity_delegate.py` scans a worker answer against `guard_rules.SECRET_PATTERNS`. It runs per line plus one whole-text pass with sentinel line 0, which catches values wrapped across lines. Findings name the rule and line, never the matched text. It warns on stderr by default with exit code unchanged. `--fail-on-answer-secrets` withholds the answer and exits 9, checked after every other gate. Exit code 5 belongs to `denied_actions`. Fixtures in `tools/test_antigravity_delegate.py` are built by concatenation because that file is not exempt from `security_scan.py`.
