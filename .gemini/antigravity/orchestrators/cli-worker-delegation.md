---
description: CLI Worker Delegation — primary Antigravity session dispatches tasks to OpenCode/Kilo (DeepSeek V4.1 Flash) or Antigravity CLI
mode: orchestrator
---

# CLI Worker Delegation Orchestrator

When the user opens a primary session in Antigravity, it coordinates planning, self-contained briefs, directory locks, and verification gates. When running as a headless worker via `tools/antigravity_delegate.py`, do not recursively delegate back (`SOLOCODE_DELEGATE_DEPTH` enforces the depth cap).

## Phase 1: Task Decomposition & Briefing
**Orchestrator**: Antigravity
**Action**:
1. Identify the files to be touched.
2. Formulate a self-contained brief containing exact target paths, acceptance criteria, and forbidden edits.
3. Lock the target directory via `tools/shared_state.py` if performing multi-agent or concurrent writes.

## Phase 2: Worker Dispatch
**Workers**:
- **DeepSeek V4.1 Flash (OpenCode / Kilo / Model API)** for coding, mechanical edits, or test writing:
  ```bash
  # Headless OpenCode execution
  python tools/opencode_delegate.py "<brief>" --model opencode-go/deepseek-v4.1-flash

  # Kilo fallback
  python tools/kilo_cli_delegate.py "<brief>" --model opencode-go/deepseek-v4.1-flash

  # Targeted one-shot generation
  python tools/model_api.py "<brief>" --model opencode-go/deepseek-v4.1-flash
  ```
- **Antigravity CLI (`agy.exe`)** for surveys and independent reviews (model resolved from `tools/config/gemini-roles.json` / `SOLOCODE_MODEL_ANTIGRAVITY`):
  ```bash
  python tools/antigravity_delegate.py "<review brief>"
  ```

## Phase 3: Verification & Quality Gates
**Orchestrator**: Antigravity
**Action**:
1. Review `git diff` against the brief's permitted scope. Reject any unrequested refactoring.
2. Re-run all evidence commands reported by workers. Never trust self-reported confidence.
3. Execute standard repository gates:
   ```bash
   python tools/garden.py
   python tools/check_stdlib_only.py
   python .github/scripts/security_scan.py .
   ```

## Rules
- One clear responsibility per worker dispatch.
- Every worker is context-blind: inline all required specifications into the brief.
- The orchestrator retains final authority and commits the changes.
