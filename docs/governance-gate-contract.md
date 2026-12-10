# Governance Gate Contract

`tools/gov_gate.py` is one surface over the gates this harness already has. It adds
no new policy: every decision comes from an existing module, imported or invoked
here and nowhere duplicated.

## Output envelope

Every subcommand accepts `--json` and then prints exactly these five keys on stdout,
and nothing else:

```json
{
  "ok": false,
  "code": 4,
  "gate": "check-write",
  "summary": "1 control path(s) changed",
  "details": { "violations": ["tools/guard_hook.py"] }
}
```

| Key | Rule |
|---|---|
| `ok` | `true` if and only if `code == 0` |
| `code` | the process exit code, so a shell caller and a JSON caller agree |
| `gate` | the subcommand name |
| `summary` | one line, already fit for a terminal |
| `details` | the gate's evidence; shape depends on the gate |

Diagnostics go to stderr. Without `--json` the tool prints `[gate] summary`.

## Exit codes (fail-closed)

| Code | Meaning |
|---|---|
| 0 | pass |
| 1 | operational failure: unreadable input, a missing file, a tool that could not run |
| 2 | invalid input: bad arguments, mutually exclusive flags, a required option missing |
| 3 | reviewer answer unusable: verdict rejected, or no finding block |
| 4 | blocked by a gate: control path, protected path, client tier, executor-mode, missing receipt; a tripped circuit breaker (repeated identical task failures) also reports 4 so it is never confused with 5 (indeterminate) |
| 5 | the gate ran but the answer is indeterminate (for example a timeout) |

An unknown condition is never mapped to 0. A gate that cannot measure says so.

## Subcommands

### `check-write <paths...> [--root ROOT] [--json]`

Refuses a write before it happens, **in process, no subprocess**. Every path is
normalised first (`posixpath.normpath`, backslashes folded to `/`, an absolute path
inside the root made relative). A path that still escapes the root is refused
outright. Then the first blocking rule wins, in this order:

1. a path escaping the repository root -> `details.escaped`
2. a control path (`tools/control_paths.py` `CONTROL_PATHS`) -> `details.violations`
3. a protected or gate path (`tools/protected_state.py` `PROTECTED_PATHS` +
   `GATE_PATHS`, plus `.harness-tier`) -> `details.protected`. On Windows the
   comparison is case-insensitive, because the filesystem is.
4. `guard_hook.executor_mode_enabled()` is true -> `details.executor_mode`

Only when none fires does it return 0.

**The data tier is reported, never a reason to refuse.** A `client` project is
exactly where this gate gets deployed; blocking every write there would make it
useless in the projects it exists for. Keeping client data from reaching an outside
provider is `tier_gate`'s and `free_delegate.tier_guard`'s job. `details.tier` is
carried on every result so a caller can see the context.

Note on rule 4: this repository sets `.solocode/executor-mode` to `on`, so
`check-write` refuses here **by design** - the orchestrator must delegate its writes
to a worker. A caller that genuinely needs to write sets the toggle off for that run.

```sh
python tools/gov_gate.py check-write tools/guard_hook.py --json   # exit 4
python tools/gov_gate.py check-write docs/notes.md --json
```

### `verify --affected | --full [--root ROOT] [--json]`

Runs the **real** `.github/scripts/checklist.py` as a subprocess with the right mode
flag, and maps its exit status: 0 -> 0, non-zero -> 4, timeout -> 5, could not start
-> 1. The last 4000 characters of its output ride in `details.output`.

Exactly one of the two flags is required; giving both or neither is exit 2.

```sh
python tools/gov_gate.py verify --affected --json
python tools/gov_gate.py verify --full --json
```

### `record-single-shot <answer_file> --reviewer NAME --model NAME [--root ROOT] [--json]`

Closes the manual review loop: `check_verdict` -> `extract_findings` -> `review_check`
-> `review_receipt.record_receipt`, stopping at the first failure.

`--reviewer` and `--model` are **required**. A receipt is evidence, so this tool does
not guess a label when one is missing: it exits 2 and writes nothing.

```sh
python tools/gov_gate.py record-single-shot answer.md \
    --reviewer gemini --model gemini-manual --json
```

### `status [--deep] [--root ROOT] [--json]`

Reports `tier`, `executor_mode`, a receipt summary and the staged file count. It never
decides anything, so it always exits 0.

The default is the fast path: it counts files under `.solocode/reviews/` (a directory
listing) because `review_receipt.verify()` shells out to git three times and measures
every tracked test file. `--deep` runs that real verdict and reports
`receipt.required`, `receipt.exit_code` and `receipt.tree_hash`.

```sh
python tools/gov_gate.py status --json
python tools/gov_gate.py status --deep --json
```

## Measured performance

Measured on this repository (Windows, Python 3.13):

| Measurement | Result | Budget |
|---|---|---|
| `check_write()` in process, 200 iterations | p50 0.50 ms, p95 0.55 ms | <= 30 ms |
| `control_paths.violations_in()`, 200 iterations | p50 0.0017 ms | - |
| one-time import of control_paths + tier_gate | 13.7 ms | - |
| cold `python tools/gov_gate.py status --json` | p50 165 ms | 120 ms (see below) |
| cold `python tools/gov_gate.py check-write <path> --json` | p50 130 ms | 120 ms (same interpreter floor) |
| bare `python -c pass` | p50 34.7 ms | - |

**The cold-CLI budget of 120 ms is not met on this machine, and the reason is the
interpreter, not this code.** A bare `python -c pass` already costs ~35 ms here, and
the import graph adds ~17 ms (`tools.guard_hook` pulls `guard_rules` at 11.7 ms). The
remainder is Windows process startup, which varies 34-100 ms run to run. The
in-process budget, which is what a caller who embeds this gate actually pays, is met
with two orders of magnitude to spare. Raising the cold figure to match reality was
rejected in favour of stating both numbers honestly.

## Non-goals

- No provider or network call. Nothing here talks to a model.
- No repository mutation, except the receipt file `record-single-shot` writes and its
  temporary finding block under `.solocode/`, deleted in a `finally`.
- No new policy. The control-path, protected-path, tier and executor rules live in
  their own modules; this file only orders them.
- No replacement for `.github/scripts/checklist.py`. `verify` runs it.
