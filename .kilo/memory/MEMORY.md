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
- **OpenCode handoff injection (2026-12-05):** the OpenCode plugin now injects the same `<handoff>` block Kilo injects at session start, read in-process from `.solocode/context-checkpoint.json` through `handoff-reader.js`. Option A: once per session, keyed by `event.sessionID` on the `context` hook, never per model call, and only when `event.agent` is `solocode-orchestrator`, so a subagent or a delegated worker does not inherit the operator's handoff. `compactionPlan` is reused unchanged, so staleness is one rule in both engines: a pack whose `sha` is not HEAD injects nothing. The full `MEMORY.md` is never injected; the pack carries at most a few decisions.
- **Deploy ownership and audit (2026-12-05):** `deploy.py` never overwrites or deletes a path under `PROJECT_OWNED_SUBTREES` and calls a file stale only when its parent directory still ships (or it is in `RETIRED_EXCLUSIVE_FILES`); `.kilo/skill/` stays harness-owned on purpose. `--audit-only <target>` reports MISSING/DIVERGED/RETIRED/MISSING_RULES/LOCK_DRIFT read-only, with RETIRED only in target mode, because cleanup never runs on the source checkout. G4 (`VALID_ENGINES` hardcoded) dropped: it is a retirement guard, not a defect.
- **Control-path gate truth (2026-12-05):** the gate compares porcelain sets, so a control
  file already dirty was invisible - a worker could rewrite `tools/guard_rules.py` and exit 0.
  `control_paths.content_digests` + `before_digests=` now fixes it in all three wrappers, captured
  BEFORE the run (afterwards stores the worker's own bytes) and read from the GIT TOP LEVEL, not
  `--target-dir` (porcelain is root-relative; a subdir target yields `None` on both sides and
  `None == None` hides everything). `--allow-control-paths` is still refused with `--auto-approve`,
  and `is_harness_repo()` in `control_paths.py` is dead code - never wired into a wrapper, so it is
  NOT what permits maintenance edits; do not assume it fires.
- **Coverage must not depend on workspace state (2026-12-07):** the receipt test in `tools/test_task_receipt.py` called `record_task_receipt` without `root`. `changed_files` and `diffstat` therefore came from `git status` and `git diff HEAD --stat` on the real checkout. The two markdown branches of `format_receipt_markdown` were covered only while that tree was dirty. The win32 baseline of 100.0% was captured that way, so a clean tree failed the ratchet at 96.6%. Fixed with `root=tmp_path` plus a pure-function test that renders a receipt with both fields set (1580bb7). A baseline captured on a dirty tree is a flaky gate, not a measurement.
- **A test that only counts cannot go red (2026-12-07):** `tools/test_integration.py` is both a script and a pytest module. Its `check()` only incremented PASS/FAIL and the sole reader of FAIL was `main()`, so under pytest a `.vscode/mcp.json` without `servers`, or a shared-state DB failing `integrity_check`, passed. `check()` now raises `AssertionError` at the failing label and `main()` runs each group in its own `try/except` so the summary line and exit code survive (032c7fa). An AST scan of all 2277 test functions found 7 without an assert or `pytest.raises`; 5 of those still fail by raising, which is enough.
- **Linux baselines now complete (2026-12-07):** `platforms.linux` held 86 baselines and 43 test counts while `platforms.win32` held 142 and 74, so half the suite was compared only on Windows. `--capture` cannot close that gap, because it returns early once a section exists and a workflow cannot commit. A full `--update` on a copy of HEAD in WSL Ubuntu 24.04.5 recorded 162 baselines and 86 test files with 3005 tests. The run used Python 3.12.3 on ext4, with ruff present and kilo, opencode, agy and gitleaks absent, which is what the ubuntu runner has. The 31 older production baselines rose by up to 34.9 points, which is what three days of drift looks like when nothing refreshes them. CI re-runs the ratchet on ubuntu 3.12 and is the authority on these numbers. The runner then corrected one file: `tools/dispatch.py` measured 85.3 on WSL and 83.0 on ubuntu-latest, so a subprocess-heavy module reads high off-runner.

- **A test must not snapshot the checkout (2026-12-07):** `tools/opencode_delegate.py` captures the `--directory` tree before a run that can write, and that flag defaults to the cwd. Eleven tests in `tools/test_opencode_delegate.py` called `main()` without it, so a single `pytest tools/` run copied this repository ten times and left 108.5 MB in `.solocode/restore`. An autouse fixture in `tools/conftest.py` now patches `capture` on both module objects, `tools.restore` and the bare `restore`. A capture aimed at the checkout returns a stand-in, while a capture aimed at a test's own tree still runs for real.
