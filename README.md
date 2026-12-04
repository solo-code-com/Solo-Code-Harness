# Solo-Code CLI

AI coding agent harness — rules, skills, hooks, and verification gates for disciplined Solo-Code engineering.


> **v4.2.0:** OpenCode engine reintroduced as a first-class primary agent engine (removed in v4.0.0 as a 100%-parity mirror with no unique capability, then brought back once OpenCode v1.18+'s stable native format made near-identity regeneration from `.kilo/` cheap). Full history in `.kilo/memory/MEMORY.md` → "Decisions".

> **Canonical repository:** <https://github.com/solo-code-com/Solo-Code-Harness> (MIT). The engine
> version `4.3.1` is stamped in `.harness.lock`, `agent.yaml` and `pyproject.toml`; the
> specification keeps its own document version (`SPEC.md`, currently `4.4.0`) — two axes, not drift.

## Quick Start

```bash

# POSIX environment launchers (Linux/WSL)
./antigravity-env.sh   # Antigravity IDE environment (GUI handoff only)
./opencode-env.sh      # OpenCode CLI worker environment

# Regenerate every engine from .kilo/ source
python tools/generate_harness.py --harness all

# Run all quality gates
make check

# Single gates
make test              # Harness tests
make security-scan     # Secret detection
make validate          # Schema validation (.kilo/ + .opencode/skills)
make garden            # Drift detection (.kilo <-> .agents / .opencode / .gemini)

# Integration tests (shared state)
python tools/test_integration.py

# No-skips test policy
python .github/scripts/check_skips.py tools/
```

## Scaffold & Deploy

Use `tools/deploy.py` to replicate this harness into new or existing projects.
Deploy is **runtime-only**: it copies what a target project needs to actually
*run* the AI-CLI harness (agents/skills/commands/hooks/config), never
Solo-Code-CLI's own dev tooling (`deploy.py`, `garden.py`, `generate_harness.py`,
`test_*.py`), meta docs (`SPEC.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`,
`SECURITY.md`), CI workflows, or this repo's own accumulated memory — target
projects get fresh blank memory templates instead.

### Scaffold a new project

```bash
# Create a new project from scratch with full harness
python tools/deploy.py scaffold /path/to/new-project

# Custom project name and description
python tools/deploy.py scaffold /path/to/new-project --name my-app --description "My app"

# Kilo-only engine
python tools/deploy.py scaffold /path/to/new-project --engine kilo

```

Scaffold creates the directory, copies engine configs (Kilo + OpenCode + Gemini, runtime-only — see "Deploy is runtime-only" note above), generates `.gitignore` and `README.md`, runs `git init`, and prints post-setup instructions.

### Deploy to an existing project

```bash
# Copy harness into an existing project directory
python tools/deploy.py deploy /path/to/existing-project

# Dry run — preview changes without copying
python tools/deploy.py deploy . --dry-run
```

### Governance-only profile

For a project that only needs the gate — a finance or accounting repo, say — the
full harness is too much: 53 skills and three engine mirrors the project never
uses. `--profile governance-only` ships 19 files instead: the gate, the
checklist and their import closure, plus a `.harness.lock` that lists exactly
those files.

```bash
python tools/deploy.py deploy /path/to/finance-project --profile governance-only
```

That layout matters at `tier=client`: the `*_delegate.py` wrappers are refused
there by `tier_gate`, so the right shape is a minimal gate the agent and its own
CLI call directly through `tools/gov_gate.py`, not a full framework deploy. The
deployed tree runs `gov_gate.py status`, `check-write`, `verify --full` and
`record-single-shot` with no missing module; the smoke test
`tools/test_deploy_governance_profile.py` proves it on a clean temp repo.

### Auto-detect

```bash
# Auto-detect: scaffold if target missing, deploy if exists
python tools/deploy.py /path/to/target
```

### Interactive mode

```bash
# No arguments → interactive setup wizard
python tools/deploy.py
```

---

## Structure

| Directory | Purpose |
|---|---|
| `.kilo/` | **Generation root** — every generated engine is produced from this directory. Kilo Code: agents (16), skills (53), commands (15, incl. `ship`), hooks, memory, instruction. Edit here first. The Kilo runtime hooks still live here, but the repository targets OpenCode v2, not the Kilo application. |
| `.gemini/antigravity/` | Gemini/Antigravity: agents (16), skills (53), commands (14), knowledge (2). Auto-synced from `.kilo/` by `tools/generate_harness.py`; checked by `tools/garden.py`. |
| `.github/` | Shared scripts: `security_scan.py`, `checklist.py`, `check_skips.py`, `eval_harness.py`, `boundary_audit.py`, `security-allowlist.txt` |
| `tools/` | Generator (`generate_harness.py`, `skills_engine.py`), validator, drift detector (`garden.py`), integration tests, `shared_state.py` |

The machinery behind these directories is described in one page:
[`docs/how-harness-works.md`](docs/how-harness-works.md) covers the three roles, the
generated trees, the boundaries and their fingerprint, the two write gates, the worker
fences, the verification stack, and which state survives a session.

## Model Providers & the 3-Role Pipeline

Four providers are generated into `.opencode/opencode.json` — `deepseek`, `openrouter`,
`commandcode` and `silkcompute` — with **18 model ids** (deepseek 2, openrouter 5, commandcode 5,
silkcompute 6) declared in `tools/opencode_engine.py`. The `opencode-go` catalog (**95 ids**) is
not generated: those ids come from OpenCode's global config (`~/.config/opencode/opencode.json`).
`commandcode` takes its base URL from `.env` (`COMMANDCODE_BASE_URL`) and is interpolated
verbatim, so nothing may strip a trailing `/v1` or `/provider/v1` from it; `deepseek` uses the
fixed `https://api.deepseek.com`, and `openrouter` and `silkcompute` use fixed public constants.
`tools/check_model_catalog.py` checks the declared provider ids except silkcompute against `GET /models` (plus `--probe`) and
resolves each `opencode-go/...` role id against `_PROVIDER_MODELS`. Ids are never taken
from memory.

Work is routed through three roles, declared in `.kilo/agents/solocode-orchestrator.md`:

| Role | Engine | Notes |
|---|---|---|
| **solocode-orchestrator** — routes only | agent on `opencode-go/deepseek-v4.1-flash` | `edit: deny`; the wrapper launches it without `--auto` so the deny binds; it also resolves the project `default_agent` before granting `--auto`, and `tools/router.py` records the routing decision |
| **DeepSeek V4.1 Flash** — implementation | OpenCode CLI (`tools/opencode_delegate.py`) or the direct API arm (`tools/model_api.py`) | one-shot: 2.3 s trivial, 22 s one file; 503 above ~38 K-token prompts; `--sandbox wsl` runs the same brief inside the namespace fence (8.5 s warm); `--enforce-scope` (on opencode_delegate.py only) strictly fails with exit 4 on out-of-scope edits |
| **OpenCode (DeepSeek)** — fast and broad work | OpenCode CLI (`tools/opencode_delegate.py`) | quick lookups, repo-wide survey |

Architecture, product and security judgment is not delegated: workers are context-blind.

**Independent review is a manual round.** `python tools/review_pack.py --out <dir> --single-shot` writes a reviewer prompt; the operator pastes it into Gemini by hand and brings the answer back, then `python tools/review_receipt.py record --reviewer ... --model ... --findings ...` seals it. No CLI wrapper drives Gemini any more — `tools/antigravity_delegate.py` was removed. The automated second lane is `tools/free_delegate.py` (Claude/ChatGPT), which refuses a `tier=client` project unless `--allow-client-data` is passed.

**A worker's output is a claim, not a result.** In controlled tests each worker produced at least
one error invisible in its own summary — a wrong finding marked "Confident: Yes", two false
positives reported as "unsure about: nothing". Their evidence is reliable; their self-assessment is
not, so the orchestrator re-runs the commands and the real gates before trusting a change.

### Routing decisions

- `tools/router.py "<task>"` classifies a task by rule table and names a brain, a worker, a model and a budget.
  `--dry-run` appends the decision to `.solocode/route-decisions.jsonl`; nothing is spawned.
- The brain fallback chain lives in `tools/config/model-roles.json` as `routing_brains`; it never falls back to the
  executor model.
- `tools/router.py "<task>" --shadow` also asks the decision model and records its answer next to the
  rule's, without changing the route. `tools/router_eval.py` reads that ledger and refuses to claim a
  winner while the sample is too small or the labels cannot be linked to run outcomes.

Writes need `--agent solo-code-engineer`; without it the wrapper now withholds `--auto`.

## Core Operating Discipline

- **Surgical Changes**: Touch only what the request asks for. Match existing conventions; clean up only orphaned code created by your own edits.
- **Simplicity First**: Write the minimum code that solves the problem. No single-use abstractions, no speculative configurability, and no error handling for impossible scenarios.
- **Upgraded Socratic Gate**: For complex or ambiguous requests, state 2-3 candidate approaches with estimated effort and trade-offs. Ask the user to choose; resolving ambiguity beats counting questions.
- **Goal-Driven Execution**: Break implementation plans into verifiable steps formatted as `1. [Action] → verify: [check]`, ending with an observable `Done when:` criterion.
- **Anti-Hallucination**: Verify library existence before use (A-1..A-6), never invent function signatures or paths, and always re-verify claims with real command output.

## Confinement (WSL sandbox)

Workers that need to run code in a loop can be fenced with `tools/wsl_sandbox.sh` (wired as
`tools/model_api.py --sandbox wsl`): a private `/tmp` tmpfs, the workspace bound at `/tmp/work`,
every Windows drive overlaid with its own tmpfs, and `/home` + `/root` read-only. `/mnt/wsl*` stays
visible on purpose — hiding it kills DNS. The Windows ACL restricted-token path was measured and
rejected: it breaks TLS (`SEC_E_NO_CREDENTIALS`), so no worker that calls an API can run inside it.

The fence is now selectable instead of mandatory: `tools/opencode_delegate.py` accepts
`--sandbox {auto,win,wsl}` (default `auto`). `auto` resolves to `wsl` only on Windows where the
probe passes (`wsl`, `unshare` and `$HOME/.local/bin/opencode` all present), and to `win`
otherwise. In `wsl` mode the worker runs inside
`tools/wsl_sandbox.sh` with HOME and the XDG directories redirected to `.solocode/sandbox-home`
inside the workspace. Keys are carried by `WSLENV`, and the default model switches from
`opencode-go/beam-free` to `deepseek/deepseek-flash`, because the Go plan is not authenticated
in WSL. The fence fails closed: a missing mount or an unshare-less invocation makes the fence
script itself exit 69, and the wrapper surfaces that as its ordinary non-zero worker failure
(exit 2, `Error: opencode CLI exit code 69`) instead of running unfenced. A fenced run that
produced no output is therefore a fence failure, not a model failure. Measured on this machine:
8.5 s warm / 16.7 s cold for a one-shot brief, 56.5 s for a one-file task. State and output land
only inside the workspace. What still cannot run inside the fence: the Windows binaries
(`opencode.exe`, `kilo.exe`, `cmd.exe`). Interop is gone once `/mnt/*` is overlaid, so the Linux
builds must be installed first (`npm i -g --prefix ~/.local @opencode/cli`, verified v2.1.4).

Measured: two commands inside the fence in 10.9 s (pytest 9.1.1, ruff 0.17.1), writes outside the
workspace refused, TLS 200. Agreed but not built: a docker fence (daemon not running) and dsh
inside WSL to use its bwrap sandboxes, which are inert on Windows.

## DeepSeek Harness Port (Tier A)

Ports architecture patterns from the upstream reference
[DeepSeek harness](docs/dsh-port-map.md) (226 npm packages, MIT) as
capability seams — Service Definition / Provider / Consumer — without pulling in
Cordis or the TypeScript runtime.

| Module | Role | Ports from |
|---|---|---|
| `tools/agent_scope.py` | Scoped tool registry (global + per-agent shadow + dispose) | `core/scope` |
| `tools/compaction.py` | Byte/char budget policy | `compaction` |

Decision record: [`docs/dsh-port-plan.md`](docs/dsh-port-plan.md) (scope),
[`docs/dsh-port-map.md`](docs/dsh-port-map.md) (49-package-group map covering 226 npm packages + postmortem
lessons). Tier B/C (running the dsh SDK/runtime as a third executor) is blocked:
the runtime's single-file executable is a Linux/macOS-only non-goal, and
`deepseek-v4-pro` is already reachable via OpenCode CLI + opencode-go — no
harness change required.

## Shared State (Cross-Engine, Local-Only)

Hai file SQLite local-only, đều nằm trong `.solocode/` (đã bị `.gitignore` chặn):

- **`.solocode/shared-state.db`** — nhật ký sự kiện đa engine + khoá file:
  - **`session_log`** - mỗi session được ghi lại: engine, model, files changed, verification (giữ tối đa 1000 dòng gần nhất). Writer hiện có: `free_delegate.py` ghi engine `free-claude`/`free-chatgpt` sau mỗi lần chạy có ghi file hoặc lỗi; các engine khác gọi `SharedState.add_session_entry` trực tiếp.
  - **`active_locks`** - ngăn 2 engine sửa cùng 1 file cùng lúc (tự hết hạn sau 2 giờ); do worker lấy/trả qua `acquire_lock`/`release_lock`. `antigravity_delegate.py` và `free_delegate.py` (khi `--write`) đều lấy khoá thư mục trước khi chạy.
  - **`features`**, **`shared_memory_*`** — đã gỡ khỏi schema (bị `DROP TABLE IF EXISTS` khi mở DB từ 2026-11-25); không dùng. Task tracking dùng `git log` + `.kilo/memory/MEMORY.md`.
- **`.solocode/sessions.db`** - registry phiên (`tools/session_registry.py`): model, files changed, status mỗi session. Không có writer tự động; dùng khi cần tra cứu thủ công.

```bash
python tools/shared_state.py show
python tools/shared_state.py locks
python tools/shared_state.py validate
```

Bản đồ hai store và lý do tách vai trò: [`.kilo/instruction/shared-state.md`](.kilo/instruction/shared-state.md); biên bản nghiệm thu: [`docs/deepseek-harness-upgrade-acceptance.md`](docs/deepseek-harness-upgrade-acceptance.md).

## Gates

| Gate | Command | What it checks |
|---|---|---|
| Lint | `ruff check .` | Python code style |
| Lint budget | `python tools/check_lint_budget.py` | Findings that `.ruff.toml` does not enable stay at their recorded budget |
| Schema | `make validate` | `.kilo/` agent and skill frontmatter, plus the generated `.opencode/skills` copies, checked against the Agent Skills caps |
| Coverage ratchet | `python tools/coverage_gate.py` | Per-file coverage may not fall below `tools/config/coverage-budget.json` |
| Drift | `make garden` | `.kilo` ↔ `.opencode` / `.gemini` / `.agents` parity, with documented command exceptions |
| Document truth | `make garden` | Counts, cited paths, documented CLI flags, enforcement claims and skill references must match reality — see [SPEC.md §7.2.1](SPEC.md) |
| Harness Tests | `make test` | Generator + shared-state (`tools/test_*.py`) |
| Integration | `python tools/test_integration.py` | shared state schema |
| Security | `make security-scan` | Hardcoded secrets |
| Gitleaks | `make gitleaks` | Secret scan over the whole tree with `.gitleaks.toml` (the harness's own scanner runs separately) |
| Boundary | `python .github/scripts/boundary_audit.py .` | No project files leaked into harness dirs |
| No-Skips | `python .github/scripts/check_skips.py tools/` | Unauthorized test skips (skip/skipif without reason) |
| Stdlib-only | `make stdlib-only` | `tools/` and `.github/scripts/` import nothing outside the standard library (SPEC section 4) |
| Text hygiene | `make text-hygiene` | Tracked sources end with a newline, carry no trailing space, and contain no CRLF |
| Bypass claims | `make bypass-claims` | A documented `*_BYPASS` / `*_OVERRIDE` name must be read by code, not only by prose |
| Prose budget | `make prose` | Long sentences, semicolons and em dashes may not grow past their recorded baseline |
| Ruff pin | `make lint-pin` | Runs the ruff version the commit hook pins, so make check and a commit cannot disagree |
| Review receipt | `python tools/review_receipt.py verify` | A staged change over 5 files and 120 lines needs a receipt recorded after /review; the gate blocks, the advisory hook above only measures |
| Governance gate | `python tools/gov_gate.py check-write <paths>` | One fail-closed surface: `check-write` (control/protected paths, root escape, executor-mode), `verify --affected/--full`, `record-single-shot`, `status`. Contract: `docs/governance-gate-contract.md` |
| Handoff pack | `python tools/context_pack.py --stamp` | Delta-state pack (schema v2) for a task: targets, guards, decisions, verify. Read by the OpenCode `compaction` hook and the Kilo `SessionStart` hook |
| Task receipt | `python tools/task_receipt.py list` | Lightweight proof records (.json + .md) for delegated worker runs: brief, scope, diffstat, tests, and status |
| Circuit breaker | `python tools/circuit_breaker.py status --task <id>` | Loop budget protection: trips on 3 consecutive identical errors, emitting TASK_FAILURE_REPORT.md without destructive rollback |
| Routing benchmark | `python tools/run_routing_eval.py` | REPORT, never blocks: 26 reviewed cases score route(); exits 0 on a mismatch and --strict exits 1. Labels record desired behaviour and are never copied from current output. |

## Slash Commands (Kilo + OpenCode)

| Command | Purpose |
|---|---|
| `/verify` | Run all verification gates |
| `/plan` | Delegate to planner agent |
| `/decide` | Delegate to architect agent |
| `/ship` | Pre-launch checklist |
| `/commit` | Create conventional commit |
| `/debug` | Systematic debugging workflow |

## Gemini/Antigravity workers (GUI handoff)

The Antigravity CLI wrapper was retired. The Antigravity IDE remains a GUI
handoff channel when a *rendered* UI needs human verification: the orchestrator
writes a plan to `.gemini/antigravity/handoff/inbox/<slug>-plan.md`, you relay
one line to Antigravity, and start. No command line is needed to talk to it.
Full protocol: `.gemini/antigravity/handoff/README.md`.

### Which worker gets which job

The orchestrator proposes a worker on its own when the shape fits — you should
not have to remember these exist. The Kilo session-start hook and the
OpenCode harness plugin surface the harness state at session start.

| Work shape | Route to | Why |
|---|---|---|
| Read >5 files, then summarize/compare/audit | **OpenCode CLI** (`explore` subagent for breadth) | Large context through a headless worker |
| Repo-wide survey — "where else does X appear?" | **OpenCode CLI** | The `survey` route now names `cli:opencode` |
| Independent review of a design or diff | **Manual round** — `review_pack.py --single-shot` | A different model reads it; no CLI wrapper drives Gemini |
| UI verification, screenshots, recordings | **Antigravity GUI handoff** | The IDE is the only route that sees a rendered UI |
| Small mechanical edit, boilerplate, one test | **OpenCode CLI** | Headless — costs you nothing |
| Scoped code writing behind an explicit fence | **OpenCode CLI** (narrow) / **Kilo CLI** (batch, fallback) | Both need the fence in writing |
| Architecture / product / security decisions | **Neither** | Judgment is not delegable |
| Anything needing the session's history | **Neither** | Workers are context-blind |

OpenCode CLI and Kilo CLI are headless, so the orchestrator delegates directly.
OpenCode CLI is the executor (reasoning depth + cache tracking); Kilo CLI is the
measured fallback when the OpenCode lane hangs. The Antigravity CLI lane was
retired on 2026-12-03, so the IDE remains **only** for rendered-UI work, and
independent review is a manual `--single-shot` round. This routing cannot be
hard-enforced — no hook blocks a direct multi-file read — so it is a policy plus
the session-start reminder, not a gate.

**Everything every worker returns is verified.** In controlled tests each
shipped an error that was invisible in its own summary — a wrong finding
marked "Confident: Yes", and two false positives reported as "unsure
about: nothing". Their evidence is reliable; their self-assessment is not.
Full guide: `docs/governance-gate-contract.md` (review + gate contracts) and `.gemini/antigravity/handoff/README.md` (GUI relay).

## MCP Servers

| Server | Status | Purpose |
|---|---|---|
| `sequential-thinking` | Configured | Chain-of-thought reasoning for complex problems |
| `memory` | Configured | Persistent knowledge-graph memory across sessions |
| `context7` | Configured | Live library documentation lookup |
| `playwright` | Configured | Browser E2E testing (needs `npx playwright install chromium`) |

---

# Solo-Code CLI — Tiếng Việt

Bộ harness (dây cương) cho AI coding agent — rules, skills, hooks và verification gates dành cho kỹ thuật Solo-Code có kỷ luật.


> **v4.2.0:** tái bổ sung engine OpenCode làm engine chính (đã gỡ ở v4.0.0 vì là bản mirror 100% không có giá trị riêng, sau đó đưa lại khi định dạng native ổn định của OpenCode v1.18+ giúp sinh lại từ `.kilo/` gần như đồng nhất, chi phí thấp). Lịch sử đầy đủ trong `.kilo/memory/MEMORY.md` → "Decisions".

## Bắt đầu nhanh

```bash

# Bộ launcher môi trường POSIX (Linux/WSL)
./antigravity-env.sh   # Môi trường Antigravity IDE (chỉ GUI handoff)
./opencode-env.sh      # Môi trường OpenCode CLI worker

# Sinh lại mọi engine từ nguồn .kilo/
python tools/generate_harness.py --harness all

# Chạy tất cả quality gates
make check

# Gates riêng lẻ
make test              # Harness tests
make security-scan     # Phát hiện secret trong code
make validate          # Schema validation (.kilo/ + .opencode/skills)
make garden            # Drift detection (.kilo <-> .agents / .opencode / .gemini)

# Integration tests (shared state)
python tools/test_integration.py

# No-skips test policy
python .github/scripts/check_skips.py tools/
```

## Scaffold & Deploy

Dùng `tools/deploy.py` để nhân bản harness này vào dự án mới hoặc dự án có sẵn.
Deploy chỉ mang theo **phần runtime cần để chạy harness** (agents/skills/commands/
hooks/config) — không mang theo công cụ dev của Solo-Code-CLI (`deploy.py`,
`garden.py`, `generate_harness.py`, `test_*.py`), tài liệu nội bộ (`SPEC.md`,
`CONTRIBUTING.md`...), CI workflows, hay bộ nhớ tích luỹ của chính repo này —
dự án đích nhận memory template rỗng để tự ghi quy ước riêng.

### Scaffold — tạo dự án mới

```bash
# Tạo dự án mới kèm full harness
python tools/deploy.py scaffold /path/to/new-project

# Tuỳ chỉnh tên và mô tả
python tools/deploy.py scaffold /path/to/new-project --name my-app --description "My app"

# Chỉ engine Kilo
python tools/deploy.py scaffold /path/to/new-project --engine kilo

```

Scaffold tạo thư mục, copy config engine (Kilo + OpenCode + Gemini, chỉ phần runtime), sinh `.gitignore` và `README.md`, chạy `git init`, và in hướng dẫn post-setup.

### Deploy — copy harness vào dự án có sẵn

```bash
# Copy harness vào dự án có sẵn
python tools/deploy.py deploy /path/to/existing-project

# Dry run — xem trước thay đổi mà không copy thật
python tools/deploy.py deploy . --dry-run
```

### Profile governance-only

Với dự án chỉ cần cổng quản trị — ví dụ repo tài chính–kế toán — full harness là
quá nhiều: 53 skill và ba bản mirror engine mà dự án không dùng. `--profile
governance-only` chỉ ship 19 file: cổng, checklist và closure import của chúng,
kèm `.harness.lock` liệt kê đúng số file đó.

```bash
python tools/deploy.py deploy /path/to/du-an-tai-chinh --profile governance-only
```

Cách bố trí này đúng khi `tier=client`: các wrapper `*_delegate.py` bị
`tier_gate` từ chối ở đó, nên hình dạng đúng là một cổng tối thiểu để agent và
CLI của nó gọi trực tiếp qua `tools/gov_gate.py`, không phải deploy full
framework. Cây đã deploy chạy được `gov_gate.py status`, `check-write`,
`verify --full` và `record-single-shot` mà không thiếu module; smoke test
`tools/test_deploy_governance_profile.py` chứng minh điều đó trên repo tạm sạch.

### Auto-detect

```bash
# Tự động scaffold nếu target chưa tồn tại, deploy nếu đã tồn tại
python tools/deploy.py /path/to/target
```

### Interactive mode

```bash
# Không đối số → mở wizard thiết lập tương tác
python tools/deploy.py
```

---

## Cấu trúc thư mục

| Thư mục | Mục đích |
|---|---|
| `.kilo/` | **Gốc sinh mã** — các engine được sinh tự động từ thư mục này. Kilo Code: agents (16), skills (53), commands (15, gồm `ship`), hooks, memory, instruction. Sửa ở đây trước tiên. Kilo runtime hooks vẫn nằm ở đây, nhưng repository nhắm tới OpenCode v2, không phải ứng dụng Kilo. |
| `.gemini/antigravity/` | Gemini/Antigravity: agents (16), skills (53), commands (14), knowledge (2). Auto-synced from `.kilo/` by `tools/generate_harness.py`; checked by `tools/garden.py`. |
| `.github/` | Script dùng chung: `security_scan.py`, `checklist.py`, `check_skips.py`, `eval_harness.py`, `boundary_audit.py` |
| `tools/` | Generator (`generate_harness.py`, `skills_engine.py`), validator, drift detector (`garden.py`), integration tests, `shared_state.py` (runtime dep của session hooks) |

> **Kho chính thức:** <https://github.com/solo-code-com/Solo-Code-Harness> (MIT). Version engine
> `4.3.1` đóng dấu ở `.harness.lock`, `agent.yaml`, `pyproject.toml`; SPEC giữ version tài liệu
> riêng (`SPEC.md`, hiện `4.4.0`) — hai trục, không phải drift.

## Provider model & pipeline 3 vai trò

Bốn provider được sinh vào `.opencode/opencode.json` — `deepseek`, `openrouter`, `commandcode` và
`silkcompute` — với **18 model id** (deepseek 2, openrouter 5, commandcode 5, silkcompute 6) khai trong
`tools/opencode_engine.py`. Catalog `opencode-go` (**95 id**) không được sinh vào repo: nó nằm trong config
global của OpenCode (`~/.config/opencode/opencode.json`). `commandcode` lấy base URL từ `.env`
(`COMMANDCODE_BASE_URL`) và dùng nguyên văn, nên không được cắt `/v1` hay `/provider/v1`; `deepseek`
dùng hằng số cố định `https://api.deepseek.com`; `openrouter` và `silkcompute` dùng hằng số công khai cố định.
`tools/check_model_catalog.py` đối chiếu id đã khai (trừ silkcompute) với `GET /models` (kèm `--probe`),
và resolve mọi role id `opencode-go/...` với `_PROVIDER_MODELS`. Id không bao giờ lấy từ trí nhớ.

Việc được định tuyến qua 3 vai trò, khai ở `.kilo/agents/solocode-orchestrator.md`:

| Vai trò | Engine | Ghi chú |
|---|---|---|
| **solocode-orchestrator** — chỉ định tuyến | agent trên `opencode-go/deepseek-v4.1-flash` | `edit: deny`; wrapper chạy không `--auto` để deny có hiệu lực |
| **DeepSeek V4.1 Flash** — code | OpenCode CLI (`tools/opencode_delegate.py`) hoặc arm API trực tiếp (`tools/model_api.py`) | one-shot: 2,3 s việc nhỏ, 22 s một file; 503 khi prompt trên ~38K token; `--sandbox wsl` chạy cùng brief trong fence namespace (8.5 s khi WSL ấm) |
| **OpenCode (DeepSeek)** — việc nhanh, rộng | OpenCode CLI (`tools/opencode_delegate.py`) | tra cứu nhanh, khảo sát toàn repo |

Quyết định kiến trúc, sản phẩm, bảo mật không được giao: worker không có lịch sử hội thoại.

**Kết quả worker là lời khai, không phải kết quả.** Trong các test có kiểm soát, mỗi worker đều
tạo ra ít nhất một lỗi mà bản tự thuật của nó không thấy — một kết luận sai vẫn ghi "Confident:
Yes", hai dương tính giả báo là "unsure about: nothing". Bằng chứng của họ đáng tin; tự đánh giá
thì không — nên điều phối viên tự chạy lại lệnh và các gate thật trước khi tin.

## Kỷ luật vận hành cốt lõi

- **Surgical Changes (Sửa đổi phẫu thuật)**: Chỉ chạm vào những gì yêu cầu đề cập. Giữ đúng quy ước hiện có; chỉ dọn dẹp các import/hàm mồ côi do chính thay đổi của bạn tạo ra.
- **Simplicity First (Ưu tiên tối giản)**: Viết lượng code ít nhất đáp ứng bài toán. Không tạo abstraction dùng một lần, không thêm cấu hình phỏng đoán, không bọc lỗi cho kịch bản bất khả thi.
- **Socratic Gate nâng cấp**: Với yêu cầu phức tạp hoặc mơ hồ, đưa ra 2-3 hướng tiếp cận kèm chi phí và trade-off ước tính để người dùng lựa chọn; giải tỏa sự mơ hồ thay vì đếm số câu hỏi.
- **Goal-Driven Execution (Thực thi hướng mục tiêu)**: Kế hoạch được chia thành các bước kiểm chứng tức thì `1. [Hành động] → verify: [lệnh kiểm tra]`, chốt lại bằng tiêu chí `Done when:` có thể quan sát được.
- **Anti-Hallucination (Chống ảo giác)**: Xác minh thư viện có thật trước khi dùng (A-1..A-6), cấm bịa signature API, luôn kiểm chứng bằng output lệnh thực tế.

## Fence (sandbox WSL)

Worker cần chạy vòng lặp có thể bị quây bằng `tools/wsl_sandbox.sh` (nối vào
`tools/model_api.py --sandbox wsl`): `/tmp` riêng dạng tmpfs, workspace bind ở `/tmp/work`, mỗi ổ
Windows phủ tmpfs riêng, `/home` + `/root` chỉ đọc. `/mnt/wsl*` cố ý để lộ — che nó là chết DNS.
Đường restricted-token bằng ACL Windows đã đo và loại: nó phá TLS (`SEC_E_NO_CREDENTIALS`), nên
worker gọi API không chạy trong đó được.

Fence giờ chọn được thay vì bắt buộc: `tools/opencode_delegate.py` nhận `--sandbox {auto,win,wsl}`
(mặc định `auto`). Ở chế độ `wsl`, worker chạy trong `tools/wsl_sandbox.sh` với HOME và các
thư mục XDG chuyển vào `.solocode/sandbox-home` trong workspace. Key đi qua `WSLENV`, và model
mặc định đổi từ `opencode-go/beam-free` sang `deepseek/deepseek-flash`, vì gói Go không xác
thực được trong WSL. Fence fail closed: thiếu mount hoặc chạy không có unshare thì thoát mã 69
thay vì chạy không quây. Đo trên máy này: 8,5 s khi WSL ấm / 16,7 s khi nguội cho brief
one-shot, 56,5 s cho task một file. State và output chỉ ghi trong workspace. Thứ vẫn không chạy
được trong fence: các binary Windows (`opencode.exe`, `kilo.exe`, `cmd.exe`). Interop mất khi
`/mnt/*` bị phủ, nên phải cài bản Linux trước (`npm i -g --prefix ~/.local @opencode/cli`,
đã kiểm v2.1.4).

Đã đo: hai lệnh trong fence hết 10,9 s (pytest 9.1.1, ruff 0.17.1), ghi ra ngoài workspace bị từ
chối, TLS 200. Chưa làm: fence docker (daemon chưa chạy) và chạy dsh trong WSL để dùng sandbox
bwrap (vô tác dụng trên Windows).

## DeepSeek Harness Port (Tầng A)

Port các mẫu kiến trúc từ nguồn tham khảo
[DeepSeek harness](docs/dsh-port-map.md) (226 npm package, MIT) dưới
dạng capability seam — Service Definition / Provider / Consumer — mà không kéo
theo Cordis hay TypeScript runtime.

| Module | Vai trò | Port từ |
|---|---|---|
| `tools/agent_scope.py` | Scoped tool registry (global + shadow theo agent + dispose) | `core/scope` |
| `tools/compaction.py` | Budget policy theo byte/ký tự | `compaction` |

Ghi chép quyết định: [`docs/dsh-port-plan.md`](docs/dsh-port-plan.md) (phạm vi),
[`docs/dsh-port-map.md`](docs/dsh-port-map.md) (bản đồ 49 nhóm package / 226 npm package + bài học
postmortem). Tầng B/C (chạy dsh SDK/runtime làm executor thứ ba) bị chặn:
binary đóng gói của runtime chỉ hỗ trợ Linux/macOS (Windows là non-goal), và
`deepseek-v4-pro` đã gọi được trực tiếp qua OpenCode CLI + opencode-go — không
cần đổi harness.

## Verification Gates

| Gate | Lệnh | Kiểm tra |
|---|---|---|
| Lint | `ruff check .` | Python code style |
| Schema | `make validate` | Frontmatter agent + skill trong `.kilo/` và `.opencode/skills` đã sinh |
| Drift | `make garden` | `.kilo` ↔ `.opencode` / `.gemini` / `.agents` (song song, có ngoại lệ command đã ghi) |
| Document truth | `make garden` | Số đếm, path trích dẫn, flag CLI, tuyên bố "chặn" và tên skill phải khớp thực tế — xem [SPEC.md §7.2.1](SPEC.md) |
| Harness Tests | `make test` | Generator + shared-state (`tools/test_*.py`) |
| Integration | `python tools/test_integration.py` | schema shared state |
| Security | `make security-scan` | Secret hardcode |
| Boundary | `python .github/scripts/boundary_audit.py .` | Không có file dự án lẫn vào thư mục harness |
| No-Skips | `python .github/scripts/check_skips.py tools/` | Skip/skipif không lý do |
| Stdlib-only | `make stdlib-only` | `tools/` và `.github/scripts/` không import gì ngoài standard library (SPEC mục 4) |
| Text hygiene | `make text-hygiene` | File nguồn kết thúc bằng newline, không có khoảng trắng cuối dòng, không có CRLF |
| Bypass claims | `make bypass-claims` | Tên `*_BYPASS` / `*_OVERRIDE` được ghi trong tài liệu phải được code đọc, không chỉ trong văn xuôi |
| Prose budget | `make prose` | Câu dài, dấu chấm phẩy và em dash không được tăng quá baseline đã ghi |
| Ruff pin | `make lint-pin` | Chạy đúng bản ruff mà commit hook pin, để make check và commit không nói khác nhau |
| Review receipt | `python tools/review_receipt.py verify` | Thay đổi đã stage vượt 5 file và 120 dòng cần receipt ghi sau /review; cổng này chặn, còn hook advisory bên trên chỉ đo |
| Benchmark routing | `python tools/run_routing_eval.py` | BÁO CÁO, không chặn: 26 ca đã rà soát chấm route(); exit 0 khi có lệch, --strict thì exit 1. Nhãn là hành vi mong muốn, không chép từ output hiện tại. |

## Slash Commands (Kilo + OpenCode)

| Lệnh | Chức năng |
|---|---|
| `/verify` | Chạy tất cả verification gates |
| `/plan` | Giao việc cho planner agent |
| `/decide` | Giao việc cho architect agent |
| `/ship` | Pre-launch checklist |
| `/commit` | Tạo conventional commit |
| `/debug` | Quy trình debug có hệ thống |

## Worker Gemini/Antigravity (GUI handoff)

CLI wrapper Antigravity đã bị loại bỏ. Antigravity IDE vẫn là kênh GUI handoff
khi cần người xác minh UI đã *render*: orchestrator ghi plan vào
`.gemini/antigravity/handoff/inbox/<slug>-plan.md`, bạn chuyển một dòng cho
Antigravity, rồi bắt đầu. Không cần dòng lệnh nào để nói chuyện với nó.
Chi tiết: `.gemini/antigravity/handoff/README.md`.

### Giao việc cho ai

Orchestrator tự đề xuất worker khi gặp việc phù hợp — bạn không cần nhớ là
chúng tồn tại. Hook session-start của Kilo và plugin harness của OpenCode
hiển thị trạng thái harness ở đầu phiên.

| Dạng công việc | Giao cho | Lý do |
|---|---|---|
| Đọc >5 file rồi tóm tắt/so sánh/rà soát | **OpenCode CLI** (subagent `explore` cho bề rộng) | Ngữ cảnh lớn qua worker headless |
| Khảo sát toàn repo — "chỗ nào khác dùng X?" | **OpenCode CLI** | Route `survey` nay trỏ `cli:opencode` |
| Review độc lập một thiết kế hoặc diff | **Vòng thủ công** — `review_pack.py --single-shot` | Model khác đọc; không CLI nào điều khiển Gemini |
| Kiểm chứng UI, chụp màn hình, quay video | **Antigravity GUI handoff** | Chỉ IDE thấy được UI đã render |
| Sửa cơ học nhỏ, boilerplate, một test | **OpenCode CLI** | Headless — không tốn công bạn |
| Viết code có scope rõ ràng | **OpenCode CLI** (hẹp) / **Kilo CLI** (hàng loạt, dự phòng) | Cả hai đều cần fence bằng văn bản |
| Quyết định kiến trúc / sản phẩm / bảo mật | **Không giao** | Phán đoán không ủy quyền được |
| Việc cần lịch sử hội thoại của phiên | **Không giao** | Worker đều mù ngữ cảnh |

OpenCode CLI và Kilo CLI đều chạy headless nên orchestrator ủy quyền trực tiếp.
OpenCode CLI là executor (chiều sâu suy luận + cache tracking); Kilo CLI là dự
phòng đã đo được khi làn OpenCode treo. Làn Antigravity CLI đã bị gỡ ngày
2026-12-03, nên IDE **chỉ còn** cho việc UI đã render, và review độc lập là vòng
`--single-shot` thủ công. Routing này **không ép cứng được** — không hook nào
chặn việc đọc nhiều file trực tiếp — nên nó là chính sách + nhắc nhở ở session
start, không phải gate.

**Mọi kết quả từ mọi worker đều được kiểm chứng.** Trong các bài test có
kiểm soát, mỗi bên đều trả về ít nhất một lỗi mà chính bản tóm tắt của nó
không hề lộ ra — một phát hiện sai bị đánh dấu "Confident: Yes", và hai
false positive kèm câu "không có gì không chắc". Bằng chứng nó đưa ra thì
đáng tin; phần nó tự đánh giá thì không.

## MCP Servers

| Server | Trạng thái | Chức năng |
|---|---|---|
| `sequential-thinking` | Đã khai | Suy luận chuỗi cho bài toán phức tạp |
| `memory` | Đã khai | Bộ nhớ knowledge-graph bền vững giữa các phiên |
| `context7` | Đã khai | Tra cứu tài liệu thư viện trực tiếp |
| `playwright` | Đã khai | Browser E2E testing (cần `npx playwright install chromium`) |

## License / Giấy phép

MIT — see [`LICENSE`](LICENSE). / MIT — xem file [`LICENSE`](LICENSE).
