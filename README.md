# Solo-Code Harness

> **This is not a CLI.** It is a discipline layer that sits between you and whatever AI coding
> agent you already use. It ships rules, skills, hooks and verification gates, then wires them into
> Kilo Code, OpenCode and the Antigravity IDE. The point is not to run a program. The point is that
> an agent working in your repo cannot quietly do the wrong thing.

Version `5.1.1` ships as `solo-code-harness` (`pyproject.toml`). The specification keeps its own
document version (`SPEC.md`, currently `4.4.0`) — two axes, not drift.

---

## Architecture Overview (`v5.1.1`)

Solo-Code Harness (`g-harness`) is a **100% Python `stdlib-only`** (`SPEC §4`) governance, security, and multi-agent delegation harness. All runtime gates, caching, security auditing, and single-file packaging run without external runtime dependencies.

1. **Dual-Engine Security Layer** — `tools/guard_hook.py` + `tools/guard_rules.py` (Python) and `.kilo/hooks/pre-tool-use/gate-guard.js` (Node.js) enforce identical block/allow semantics for destructive commands (including base64, fork bombs, shell variable indirection, `eval`, brace expansion, and multiline payloads), secret leaks, and protected state (`protected_state.py`, `control_paths.py`).
2. **Unified Delegation & Routing Core** — `tools/_delegate_core.py`, `tools/router.py`, `tools/context_pack.py`, and `tools/win_sandbox.py` coordinate workers with compact guardrails, deterministic routing, and process isolation.
3. **Content-Addressed Quality Gates** — `tools/test_cache.py` + `tools/affected_tests.py` cache per-file test results and `zlib`-compressed coverage fragments under `.solocode/test-cache/` keyed by transitive AST imports and `repo_tree_key` (automatically disabled in CI).
4. **Compressed CAS Backup & Telemetry** — `tools/restore.py` stores SHA-256 `zlib`-compressed snapshots (`.z`), `tools/retention.py` manages lifecycle pruning, and `tools/log_miner.py` mines `.solocode/*-usage.jsonl` for latency, token cache ratios, errors, and context bloat.
5. **Mirror Sync & Single-File Distribution** — `tools/generate_harness.py --engines` syncs `.kilo/` to target agent directories (`garden.py` enforces `0` drift), while `tools/build_pyz.py` + `deploy.py --profile zipapp` ship the entire runtime as one executable (`solocode.pyz`).

---

## Performance & Verification Benchmarks (`v4.5.0`)

| Metric | Baseline | `v4.5.0` | Improvement |
| :--- | ---: | ---: | :--- |
| `coverage_gate.py` (full suite) | 471.4s *(orig)* / 69.0s *(xdist)* | **4.59s** *(warm, 103/103 reused, 0.00pp delta)* | **-99.0%** *(~102×)* |
| `checklist.py . --full` (15 gates) | 457.0s *(orig)* / 78.0s | **14.59s** *(warm, 15/15 PASS)* | **-96.8%** *(~31×)* |
| Warm delegation overhead | ~9.39s | **~0.28s** | **-97.0%** |
| `guard_hook` Write (1.1 MB payload) | 214.5ms | **2.89ms** | **-98.7%** |
| `.solocode/restore/` storage | 128.6 MB *(12,012 files)* | **3.83 MB** *(737 `.z` CAS blobs)* | **-97.0%** |
| Prompt & handoff size | `STRICT_GUARDRAIL`: 1,418 chars<br>`render_handoff`: 1,717 chars | **743 chars** *(-47.6%)*<br>**235 chars** *(`--compact`, -86.3%)* | Direct token savings per run |
| Test coverage | Prod: 81.70% / Overall: 90.76% | **Prod: 95.15%** / **Overall: 97.08%** | **+13.45pp** prod *(0 new `# pragma`)* |
| Security mutation & parity | 37 Node mismatches, 63 bypasses | **99.44% Kill Rate** *(179/180, 0 survived)*<br>**0** mismatches, **0** bypasses, **0** overblocks | Verified across 600 fuzz payloads |
| Single-file `solocode.pyz` deploy | ~80 `.py` files copied to `tools/` | **204.63 KB** *(1 file)* / **11 ms** deploy | 44 bundled components, 0 `PYTHONPATH` |

### What's New in `v4.6.0` – `v5.1.1`

- **Elemental Decide Loop (`v4.6.0`):** Added `tools/decision_check.py` and the Decide Loop skills (57 total). Added opt-in `Decision Check` to `checklist.py`.
- **Context Pre-flight & Skill Ablation (`v4.7.0`):** Added `context_pack.py --preflight` (`<= 150` tokens). Added `audit_skill_ablation()` in `log_miner.py`.
- **Adaptive Hybrid Router (`v4.8.0`):** Upgraded `router.py` to `RULES_VERSION = "v3"` (26/26 on `run_routing_eval.py --strict`). Added `--adaptive` health fallback.
- **Autonomous Closed Loop (`v5.0.0` – `v5.1.1`):** Added fencing tokens (`shared_state.py`), `tools/mailbox.py`, and `tools/evolve_loop.py`. Added `ab-check`, sub-15s warm checklist (`14.59s`), and idempotent `deploy.py` upgrades (`v5.1.1`).

---

## Quick Start: Single-File `solocode.pyz` (`--profile zipapp`)

Package the 34 core modules, configs, and gate scripts into a single standalone Python archive (**148.94 KB**) without copying dozens of `.py` files into target repositories.

### 1. Build & verify the archive locally
```bash
# Builds .solocode/dist/solocode.pyz, verifies size < 400 KB and --help
python tools/build_pyz.py --check

# Optional: build to a custom output path
python tools/build_pyz.py --output /path/to/solocode.pyz
```

### 2. Deploy to a target project in ~11 ms
```bash
# Copies only <target>/tools/solocode.pyz + .harness.lock (profile = "zipapp")
python tools/deploy.py deploy /path/to/target-project --profile zipapp
```

### 3. Run gates standalone (no `PYTHONPATH` required)
```bash
python /path/to/target-project/tools/solocode.pyz --help
python /path/to/target-project/tools/solocode.pyz version
python /path/to/target-project/tools/solocode.pyz checklist .
python /path/to/target-project/tools/solocode.pyz security-scan . --strict
python /path/to/target-project/tools/solocode.pyz guard < payload.json
```

Available subcommands: `guard`, `post-run`, `restore`, `retention`, `router`, `meter`, `log-miner`, `context-pack`, `security-scan`, `checklist`, `version`, `--help`.

---

## What it does, in plain language

You give it a job. It splits the job, hands it to the right AI, and checks the result before the
result reaches your project.

| Step | What happens |
|---|---|
| 1. Classify | It reads the request and decides the kind of work, the worker, the model and the budget. |
| 2. Split | The orchestrator writes a self-contained brief. It cannot edit code itself. |
| 3. Fence | It checks the data tier, blocks destructive commands, and snapshots the tree so a write can be undone. |
| 4. Do | An AI worker performs the task. If the primary lane fails, another lane takes over. |
| 5. Clean | Control codes are stripped from the output. |
| 6. Spill | A long result is saved to a report file. The screen keeps the head and the tail. |
| 7. Verify | Five local gates and ten CI jobs run. A large change needs a review receipt. |
| 8. Measure | One line reports runs, tokens, cache share and estimated cost. |
| 9. Remember | Decisions and review receipts are stored for the next session. |

### New in this version

| Feature | What it gives you |
|---|---|
| Usage meter | One line of runs, tokens, cache share and cost, built from every run log. |
| Head and tail spill | A long answer keeps its beginning and its end. The full text goes to a report file. |
| Local workbench | A localhost page for sessions, worktrees, governance, git changes and a restore preview. |
| Adaptive profile | Each model family gets a discipline level. DeepSeek is strict. The others are lean. |

The loop closes: the meter tag and the stored decisions become input for the next routing decision.

## Current feature inventory

Each row names a capability present in this tree today. The Surface column names what an operator calls.

| Area | Capability | Surface |
|---|---|---|
| Classification | The request is sorted into a task type, worker, model and budget before any code moves. | `tools/router.py` |
| Skill selection | Skills are scored per turn, so 57 skill bodies never load at once. | `tools/skill_router.py` |
| Test selection | A reverse dependency lookup narrows a change to the test modules it can affect. | `tools/affected_tests.py` |
| Orchestration | The primary agent splits work, writes briefs, dispatches and verifies. It cannot edit files. | `solocode-orchestrator` |
| DeepSeek lane | The default worker runs DeepSeek V4.1 Flash through the OpenCode CLI, with a model chain and a Kilo fallback. | `tools/opencode_delegate.py` |
| Direct API lane | A one-shot tool loop reaches the provider without a CLI. Commands can run inside a WSL namespace fence. | `tools/model_api.py` |
| Other lanes | Claude and ChatGPT run through FreeModel behind a tier whitelist. The DeepSeek Harness lane is optional. | `tools/free_delegate.py`, `tools/dsh_delegate.py` |
| Write fence | A worker may write only inside `--directory`. Scope is audited against a snapshot taken before the run. | delegate wrappers |
| Control paths | Harness files are a separate class. The wrapper checks them before a write is allowed, unless maintenance was declared. | `tools/control_paths.py` |
| Undo | Every write run captures the tree first. One command restores every file byte for byte. | `tools/restore.py` |
| Isolation | Two writers can run in separate git worktrees, each on its own branch. | `tools/worktree.py` |
| Governance | One facade covers write checks, verification, review receipts and status. | `tools/gov_gate.py` |
| Review | A change over 5 files and 120 lines needs a recorded review from a different model. | `tools/review_pack.py` |
| Coverage | A per-file ratchet, per-file test counts and a per-platform floor all fail the gate. | `tools/coverage_gate.py` |
| Verification | The checklist runs every gate on demand. Pre-commit runs five local gates, and CI repeats the suite on two platforms and four Python versions. | `.github/scripts/checklist.py` |
| Context | A compact handoff pack crosses the compaction boundary with decisions and guards intact. | `tools/context_pack.py` |
| Telemetry | One line reports runs, tokens, cache share and estimated cost. | `tools/meter.py` |
| Session state | Locks and session logs live in a local SQLite database. Snapshots and checkpoints sit beside it under `.solocode/`. | `tools/shared_state.py` |
| Memory | Durable decisions live in `.kilo/memory/MEMORY.md`, with a cold archive for pruned entries. | `.kilo/memory/` |
| Engines | `.kilo/` is the source. Gemini and OpenCode trees are generated from it and checked for drift. | `tools/generate_harness.py` |
| Deployment | A full harness, an engine subset or a governance-only gate can be installed into another project. | `tools/deploy.py` |
| Local workbench | A localhost page shows sessions, worktrees, governance state, git changes and a restore preview. | `tools/gui_server.py` |

## DeepSeek data flow, input to output

A delegated DeepSeek run is one controlled pipe. Everything left of the provider is harness code. Everything right of it is parsed evidence.

```mermaid
flowchart TD
    A["Orchestrator brief<br/>string, max 30,000 chars"] --> B["opencode_delegate._run<br/>argument and policy gates"]
    B -->|"refused: exit 2, 3, 7 or 8"| Z["No provider call"]
    B --> C["Prompt assembly<br/>GUARDRAIL, optional handoff"]
    C --> D["Model resolution<br/>--model, .env, agent, default"]
    D --> E["Arm chain<br/>DeepSeek V4.1 Flash variants"]
    E --> F["run_opencode_cli<br/>Popen, --format json"]
    F --> G["OpenCode CLI<br/>agent and session"]
    G --> H["DeepSeek provider<br/>token inference"]
    H --> I["NDJSON events<br/>text, step_finish, error"]
    I --> J["parse_json_events<br/>text, session, tokens, cost"]
    J --> K{"error event or non-zero exit?"}
    K -->|"failed, tree unchanged"| L["Kilo fallback arm"]
    K -->|"clean"| M["Post-run audit"]
    L --> M
    M --> N["Scope fence<br/>paths outside --directory"]
    M --> O["Control paths and protected state<br/>harness files, credentials"]
    M --> P["post_run_checks<br/>memory cap, secrets, test edits"]
    N --> Q["stdout: answer text<br/>stderr: diagnostics"]
    O --> Q
    P --> Q
    Q --> R["Artifacts<br/>usage row, session record, snapshot, receipt"]
```

| Input | Inside the pipe | Output |
|---|---|---|
| The brief, the `--directory` fence and the policy flags | Gates, model resolution, provider stream parsing, scope and state audits | The answer on stdout, diagnostics on stderr, one usage row and a restore snapshot |

Three facts the diagram cannot show:

- A failed attempt rotates to the next model only when the tree is unchanged.
- The Kilo arm reaches the same model through a different CLI, so an outage needs no code edit.
- A timeout kills the whole process tree, not just the direct child.

An answer past 20,000 characters keeps its first 2,000 and last 500 characters. The full text lands in `.solocode/reports/`.

---

## What problem it solves

An AI agent with write access to your repository is a very fast, very confident intern. Left alone it
will edit files nobody asked about, invent an API that does not exist, call a test suite "passing"
without running it, and delete a file to make an error go away.

This harness does not make the model smarter. It makes the following impossible or expensive:

| Failure | What stops it |
|---|---|
| Editing outside the files a task named | A scope fence, and the patch is checked afterwards |
| Committing a change nobody reviewed | `review-receipt` blocks the commit over 5 files / 120 lines |
| Rewriting a control path to make a gate pass | `CONTROL_PATHS` are a separate, gated class |
| Sending client code to an anonymous gateway | Tier gate, whitelist by default |
| Reporting success on a test run that never happened | Evidence tables, and the orchestrator re-runs the commands |
| Losing a session's decisions at the context boundary | A delta-state handoff pack |
| Growing state until the disk fills | Bounded retention on every writer |

---

## Functional block diagram

```
┌────────────────────────────────────────────────────────────────────────────────────┐
│ A. ENGINE ADAPTERS — what hooks into your agent                                    │
├────────────────────────────────────────────────────────────────────────────────────┤
│ .kilo/hooks/                 23 hooks across 6 events                              │
│    PreToolUse 7    PostToolUse 8    UserPromptSubmit 1                             │
│    SessionStart 3  SessionEnd 2      Stop 2                                        │
│                                                                                    │
│ .opencode/plugins/harness/   3 files, no npm dependency                            │
│    index.js           hooks, executor-mode permission list                         │
│    skill-router.js    picks a few skills per turn                                  │
│    handoff-reader.js  pack -> model request                                        │
          │ permission list  ·  context  ·  compaction  ·  system injection
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ B. ORCHESTRATOR — solocode-orchestrator                                            │
├────────────────────────────────────────────────────────────────────────────────────┤
│ classify -> split -> dispatch -> verify -> report                                  │
│ Never writes code itself. executor-mode is enforced by the                         │
│ runtime, not by the prompt: the wrapper omits --auto, so a                         │
│ write attempt fails at the permission layer.                                       │
          │ 4 delegation lanes, read-only unless a fence is given
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ C. DELEGATION LANES                                                                │
├────────────────────────────────────────────────────────────────────────────────────┤
│ opencode_delegate.py   DeepSeek via OpenCode CLI   primary                         │
│ kilo_cli_delegate.py   DeepSeek via Kilo CLI       fallback                        │
│ free_delegate.py       Claude / ChatGPT            tier-gated                      │
│ dsh_delegate.py        DeepSeek Harness            optional                        │
│                                                                                    │
│ Each lane: scope fence, workspace snapshot, post-run audit                         │
          │ every lane passes the same gates
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ D. GOVERNANCE GATE — tools/gov_gate.py                                             │
├────────────────────────────────────────────────────────────────────────────────────┤
│ check-write      control path -> protected path -> root escape                     │
│                  -> tier client -> executor-mode, in process                       │
│ verify           runs the REAL checklist: --affected | --full                      │
│ record-single-   verdict -> findings -> receipt; both                              │
│   shot           --reviewer and --model are required                               │
│ status           tier, executor-mode, receipt, staged count                        │
│                  fast by default, --deep runs the real verdict                     │
│                                                                                    │
│ --json  ->  {ok, code, gate, summary, details}                                     │
│ exit    ->  0 pass | 1 operational | 2 bad input |                                 │
│             3 unusable answer | 4 blocked | 5 unknown                              │
          │
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ F. PERSISTENT STATE — .solocode/, local only, gitignored                           │
├────────────────────────────────────────────────────────────────────────────────────┤
│ shared-state.db       directory locks, session_log (max 1000)                      │
│ restore/<id>/         one snapshot per write run (keep 50)                         │
│ reviews/<tree>.json   review receipts, the commit gate                             │
│ context-checkpoint    schema-v2 handoff pack                                       │
│ executor-mode         on = delegate writes, do not edit                            │

┌────────────────────────────────────────────────────────────────────────────────────┐
│ CONFIGURATION THAT CHANGES EVERY DOWNSTREAM DECISION                               │
├────────────────────────────────────────────────────────────────────────────────────┤
│ .harness-tier              public | personal | client   (absent = client)          │
│ .solocode/executor-mode    on | off                    (absent = on)               │

```

---

## Feature map by area

### 1. Routing — which lane gets the work

```
prompt ──▶ router.py ──▶ {task_type, worker, model, budget, evidence}
             │
             ├── skill_router.py ──▶ a few skill ids
             │      (131k tokens of skill bodies never load; scoring costs 0.88 ms)
             │
             └── dispatch.py ──▶ family: deepseek | claude | chatgpt
                     └── affected_tests.py ──▶ the test subset by reverse dependency
```

`survey` used to name the Antigravity lane. It now names `cli:opencode` with the `fast-broad` role,
so worker and model are the same lane. The benchmark scores 76.9% over 26 reviewed cases.

### 2. Handoff — surviving the context boundary

```
context_pack.pack()  ──▶ {schema, targets, guards, decisions, verify}
       │
       ├─ trim()  ── 1200 chars: decisions first, then line ranges, then target count.
       │              guards are never trimmed; verify keeps at least one command.
       ├─ write() ──▶ .solocode/context-checkpoint.json
       └─ render_handoff() ──▶ <handoff …>…</handoff>

Readers, all fail-closed on a stale branch or sha:
    OpenCode `compaction`   handoff-reader.js, byte-for-byte parity with the Python renderer
    Kilo   `SessionStart`   calls `context_pack.py --render`
    wrapper `--handoff`     handoff_prefix() in-process
```

Measured on real artifacts: a 20 KB brief goes 5 642 → 256 tokens (95.5%), a 35 KB report goes
9 754 → 272 (97.2%). `pack+read` p95 is 6.7 ms.

### 3. Write gates — three independent layers

| Layer | Enforces | Where |
|---|---|---|
| Scope fence | A worker may write only inside `--allow-dir` | delegate wrappers |
| Control paths | `tools/`, `.kilo/hooks/`, `.github/scripts/`, `AGENTS.md` are a gated class | `control_paths.py` |
| Executor mode | The orchestrator delegates instead of editing | Kilo `PreToolUse`, OpenCode permission list |

A write to a control path by an ordinary worker is refused with exit 3 unless the task is explicitly
harness maintenance.

### 4. Data tier — what may leave the machine

```
tier_gate.resolve_tier(root)       .harness-tier: client | personal | public
        │                                        (absent = client)
        ├── kilo / opencode wrappers:  refusal_for_project()   blocks "client" only
        └── free_delegate.tier_guard(): whitelist              blocks everything but "public"
                                        (or --allow-client-data)
                                        and blocks when the gate cannot be imported
```

The asymmetry is deliberate. Named providers may see client code because the operator chose them.
An anonymous gateway may not, so it gets the stricter rule.

### 5. Verification — evidence, not confidence

```
checklist.py . --full ──▶ 8 gates
    Secret Scan · Ruff · Harness Fingerprint · Boundary Audit
    Harness Eval · Validate Schemas · No-Skips · Coverage Ratchet

review_pack.py --single-shot ──▶ a tool-less reviewer prompt
        │
        ▼  pasted into a different model by hand
review_check.py ──▶ review_receipt.py record ──▶ .solocode/reviews/<tree>.json
        │
        ▼  pre-commit `review-receipt` blocks a large change without one
```

Every controlled test of a worker engine in this repo produced at least one error that was invisible
in the worker's own summary. That is why the gate re-runs the command instead of reading the claim.

### 6. Retention — nothing grows without bound

| Store | Bound | Enforced at |
|---|---|---|
| `session_log` | 1000 rows | every `add_session_entry` (audit trail, not read at startup) |
| `restore/` | 50 snapshots | every snapshot capture |
| session records | `MAX_SETTLED_RECORDS` | `record_start` |

A prune that fails is swallowed. A snapshot that cannot be removed must never fail the run that
created it.

---

## What ships

| Directory | Contents |
|---|---|
| `.kilo/` | **Generation root.** 16 agents, 57 skills, 15 commands, 10 instruction docs, 23 hooks, memory. Every other engine is generated from here. |
| `.gemini/antigravity/` | Generated: 16 agents, 57 skills, 14 commands, 10 instruction docs. Checked by `garden.py`. |
| `.opencode/` | Generated agents plus the three-file harness plugin. |
| `.agents/skills/` | Vendor-neutral skill location, loaded by OpenCode. |
| `tools/` | 166 Python files: generator, gates, delegates, state, 92 test modules. |
| `.github/scripts/` | Six CI scripts: security scan, checklist, boundary audit, skip check, eval, fingerprint. |

---

## Install and run

### Your own project

```bash
# Full harness into an existing project
python tools/deploy.py deploy /path/to/project

# Preview without writing
python tools/deploy.py deploy /path/to/project --dry-run

# A new project from scratch
python tools/deploy.py scaffold /path/to/new-project

# No arguments opens the interactive wizard
python tools/deploy.py
```

### Governance only — for a client-data project

A finance or accounting repo needs the gate, not 57 skills and three engine mirrors.

```bash
python tools/deploy.py deploy /path/to/finance-project --profile governance-only
```

That ships 19 files: the gate, the checklist, their import closure, and a lock listing exactly those.
The layout matters at `tier=client`, because the `*_delegate.py` wrappers are refused there by the
tier gate. The right shape is a minimal gate the project's own agent calls directly through
`tools/gov_gate.py`. An optional third flag selects the engine subset:

| Flag | Effect |
|---|---|
| `--engine all` (default) | Kilo + OpenCode + Gemini trees |
| `--engine kilo` | Kilo tree only |
| `--engine opencode` | OpenCode tree only |
| `--profile governance-only` | Gate and checklist only, no engine |

### Day to day

```bash
# Regenerate every engine from .kilo/
python tools/generate_harness.py --harness all

# All gates
python .github/scripts/checklist.py . --full

# One gate
python .github/scripts/security_scan.py . --strict
python tools/garden.py
python tools/coverage_gate.py

# The gate facade
python tools/gov_gate.py status --json
python tools/gov_gate.py check-write src/app.py --json
python tools/gov_gate.py verify --full --json
```

---

## The gates

| Gate | Command | What it checks |
|---|---|---|
| Secret scan | `security_scan.py . --strict` | Hardcoded credentials, 23 secret patterns |
| Lint | `ruff check .` | Style, with a pinned rule set |
| Lint budget | `check_lint_budget.py` | Findings outside `.ruff.toml` stay at the recorded 0 |
| Schema | `validate_schemas.py` | Agent and skill frontmatter against the Agent Skills caps |
| Coverage ratchet | `coverage_gate.py` | No file below `coverage-budget.json`, and no test count lost |
| Drift | `garden.py` | Engine parity, plus counts, paths and flags in docs that no longer hold |
| Boundary | `boundary_audit.py .` | No project code leaked into harness directories |
| No-skips | `check_skips.py tools/` | A skip without a written reason |
| Stdlib only | `check_stdlib_only.py` | Nothing imported outside the standard library |
| Text hygiene | `check_text_hygiene.py` | Newline at EOF, no trailing space, no CRLF |
| Prose budget | `prose_lint.py` | Long sentences, semicolons and em dashes cannot grow |
| Bypass claims | `check_bypass_claims.py` | A documented `*_BYPASS` name is really read by code |
| Review receipt | `review_receipt.py verify` | A change over 5 files and 120 lines needs a recorded review |
| Governance gate | `gov_gate.py check-write` | One surface over control paths, protected paths, tier, executor-mode |
| Routing benchmark | `run_routing_eval.py` | Report only, never blocks: 26 cases at 76.9% |

---

## Known limits

Stated so a later reader does not mistake them for bugs:

1. **A cold `gov_gate.py` CLI call costs 130-165 ms**, over its 120 ms target. A bare
   `python -c pass` already costs 35 ms here, and the import graph adds 17 ms. The in-process path,
   which is what an embedding caller pays, is p95 0.55 ms against a 30 ms budget.
2. **`personal` is blocked from FreeModel but allowed through Kilo and OpenCode.** Deliberate: an
   anonymous gateway is a different risk from a named provider.
3. **A Kilo hook uses `shell: true`.** A repository path containing a space would break it.
4. **ESLint does not cover `.opencode/plugins/**`.** The toolchain is absent, so the hook skips.
5. **`gov_gate.py check-write` refuses every write in this repository**, because `executor-mode` is
   on. That is the rule working. `status`, `verify` and `record-single-shot` run normally.
6. **`garden.py` checks that a path resolves and a count matches. It cannot tell whether prose
   describing behaviour is still true.** The README once routed review to a retired lane with every
   gate green.

---

## Documentation

| Guide | Covers |
|---|---|
| [`docs/how-harness-works.md`](docs/how-harness-works.md) | The three roles, generated trees, boundaries, fences, state |
| [`docs/governance-gate-contract.md`](docs/governance-gate-contract.md) | The `gov_gate.py` envelope, exit codes, measured performance |
| [`SPEC.md`](SPEC.md) | The formal specification |
| [`.gemini/antigravity/handoff/README.md`](.gemini/antigravity/handoff/README.md) | The GUI relay protocol |

Repository: <https://github.com/solo-code-com/Solo-Code-Harness> (MIT).

---

# Solo-Code Harness — Tiếng Việt

> **Đây không phải một CLI.** Đây là lớp kỷ luật nằm giữa bạn và AI coding agent bạn đang dùng. Nó
> ship rules, skills, hooks và verification gates, rồi nối chúng vào Kilo Code, OpenCode và
> Antigravity IDE. Mục tiêu không phải chạy một chương trình, mà là để agent làm việc trong repo của
> bạn không thể âm thầm làm điều sai.

Phiên bản **`5.1.1`** được phân phối dưới tên `solo-code-harness` (`pyproject.toml`).

---

## Tổng quan kiến trúc (`v5.1.1`)

Solo-Code Harness (`g-harness`) là lớp quản trị, bảo mật và điều phối đa agent **100% Python `stdlib-only`** (`SPEC §4`). Mọi cổng kiểm chứng, cache, kiểm toán bảo mật và đóng gói đơn file đều chạy mà không cần phụ thuộc ngoài.

1. **Lớp bảo mật hai engine** — `tools/guard_hook.py` + `tools/guard_rules.py` (Python) và `.kilo/hooks/pre-tool-use/gate-guard.js` (Node.js) đồng nhất quy tắc chặn/cho qua cho lệnh phá hoại (kể cả base64, fork bomb, biến shell gián tiếp, `eval`, brace expansion, lệnh nhiều dòng), rò rỉ secret và trạng thái bảo vệ (`protected_state.py`, `control_paths.py`).
2. **Lõi điều phối & định tuyến hợp nhất** — `tools/_delegate_core.py`, `tools/router.py`, `tools/context_pack.py` và `tools/win_sandbox.py` điều phối worker với guardrail gọn nhẹ, định tuyến xác định và cô lập tiến trình.
3. **Cổng chất lượng theo địa chỉ nội dung** — `tools/test_cache.py` + `tools/affected_tests.py` lưu cache kết quả test và mảnh coverage nén `zlib` dưới `.solocode/test-cache/` theo import AST bắc cầu và `repo_tree_key` (tự tắt trong CI).
4. **Sao lưu CAS nén & đo lường** — `tools/restore.py` lưu snapshot nén `zlib` theo SHA-256 (`.z`), `tools/retention.py` quản lý dọn dẹp vòng đời, và `tools/log_miner.py` đào log `.solocode/*-usage.jsonl` để đo latency, tỉ lệ cache token, lỗi và độ phình context.
5. **Đồng bộ mirror & phân phối đơn file** — `tools/generate_harness.py --engines` đồng bộ `.kilo/` sang thư mục các engine (`garden.py` đảm bảo `0` drift), còn `tools/build_pyz.py` + `deploy.py --profile zipapp` đóng gói toàn bộ runtime thành 1 file thực thi (`solocode.pyz`).

---

## Benchmark hiệu năng & kiểm chứng (`v4.5.0`)

| Chỉ số | Baseline | `v4.5.0` | Cải thiện |
| :--- | ---: | ---: | :--- |
| `coverage_gate.py` (full suite) | 471.4s *(gốc)* / 69.0s *(xdist)* | **4.59s** *(warm, 103/103 tái dùng, lệch 0.00pp)* | **-99.0%** *(~102×)* |
| `checklist.py . --full` (15 cổng) | 457.0s *(gốc)* / 78.0s | **14.59s** *(warm, 15/15 PASS)* | **-96.8%** *(~31×)* |
| Overhead delegation (warm) | ~9.39s | **~0.28s** | **-97.0%** |
| `guard_hook` Write (payload 1.1 MB) | 214.5ms | **2.89ms** | **-98.7%** |
| Dung lượng `.solocode/restore/` | 128.6 MB *(12,012 file)* | **3.83 MB** *(737 blob CAS `.z`)* | **-97.0%** |
| Kích thước prompt & handoff | `STRICT_GUARDRAIL`: 1,418 chars<br>`render_handoff`: 1,717 chars | **743 chars** *(-47.6%)*<br>**235 chars** *(`--compact`, -86.3%)* | Tiết kiệm token trực tiếp mỗi lượt |
| Độ phủ kiểm thử | Prod: 81.70% / Overall: 90.76% | **Prod: 95.15%** / **Overall: 97.08%** | **+13.45pp** prod *(0 `# pragma` mới)* |
| Đột biến bảo mật & parity | 37 lệch Node, 63 bypass | **99.44% Kill Rate** *(179/180, 0 sống sót)*<br>**0** lệch, **0** bypass, **0** overblock | Kiểm chứng trên 600 payload fuzz |
| Deploy `solocode.pyz` đơn file | ~80 file `.py` chép vào `tools/` | **204.63 KB** *(1 file)* / **11 ms** deploy | 44 thành phần đóng gói, 0 `PYTHONPATH` |

### Điểm mới từ `v4.6.0` – `v5.1.1`

- **Elemental Decide Loop (`v4.6.0`):** Thêm `tools/decision_check.py` và bộ ba kỹ năng ra quyết định (tổng 57 skills). Thêm cổng opt-in `Decision Check`.
- **Context Pre-flight & Skill Ablation (`v4.7.0`):** Thêm `context_pack.py --preflight` (`<= 150` tokens). Thêm `audit_skill_ablation()` trong `log_miner.py`.
- **Adaptive Hybrid Router (`v4.8.0`):** Nâng `router.py` lên `RULES_VERSION = "v3"` (26/26 trên `run_routing_eval.py --strict`). Thêm `--adaptive` chuyển worker dự phòng.
- **Autonomous Closed Loop (`v5.0.0` – `v5.1.1`):** Thêm fencing tokens (`shared_state.py`), `tools/mailbox.py`, và `tools/evolve_loop.py`. Thêm `ab-check`, warm checklist `14.59s`, và nâng cấp idempotent `deploy.py` (`v5.1.1`).

---

## Bắt đầu nhanh: `solocode.pyz` đơn file (`--profile zipapp`)

Đóng gói 34 module cốt lõi, cấu hình và script cổng kiểm chứng thành một file Python độc lập duy nhất (**148.94 KB**) thay vì chép hàng chục file `.py` vào dự án đích.

### 1. Build và kiểm tra file nén cục bộ
```bash
# Build .solocode/dist/solocode.pyz, kiểm tra dung lượng < 400 KB và --help
python tools/build_pyz.py --check

# Tùy chọn: xuất ra đường dẫn khác
python tools/build_pyz.py --output /path/to/solocode.pyz
```

### 2. Deploy vào dự án đích (~11 ms)
```bash
# Chỉ chép <target>/tools/solocode.pyz + .harness.lock (profile = "zipapp")
python tools/deploy.py deploy /path/to/target-project --profile zipapp
```

### 3. Chạy cổng độc lập (không cần `PYTHONPATH`)
```bash
python /path/to/target-project/tools/solocode.pyz --help
python /path/to/target-project/tools/solocode.pyz version
python /path/to/target-project/tools/solocode.pyz checklist .
python /path/to/target-project/tools/solocode.pyz security-scan . --strict
python /path/to/target-project/tools/solocode.pyz guard < payload.json
```

Các subcommand khả dụng: `guard`, `post-run`, `restore`, `retention`, `router`, `meter`, `log-miner`, `context-pack`, `security-scan`, `checklist`, `version`, `--help`.

---

## Nó làm gì, nói đơn giản

Bạn giao một việc. Hệ thống chia việc, giao cho AI phù hợp, rồi kiểm tra kết quả trước khi kết quả vào dự án.

| Bước | Việc xảy ra |
|---|---|
| 1. Phân loại | Đọc yêu cầu và quyết định loại việc, người làm, model và ngân sách. |
| 2. Chia việc | Orchestrator viết bản hướng dẫn đầy đủ. Nó không được tự sửa code. |
| 3. Dựng hàng rào | Kiểm mức dữ liệu, chặn lệnh phá hoại, và chụp ảnh thư mục để hoàn tác được. |
| 4. Thực hiện | Worker AI làm việc. Nếu làn chính lỗi, làn khác tiếp nhận. |
| 5. Làm sạch | Bỏ mã điều khiển khỏi output. |
| 6. Cất phần dài | Kết quả dài được lưu ra file báo cáo. Màn hình giữ đoạn đầu và đoạn cuối. |
| 7. Kiểm chứng | Năm cổng cục bộ và mười job CI chạy. Thay đổi lớn cần biên bản review. |
| 8. Đo lường | Một dòng báo số lượt, token, tỉ lệ cache và chi phí ước tính. |
| 9. Ghi nhớ | Quyết định và biên bản review được lưu cho phiên sau. |

### Mới trong phiên bản này

| Tính năng | Nó cho bạn gì |
|---|---|
| Đồng hồ sử dụng | Một dòng gồm số lượt, token, tỉ lệ cache và chi phí, gom từ mọi nhật ký chạy. |
| Giữ đầu và đuôi | Câu trả lời dài giữ phần đầu và phần cuối. Toàn bộ văn bản vào một file báo cáo. |
| Bảng điều khiển cục bộ | Trang localhost cho phiên, worktree, governance, thay đổi git và xem trước khôi phục. |
| Mức kỷ luật thích ứng | Mỗi nhóm model có một mức. DeepSeek là strict. Các nhóm khác là lean. |

Vòng lặp khép lại: thẻ đo lường và quyết định đã lưu trở thành đầu vào cho lần định tuyến sau.

## Danh mục tính năng hiện tại

Mỗi dòng nêu một năng lực đang có trong cây mã này. Cột Bề mặt là thứ người vận hành gọi.

| Nhóm | Năng lực | Bề mặt |
|---|---|---|
| Phân loại | Yêu cầu được xếp loại việc, người làm, model và ngân sách trước khi code di chuyển. | `tools/router.py` |
| Chọn skill | Skill được chấm điểm mỗi lượt, nên 57 thân skill không nạp cùng lúc. | `tools/skill_router.py` |
| Chọn test | Tra ngược phụ thuộc để thu hẹp về các module test bị ảnh hưởng. | `tools/affected_tests.py` |
| Điều phối | Agent chính chia việc, viết brief, giao việc và xác minh. Nó không được sửa file. | `solocode-orchestrator` |
| Làn DeepSeek | Worker mặc định chạy DeepSeek V4.1 Flash qua OpenCode CLI, có chuỗi model và làn Kilo dự phòng. | `tools/opencode_delegate.py` |
| Làn API trực tiếp | Vòng lặp tool một lượt gọi thẳng provider, không qua CLI. Lệnh có thể chạy trong namespace WSL. | `tools/model_api.py` |
| Làn khác | Claude và ChatGPT chạy qua FreeModel sau whitelist theo tier. Làn DeepSeek Harness là tuỳ chọn. | `tools/free_delegate.py`, `tools/dsh_delegate.py` |
| Hàng rào ghi | Worker chỉ được ghi trong `--directory`. Phạm vi được đối chiếu với snapshot trước khi chạy. | các wrapper delegate |
| Control path | File harness là lớp riêng. Wrapper kiểm tra chúng trước khi cho ghi, trừ khi khai báo bảo trì. | `tools/control_paths.py` |
| Hoàn tác | Mỗi lần chạy có ghi đều chụp cây trước. Một lệnh khôi phục từng file nguyên byte. | `tools/restore.py` |
| Cô lập | Hai người ghi chạy được trong hai worktree git riêng, mỗi cái một nhánh. | `tools/worktree.py` |
| Quản trị | Một bề mặt cho kiểm tra ghi, xác minh, biên bản review và trạng thái. | `tools/gov_gate.py` |
| Review | Thay đổi quá 5 file và 120 dòng cần biên bản review từ model khác. | `tools/review_pack.py` |
| Coverage | Ratchet theo file, số test theo file và floor theo platform đều làm cổng đỏ. | `tools/coverage_gate.py` |
| Xác minh | Checklist chạy mọi cổng khi được gọi. Pre-commit chạy năm cổng cục bộ, CI lặp lại trên hai hệ điều hành và bốn phiên bản Python. | `.github/scripts/checklist.py` |
| Ngữ cảnh | Gói handoff gọn đi qua ranh giới compaction, giữ nguyên quyết định và guard. | `tools/context_pack.py` |
| Đo lường | Một dòng báo số lượt, token, tỉ lệ cache và chi phí ước tính. | `tools/meter.py` |
| Trạng thái phiên | Lock và session log nằm trong SQLite cục bộ. Snapshot và checkpoint nằm cạnh đó dưới `.solocode/`. | `tools/shared_state.py` |
| Bộ nhớ | Quyết định bền nằm trong `.kilo/memory/MEMORY.md`, kèm archive lạnh cho mục đã cắt. | `.kilo/memory/` |
| Engine | `.kilo/` là nguồn. Cây Gemini và OpenCode được sinh từ đó và bị kiểm drift. | `tools/generate_harness.py` |
| Triển khai | Cài được harness đầy đủ, một tập engine, hoặc chỉ cổng quản trị vào dự án khác. | `tools/deploy.py` |
| Bảng cục bộ | Trang localhost hiện phiên, worktree, trạng thái quản trị, thay đổi git và xem trước khôi phục. | `tools/gui_server.py` |

## Luồng dữ liệu qua DeepSeek, từ input đến output

Một lần giao việc cho DeepSeek là một đường ống có kiểm soát. Phần bên trái provider là code của harness. Phần bên phải là bằng chứng đã phân tích.

```mermaid
flowchart TD
    A["Brief từ orchestrator<br/>chuỗi, tối đa 30.000 ký tự"] --> B["opencode_delegate._run<br/>cổng tham số và chính sách"]
    B -->|"bị từ chối: exit 2, 3, 7 hoặc 8"| Z["Không gọi provider"]
    B --> C["Ghép prompt<br/>GUARDRAIL, handoff tuỳ chọn"]
    C --> D["Chọn model<br/>--model, .env, agent, mặc định"]
    D --> E["Chuỗi model<br/>các biến thể DeepSeek V4.1 Flash"]
    E --> F["run_opencode_cli<br/>Popen, --format json"]
    F --> G["OpenCode CLI<br/>agent và session"]
    G --> H["Provider DeepSeek<br/>suy luận token"]
    H --> I["Sự kiện NDJSON<br/>text, step_finish, error"]
    I --> J["parse_json_events<br/>text, session, token, cost"]
    J --> K{"Có error hoặc exit khác 0?"}
    K -->|"lỗi, cây không đổi"| L["Làn Kilo dự phòng"]
    K -->|"sạch"| M["Audit sau chạy"]
    L --> M
    M --> N["Scope fence<br/>ngoài --directory"]
    M --> O["Control path và protected state<br/>file harness, thông tin đăng nhập"]
    M --> P["post_run_checks<br/>trần memory, secret, sửa test"]
    N --> Q["stdout: văn bản trả lời<br/>stderr: chẩn đoán"]
    O --> Q
    P --> Q
    Q --> R["Hiện vật<br/>dòng usage, session record, snapshot, receipt"]
```

| Đầu vào | Bên trong đường ống | Đầu ra |
|---|---|---|
| Brief, hàng rào `--directory` và các cờ chính sách | Các cổng, chọn model, phân tích luồng provider, audit phạm vi và trạng thái | Câu trả lời trên stdout, chẩn đoán trên stderr, một dòng usage và một snapshot khôi phục |

Ba điều sơ đồ không thể hiện:

- Lần thất bại chỉ chuyển sang model kế tiếp khi cây không đổi.
- Làn Kilo tới cùng model qua một CLI khác, nên provider sập không cần sửa code.
- Lệnh quá hạn giết cả cây tiến trình, không chỉ tiến trình con trực tiếp.

Câu trả lời dài quá 20.000 ký tự giữ 2.000 ký tự đầu và 500 ký tự cuối. Toàn bộ văn bản vào `.solocode/reports/`.

---

## Nó giải quyết vấn đề gì

Một agent có quyền ghi vào repo là một thực tập sinh rất nhanh và rất tự tin. Nếu để mặc, nó sẽ sửa
file không ai yêu cầu, bịa ra API không tồn tại, gọi một test suite là "đã pass" mà không chạy, và
xoá file để lỗi biến mất.

Harness không làm model thông minh hơn. Nó làm cho những việc sau trở nên bất khả thi hoặc đắt:

| Thất bại | Thứ chặn nó |
|---|---|
| Sửa ra ngoài các file task đã nêu | Scope fence, và patch bị kiểm lại sau đó |
| Commit thay đổi chưa ai review | `review-receipt` chặn khi quá 5 file / 120 dòng |
| Sửa control path để cổng pass | `CONTROL_PATHS` là lớp riêng, có cổng riêng |
| Gửi code client lên gateway nặc danh | Tier gate, mặc định là whitelist |
| Báo thành công cho lần test không hề chạy | Bảng bằng chứng, và orchestrator chạy lại lệnh |
| Mất quyết định của phiên ở ranh giới context | Delta-state handoff pack |
| State phình tới khi đầy đĩa | Bounded retention ở mọi chỗ ghi |

## Sơ đồ khối chức năng

```
┌────────────────────────────────────────────────────────────────────────────────────┐
│ A. ENGINE ADAPTERS — thu noi vao agent cua ban                                     │
├────────────────────────────────────────────────────────────────────────────────────┤
│ .kilo/hooks/                 23 hook, 6 su kien                                    │
│    PreToolUse 7    PostToolUse 8    UserPromptSubmit 1                             │
│    SessionStart 3  SessionEnd 2      Stop 2                                        │
│                                                                                    │
│ .opencode/plugins/harness/   3 file, khong phu thuoc npm                           │
│    index.js           hook, permission list executor-mode                          │
│    skill-router.js    chon vai skill moi luot                                      │
│    handoff-reader.js  pack -> model request                                        │
          │ permission list  ·  context  ·  compaction  ·  chen system
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ B. ORCHESTRATOR — solocode-orchestrator                                            │
├────────────────────────────────────────────────────────────────────────────────────┤
│ phan loai -> chia -> giao -> xac minh -> bao cao                                   │
│ Khong tu ghi code. executor-mode do runtime ep, khong phai                         │
│ do prompt: wrapper bo --auto, nen lenh ghi that bai ngay                           │
│ tai lop permission.                                                                │
          │ 4 lan delegation, read-only tru khi co fence
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ C. DELEGATION LANES                                                                │
├────────────────────────────────────────────────────────────────────────────────────┤
│ opencode_delegate.py   DeepSeek qua OpenCode   chinh                               │
│ kilo_cli_delegate.py   DeepSeek qua Kilo CLI   du phong                            │
│ free_delegate.py       Claude / ChatGPT        qua tier gate                       │
│ dsh_delegate.py        DeepSeek Harness        tuy chon                            │
│                                                                                    │
│ Moi lan: scope fence, snapshot workspace, audit sau chay                           │
          │ moi lan deu qua cung bo cong
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ D. GOVERNANCE GATE — tools/gov_gate.py                                             │
├────────────────────────────────────────────────────────────────────────────────────┤
│ check-write      control path -> protected path -> thoat root                      │
│                  -> tier client -> executor-mode, in-process                       │
│ verify           chay checklist that: --affected | --full                          │
│ record-single-   verdict -> findings -> receipt; ca                                │
│   shot           --reviewer va --model deu bat buoc                                │
│ status           tier, executor-mode, receipt, so file staged                      │
│                  mac dinh nhanh, --deep moi chay verdict that                      │
│                                                                                    │
│ --json  ->  {ok, code, gate, summary, details}                                     │
│ exit    ->  0 pass | 1 loi van hanh | 2 input sai |                                │
│             3 answer khong dung | 4 bi chan | 5 khong ro                           │
          │
          ▼
┌────────────────────────────────────────────────────────────────────────────────────┐
│ F. TRANG THAI BEN — .solocode/, local, gitignored                                  │
├────────────────────────────────────────────────────────────────────────────────────┤
│ shared-state.db       lock thu muc, session_log (tran 1000)                        │
│ restore/<id>/         snapshot moi lan ghi (giu 50)                                │
│ reviews/<tree>.json   receipt review, cung cho cong commit                         │
│ context-checkpoint    handoff pack schema v2                                       │
│ executor-mode         on = giao viec, khong tu sua                                 │

┌────────────────────────────────────────────────────────────────────────────────────┐
│ CAU HINH DOI MOI QUYET DINH PHIA SAU                                               │
├────────────────────────────────────────────────────────────────────────────────────┤
│ .harness-tier              public | personal | client   (vang = client)            │
│ .solocode/executor-mode    on | off                    (vang = on)                 │

```

## Bản đồ tính năng

### 1. Định tuyến — làn nào nhận việc

```
prompt ──▶ router.py ──▶ {task_type, worker, model, budget, evidence}
             ├── skill_router.py ──▶ a few skill ids
             │      (131k token thân skill không bao giờ nạp; chấm điểm 0,88 ms)
             └── dispatch.py ──▶ family: deepseek | claude | chatgpt
                     └── affected_tests.py ──▶ tập test theo reverse dependency
```

`survey` từng trỏ làn Antigravity, nay trỏ `cli:opencode` với role `fast-broad`, nên worker và model
cùng một làn. Benchmark đạt 76,9% trên 26 ca đã review.

### 2. Handoff — sống qua ranh giới context

```
context_pack.pack()  ──▶ {schema, targets, guards, decisions, verify}
       ├─ trim()  ── 1200 ký tự: quyết định trước, rồi dải dòng, rồi số target.
       │              guards không bao giờ bị cắt; verify giữ ít nhất 1 lệnh.
       ├─ write() ──▶ .solocode/context-checkpoint.json
       └─ render_handoff() ──▶ <handoff …>…</handoff>
```

Ba đường đọc, đều fail-closed khi branch hoặc sha lệch: OpenCode `compaction` qua
`handoff-reader.js` (parity từng byte với bản Python), Kilo `SessionStart` gọi `--render`, và wrapper
`--handoff` gọi `handoff_prefix()`.

Đo trên mẫu thật: brief 20 KB từ 5 642 xuống 256 token (95,5%), report 35 KB từ 9 754 xuống 272
(97,2%). `pack+read` p95 là 6,7 ms.

### 3. Cổng ghi — ba lớp độc lập

| Lớp | Ép điều gì | Ở đâu |
|---|---|---|
| Scope fence | Worker chỉ ghi trong `--allow-dir` | các wrapper delegate |
| Control paths | `tools/`, `.kilo/hooks/`, `.github/scripts/`, `AGENTS.md` là lớp riêng | `control_paths.py` |
| Executor mode | Orchestrator giao việc thay vì tự sửa | Kilo `PreToolUse`, permission list OpenCode |

### 4. Data tier — thứ gì được rời máy

```
tier_gate.resolve_tier(root)       .harness-tier: client | personal | public
        │                                        (vắng = client)
        ├── wrapper kilo / opencode:  refusal_for_project()  chỉ chặn "client"
        └── free_delegate.tier_guard(): whitelist            chỉ cho "public"
                                        (hoặc --allow-client-data)
                                        và chặn khi không import được cổng
```

Bất đối xứng này có chủ đích. Provider có tên được thấy code client vì người vận hành đã chọn nó.
Gateway nặc danh thì không, nên nó chịu luật chặt hơn.

### 5. Kiểm chứng — bằng chứng, không phải tự tin

```
checklist.py . --full ──▶ 8 cổng
    Secret Scan · Ruff · Harness Fingerprint · Boundary Audit
    Harness Eval · Validate Schemas · No-Skips · Coverage Ratchet

review_pack.py --single-shot ──▶ prompt cho reviewer không có tool
        │
        ▼  người dán sang model khác
review_check.py ──▶ review_receipt.py record ──▶ .solocode/reviews/<tree>.json
        │
        ▼  pre-commit `review-receipt` chặn thay đổi lớn không có receipt
```

### 6. Retention — không gì phình vô hạn

| Kho | Trần | Ép ở đâu |
|---|---|---|
| `session_log` | 1000 dòng | mỗi `add_session_entry` (nhật ký audit, không đọc lúc khởi động) |
| `restore/` | 50 snapshot | mỗi lần capture |
| session record | `MAX_SETTLED_RECORDS` | `record_start` |

Prune lỗi thì bỏ qua. Một snapshot không xoá được không bao giờ được làm hỏng lần chạy đã tạo ra nó.

## Cài và chạy

```bash
# Full harness vào dự án có sẵn
python tools/deploy.py deploy /duong/dan/du-an

# Xem trước, không ghi
python tools/deploy.py deploy /duong/dan/du-an --dry-run

# Dự án mới
python tools/deploy.py scaffold /duong/dan/du-an-moi

# Chỉ cổng quản trị — cho dự án tier=client
python tools/deploy.py deploy /duong/dan/du-an --profile governance-only
```

`--profile governance-only` ship 19 file: cổng, checklist, closure import của chúng, và lock liệt kê
đúng số đó. Bố cục này đúng ở `tier=client`, vì các wrapper `*_delegate.py` bị tier gate từ chối ở
đó. Hình dạng đúng là cổng tối thiểu để agent của dự án gọi trực tiếp qua `tools/gov_gate.py`.

Lệnh hằng ngày:

```bash
# Sinh lại mọi engine từ .kilo/
python tools/generate_harness.py --harness all

# Toàn bộ cổng
python .github/scripts/checklist.py . --full

# Một cổng
python .github/scripts/security_scan.py . --strict
python tools/garden.py
python tools/coverage_gate.py

# Bề mặt cổng
python tools/gov_gate.py status --json
python tools/gov_gate.py check-write src/app.py --json
python tools/gov_gate.py verify --full --json
```

## Giới hạn đã biết

Ghi lại để người đọc sau không nhầm là lỗi:

1. **Một lệnh `gov_gate.py` cold tốn 130-165 ms**, vượt mục tiêu 120 ms. `python -c pass` đã tốn
   35 ms, import graph thêm 17 ms. Đường in-process, thứ một caller nhúng thật sự trả, là p95
   0,55 ms so với ngân sách 30 ms.
2. **`personal` bị chặn ở FreeModel nhưng cho qua ở Kilo và OpenCode.** Có chủ đích.
3. **Một hook Kilo dùng `shell: true`.** Path repo có dấu cách sẽ vỡ.
4. **ESLint không phủ `.opencode/plugins/**`.** Toolchain vắng nên hook skip.
5. **`gov_gate.py check-write` từ chối mọi lệnh ghi tại repo này** vì `executor-mode` đang on. Đó là
   luật đang chạy đúng. `status`, `verify` và `record-single-shot` vẫn chạy bình thường.
6. **`garden.py` kiểm path có resolve và count có khớp. Nó không biết đoạn văn mô tả hành vi còn
   đúng hay không.** README từng trỏ review vào một làn đã gỡ trong khi mọi cổng đều xanh.

## Tài liệu

| Hướng dẫn | Nội dung |
|---|---|
| [`docs/how-harness-works.md`](docs/how-harness-works.md) | Ba vai trò, cây sinh tự động, boundary, fence, state |
| [`docs/governance-gate-contract.md`](docs/governance-gate-contract.md) | Envelope, exit code, hiệu năng đo được |
| [`SPEC.md`](SPEC.md) | Đặc tả hình thức |
| [`.gemini/antigravity/handoff/README.md`](.gemini/antigravity/handoff/README.md) | Giao thức GUI relay |

Kho chính thức: <https://github.com/solo-code-com/Solo-Code-Harness> (MIT).

## Giấy phép

MIT.

<!-- Behavioural invariants: each id below must exist in contracts/invariants.json. -->
<!-- invariant:tier-gate-fail-closed -->
<!-- invariant:tier-gate-tier-set -->
<!-- invariant:context-pack-defaults -->
<!-- invariant:context-pack-read-missing-is-empty -->
<!-- invariant:control-paths-fence -->
<!-- invariant:control-paths-shape -->
