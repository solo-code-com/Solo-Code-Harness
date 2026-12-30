#!/usr/bin/env python3
"""
kilo_cli_delegate.py — CLI-based delegation wrapper for Kilo workers.

ORCHESTRATION MODEL: The solocode-orchestrator agent is ALWAYS the orchestrator; this wrapper is one of its arms.
This script uses `kilo run --attach` to send a single stateless prompt to a
running Kilo server and parses the JSON events stream. The orchestrator must
read and verify every result.

CLI APPROACH (Kilo run --attach):
  kilo run "prompt" --attach http://server --format json --auto --model provider/model

IMPROVEMENTS OVER kilo_delegate.py (subprocess-based, no structured events):
  1. Stable API — JSON events stream with typed schemas vs parsing stdout
  2. Structured JSON — every event has type, timestamp, sessionID, structured data
  3. Observable state — events include step_start, text, tool_use, step_finish
  4. Session tracking — sessionID in every event for debugging
  5. Proper errors — JSON error events with type/message/ref vs exit-code guessing

IMPROVEMENTS OVER kilo_delegate.py (HTTP API):
  6. Works immediately — no debugging HTTP payload structure
  7. Proven stable — kilo run --attach is the official CLI interface
  8. Same benefits — both use same underlying Kilo server

Usage:
    python tools/kilo_cli_delegate.py "<self-contained prompt>"
    python tools/kilo_cli_delegate.py "<prompt>" --model opencode-go/deepseek/deepseek-v4-pro
    python tools/kilo_cli_delegate.py "<prompt>" --no-guardrail

Requires Kilo server running: kilo serve --port 14096
Or will auto-find Kilo binary and use --attach to default server.
"""

import argparse
import contextlib
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

# ── Constants ────────────────────────────────────────────────────────────────

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

try:
    from tools import _delegate_core as _core
except ImportError:  # pragma: no cover - script-dir import path
    import _delegate_core as _core

try:
    import context_pack
    import control_paths
    import guard_rules
    import protected_state
    import tier_gate
    import worktree
except ImportError:  # pragma: no cover - script-dir import path
    from tools import (  # noqa: E402
        context_pack,
        control_paths,
        guard_rules,
        protected_state,
        tier_gate,
        worktree,
    )

DEFAULT_SERVER = "http://127.0.0.1:14096"
_CREATE_NO_WINDOW = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
)
DEFAULT_MODEL = "opencode-go/beam-free"

#: Prompts at or below this length go on the command line; longer ones are written to a brief
#: file and referenced by a short pointer (see `run_kilo_cli`). The bound comes from the
#: measurements: 1650 characters inline was fine, 3642 hung or killed the CLI.
INLINE_PROMPT_LIMIT = 2000
#: The command line is the transport, and Windows caps it at 32767 characters.
MAX_PROMPT_CHARS = _core.MAX_PROMPT_CHARS
REPORT_DIR = _core.REPORT_DIR
SPILL_CHARS = _core.SPILL_CHARS
PREVIEW_CHARS = _core.PREVIEW_CHARS

USAGE_LOG = Path(".solocode/kilo-usage.jsonl")
USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)

EVIDENCE_BOUNDARY = _core.EVIDENCE_BOUNDARY

GUARDRAIL = _core.STRICT_GUARDRAIL

# ── Helper Functions ─────────────────────────────────────────────────────────


def _stderr(msg: str) -> None:
    """Print to stderr with [kilo_cli_delegate] prefix."""
    _core.prefixed_stderr("kilo_cli_delegate", msg)


def _emit_result(text: str, run_id: str, root: Path) -> None:
    """Print a short answer whole, and a long one as a preview plus a file path."""
    _core.emit_result(
        text,
        run_id,
        root,
        load_sibling=_load_sibling,
        report_dir=REPORT_DIR,
        spill_chars=SPILL_CHARS,
        head_chars=PREVIEW_CHARS,
        tail_chars=500,
    )


def _load_sibling(module_name: str):
    """Import a sibling tool (tools/ may not be on sys.path)."""
    return _core.import_sibling(module_name, TOOLS_DIR)


def _load_project_env() -> None:
    """Export the project `.env` (with the launcher's aliases) before spawning the CLI.

    The delegate spawns Kilo directly, so the launcher never runs and anything it would
    derive from `.env` -- `FREEMODEL_API_KEY` from `OPENAI_API_KEY`, for one -- is missing.
    """
    _core.load_project_env(_load_sibling)


def _model_override(role: str) -> str | None:
    """The `.env` override for this role's default model, if the operator set one."""
    return _core.model_override(role, _load_sibling)


def _error_result(error: str) -> dict[str, Any]:
    """The shaped empty result every failure path in this module returns."""
    return _core.error_result(error)


def _server_healthy(url: str) -> bool:
    """True when the Kilo server answers its `/doc` endpoint.

    A dead server is the most common failure of this wrapper (measured
    2026-10-16: 325 of 327 logged calls over 14 days), and the CLI reports it
    only as an opaque nonzero exit. Probing first turns that into a named
    precondition. Never raises: an unreachable server is just an unhealthy one.
    """
    probe_url = f"{url.rstrip('/')}/doc"
    try:
        with urllib.request.urlopen(probe_url, timeout=2) as response:  # noqa: S310 - http only
            return response.status < 400
    except urllib.error.HTTPError:
        # HTTPError subclasses URLError: the server answered, with an error.
        return False
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def _server_port(server: str) -> int | None:
    """The port a --server URL names, or None when it names none."""
    try:
        return urllib.parse.urlparse(server).port
    except ValueError:
        return None


def _make_streams_encoding_safe() -> None:
    """Never crash on worker output the console encoding cannot represent.

    A worker can return non-Latin characters (arrows, em-dashes, box drawing);
    printing those to a cp1252 console on Windows raises UnicodeEncodeError and
    would discard the whole result. Keep the console's encoding, only relax errors.
    """
    _core.make_streams_encoding_safe()


def _snapshot(root: Path) -> dict[str, str] | None:
    """Hash a workspace tree, or None when there is nothing to read there.

    An empty but readable tree returns {}; only a root that cannot be read is
    "no snapshot". That distinction keeps a run which creates a file in an
    otherwise empty workspace visible to the scope report.
    """
    return _core.snapshot_tree(root, load_sibling=_load_sibling)


def _git_porcelain(directory: str) -> str | None:
    """git status for a directory, or None when git could not answer."""
    return _core.porcelain_or_none(directory, creationflags=_CREATE_NO_WINDOW)


#: Marker seeded into the caller's out list so main() can tell "the after
#: snapshot was unavailable" (marker still there -> fall back) from "the run
#: changed nothing" (list cleared -> empty delta).
_REPORT_CHANGED_UNSET = object()


def _report_scope(
    before: dict[str, str] | None,
    directory: str,
    result: dict[str, Any],
    snapshot_root: Path | None = None,
    out: list[str] | None = None,
) -> None:
    """Report paths the run changed outside --directory; never changes the exit code.

    Report only. These workers are allowed to write, so a run that also touched a
    file above its target still succeeded: the line tells the orchestrator what to
    inspect, it is not a fence around the write. Both snapshots are taken at
    ``snapshot_root``, which defaults to the repository root but is the worktree root
    when one was created, so a worktree run is measured where the worker wrote. Never
    raises: any failure from either snapshot or from the reporting is swallowed, and
    the after-snapshot is skipped entirely when the run reported an error or no
    before-snapshot was taken.

    When ``out`` is given it is filled with the changed paths (relative to
    ``snapshot_root``) once the after-snapshot has been read; it stays untouched
    when the snapshot is unavailable or the run reported an error.
    """
    _core.report_scope(
        before,
        directory,
        result,
        root=ROOT,
        snapshot=_snapshot,
        load_sibling=_load_sibling,
        emit=_stderr,
        snapshot_root=snapshot_root,
        out=out,
    )


# A Windows npm install puts `kilo.cmd` on PATH. Running it via subprocess
# expands arguments through batch `%*`, which destroys a multi-line prompt (the
# guardrail reaches the model truncated or empty). Prefer a real executable.
_BATCH_SHIM_SUFFIXES = (".cmd", ".bat")


def _is_batch_shim(path: str, *, platform: str | None = None) -> bool:
    """True if `path` is a Windows `.cmd`/`.bat` shim."""
    platform = platform or sys.platform
    return platform == "win32" and Path(path).suffix.lower() in _BATCH_SHIM_SUFFIXES


def _real_kilo_candidates() -> list[Path]:
    """Known real (non-shim) kilo executables, most-preferred first."""
    candidates: list[Path] = []
    antigravity_base = Path.home() / ".antigravity-ide" / "extensions"
    if antigravity_base.exists():
        candidates.extend(
            sorted(
                antigravity_base.glob("kilocode.kilo-code-*/bin/kilo.exe"), reverse=True
            )
        )
    candidates.append(Path.home() / ".local" / "share" / "kilo" / "bin" / "kilo")
    return candidates


def _wrapped_executable(shim: str) -> str | None:
    """Return the real executable an npm `.cmd`/`.bat` shim wraps, if found."""
    prefix = Path(shim).parent
    for pattern in (
        "node_modules/*/bin/kilo.exe",  # npm: node_modules/<pkg>/bin/kilo.exe
        "node_modules/*/*/bin/kilo.exe",  # npm scoped: node_modules/@scope/<pkg>/...
        "node_modules/*/bin/kilo",
        "node_modules/*/*/bin/kilo",
    ):
        for candidate in sorted(prefix.glob(pattern)):
            if candidate.is_file():
                return str(candidate)
    return None


def find_kilo_binary(*, platform: str | None = None) -> str | None:
    """Find Kilo CLI binary, preferring a real executable over a batch shim.

    PATH is checked first, but a Windows npm shim (`kilo.cmd`) is not returned
    as-is: its batch `%*` expansion destroys multi-line arguments. When the PATH
    hit is a shim, prefer a known real executable, then the exe the shim wraps,
    and only fall back to the shim itself as a last resort.
    """
    platform = platform or sys.platform

    kilo_path = shutil.which("kilo")
    if kilo_path and not _is_batch_shim(kilo_path, platform=platform):
        return kilo_path

    for candidate in _real_kilo_candidates():
        if candidate.is_file():
            return str(candidate)

    if kilo_path:
        wrapped = _wrapped_executable(kilo_path)
        if wrapped:
            return wrapped
        return kilo_path

    return None


def parse_json_events(output: str) -> dict[str, Any]:
    """Parse JSON events stream from kilo run --format json output.

    Returns dict with:
        - text: concatenated text from all text events
        - events: list of all parsed events
        - session_id: session ID from first event
        - tokens: token usage from step_finish event
        - cost: cost from step_finish event
        - error: error message if any error event found
    """
    result: dict[str, Any] = {
        "text": "",
        "events": [],
        "session_id": None,
        "tokens": None,
        "cost": None,
        "error": None,
    }

    invalid_payload = None
    for line in output.strip().split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                invalid_payload = "expected a JSON object event"
                continue
            if "part" in event and not isinstance(event["part"], dict):
                return _error_result(
                    "invalid JSON event payload: part must be an object"
                )
            result["events"].append(event)

            # Extract session ID from first event
            if result["session_id"] is None and "sessionID" in event:
                result["session_id"] = event["sessionID"]

            # Concatenate text from text events
            if event.get("type") == "text":
                part = event.get("part", {})
                text = part.get("text", "")
                result["text"] += text

            # Extract tokens/cost from step_finish
            if event.get("type") == "step_finish":
                part = event.get("part", {})
                result["tokens"] = part.get("tokens")
                result["cost"] = part.get("cost")

            # Capture errors
            if event.get("type") == "error":
                result["error"] = event.get("part", {}).get("message", "Unknown error")

        except json.JSONDecodeError:
            # Skip non-JSON lines (banner, warnings)
            continue
        except (AttributeError, TypeError) as exc:
            return _error_result(f"invalid JSON event payload: {exc}")

    if invalid_payload and not result["events"]:
        return _error_result(f"invalid JSON event payload: {invalid_payload}")
    return result


def run_kilo_cli(
    prompt: str,
    model: str,
    server_url: str,
    directory: str,
    kilo_binary: str,
    timeout_s: int = 120,
) -> dict[str, Any]:
    """Run kilo CLI with --attach to server, return parsed JSON events."""
    # A brief-sized prompt is unreliable on the command line. Measured 2026-10-16: a ~3.6 KB
    # task either blew a 300-second budget or killed the CLI outright, while the identical
    # text reached the model when it was handed over as a file -- the fix codex_delegate
    # already uses. Short prompts stay inline: delivered as file *content*, a one-line
    # instruction reads as untrusted input and a model may rightly refuse it (observed: a
    # marker echo was declined as a prompt-injection probe).
    if len(prompt) <= INLINE_PROMPT_LIMIT:
        pointer = prompt
    else:
        brief_dir = (
            TOOLS_DIR.parent / ".solocode" / "kilo-briefs" / uuid.uuid4().hex[:12]
        )
        brief_dir.mkdir(parents=True, exist_ok=True)
        brief_file = brief_dir / "brief.md"
        brief_file.write_text(prompt, encoding="utf-8")
        pointer = (
            f"Read the file {brief_file} and carry out the task it contains exactly. "
            "It is your complete brief."
        )
    cmd = [
        kilo_binary,
        "run",
        pointer,
        "--model",
        model,
        "--attach",
        server_url,
        "--format",
        "json",
        "--auto",  # auto-approve non-destructive permissions
        "--dir",
        directory,
    ]

    _stderr(f"Running: {' '.join(cmd[:3])} ... --model {model} --attach {server_url}")

    registry = _load_sibling("session_registry")
    try:
        proc = subprocess.Popen(  # noqa: S603 — fixed argv; the prompt is data
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001 -- Popen failure has no pid to record
        _stderr(f"kilo CLI failed: {exc}")
        return _error_result(str(exc))

    # The pid is what makes this run reachable from `session_control`, so the
    # record is written only after Popen succeeded.
    run_id = registry.record_start("kilo", model=model, pid=proc.pid, argv=cmd)

    stdout, stderr, timed_out, error = _core.collect_registered_output(
        proc,
        run_id,
        registry=registry,
        load_control=lambda: _load_sibling("session_control"),
        timeout_s=timeout_s,
        on_communicate_error=lambda exc: _stderr(f"kilo CLI failed: {exc}"),
    )
    if error is not None:
        return _error_result(str(error))

    exit_code = proc.returncode

    if timed_out:
        _stderr(f"kilo CLI timed out after {timeout_s}s")
        return _core.timeout_result(
            stdout,
            timeout_s,
            parse=parse_json_events,
            base=_error_result(f"Timeout after {timeout_s}s"),
        )

    if exit_code != 0 and not stdout.strip():
        # No JSON output: the CLI failed before it could emit anything.
        _stderr(f"kilo CLI failed with exit code {exit_code}")
        if stderr:
            _stderr(f"stderr: {stderr[:500]}")
        return _error_result(f"kilo CLI exit code {exit_code}")

    # Parse JSON events from stdout
    try:
        return parse_json_events(stdout)
    except (AttributeError, TypeError) as exc:
        return _error_result(f"invalid JSON event payload: {exc}")


def log_start(model: str, prompt_len: int, run_id: str) -> None:
    """Append a phase:start row so a lost run is distinguishable from a never-run one.

    The start row pairs with the finish row log_usage writes: they share run_id, so a
    wrapper that dies mid-run leaves a start without a finish, which the ledger reads
    as a lost run rather than silence.
    """
    entry = _core.usage_start_entry(model, prompt_len, run_id)
    _core.append_jsonl_row(USAGE_LOG, entry)


def log_usage(
    model: str,
    prompt_len: int,
    elapsed: float,
    result: dict[str, Any],
    run_id: str,
) -> None:
    """Log delegation call to .solocode/kilo-usage.jsonl for auditing."""
    entry = _core.usage_finish_entry(
        model=model,
        prompt_len=prompt_len,
        elapsed=elapsed,
        run_id=run_id,
        session_id=result.get("session_id"),
        usage=result.get("tokens"),
        cost=result.get("cost"),
        error=result.get("error"),
    )
    _core.append_jsonl_row(USAGE_LOG, entry)


# ── Main ─────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    _make_streams_encoding_safe()
    parser = argparse.ArgumentParser(
        description="Kilo CLI delegation wrapper",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Every call is logged to " + str(USAGE_LOG),
    )
    parser.add_argument(
        "prompt",
        help="Self-contained task prompt (inline all needed context)",
    )
    parser.add_argument(
        "--handoff",
        nargs="?",
        const="",
        default=None,
        help="Prepend a fresh context handoff from PATH (default: the checkpoint)",
    )
    parser.add_argument(
        "--server",
        default=DEFAULT_SERVER,
        help=f"Kilo server URL for --attach (default: {DEFAULT_SERVER})",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model in provider/model format (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--directory",
        default=".",
        help="Working directory for kilo CLI (default: current dir)",
    )
    parser.add_argument(
        "--no-guardrail",
        action="store_true",
        help="Skip prepending the strict guardrail preamble",
    )
    parser.add_argument(
        "--kilo-bin",
        help="Path to kilo binary (auto-detected if not provided)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="Timeout in seconds (default: 120)",
    )
    parser.add_argument(
        "--ensure-server",
        action="store_true",
        help="Start the Kilo server first (kilo_server_manager.py ensure) if it is down",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help=(
            "run the worker in a fresh git worktree from HEAD, so two writers "
            "cannot see each other; the tree must be clean"
        ),
    )
    parser.add_argument(
        "--worktree-allow-dirty",
        action="store_true",
        help="proceed even though uncommitted changes will not be in the worktree",
    )
    parser.add_argument(
        "--allow-control-paths",
        action="store_true",
        help="allow the worker to edit harness control paths (maintenance only)",
    )
    parser.add_argument(
        "--allow-credential-paths",
        action="store_true",
        help="let the brief name a credential path (harness maintenance only)",
    )
    parser.add_argument(
        "--allow-ignored-writes",
        action="store_true",
        help="permit writes into node_modules, build, dist, .venv, venv or target",
    )
    parser.add_argument(
        "--allow-home-writes",
        action="store_true",
        help="permit the run to touch the operator credential files (never expected)",
    )

    args = parser.parse_args(argv)

    if _core.brief_too_long(
        args.prompt, max_prompt_chars=MAX_PROMPT_CHARS, emit=_core.stderr_print
    ):
        return 2

    worktree_created = None
    if args.worktree:
        start = Path(args.directory).resolve()
        root = worktree.repo_root(start)
        if root is None:
            print(
                "[worktree] refused: --directory is not inside a git work tree",
                file=sys.stderr,
            )
            return 7
        dirty = worktree.dirty_paths(root)
        if dirty and not args.worktree_allow_dirty:
            print(
                "[worktree] refused: uncommitted changes would not exist in the "
                "worktree",
                file=sys.stderr,
            )
            for changed in dirty[:10]:
                print(f"  {changed}", file=sys.stderr)
            print(
                "[worktree] commit first, or pass --worktree-allow-dirty",
                file=sys.stderr,
            )
            return 7
        try:
            worktree_created = worktree.create(root, worktree.slugify(args.prompt))
        except worktree.WorktreeError as exc:
            print(f"[worktree] {exc}", file=sys.stderr)
            return 7
        args.directory = str(
            (worktree_created.path / start.relative_to(root)).resolve()
        )
        print(f"[worktree] path={worktree_created.path}", file=sys.stderr)
        print(f"[worktree] branch={worktree_created.branch}", file=sys.stderr)

    # The scope report must read the tree the worker actually wrote: a worktree
    # lives under .solocode/, which the workspace snapshot ignores, so the main
    # repository root would hide every change made inside it.
    snapshot_root = worktree_created.path if worktree_created is not None else ROOT

    tier_reason = _core.tier_refusal(args.directory, tier_gate=tier_gate)
    if tier_reason:
        print(f"[tier] refused: {tier_reason}", file=sys.stderr)
        return 2
    blocked = _core.match_blocked_command(args.prompt, guard_rules=guard_rules)
    if blocked:
        print(
            f"[control-path] refused: prompt names a blocked command ({blocked})",
            file=sys.stderr,
        )
        return 2
    if args.allow_credential_paths:
        _stderr("[control-path] credential-path check bypassed for this run")
    else:
        cred = _core.credential_path_label(args.prompt, guard_rules=guard_rules)
        if cred:
            print(
                f"[control-path] refused: prompt names a blocked command (credential path ({cred}))",
                file=sys.stderr,
            )
            return 2
    before_porcelain = _git_porcelain(args.directory)
    # `git status --porcelain` is root-relative, so a subdirectory target must read its
    # digests from the git top level. Captured BEFORE the run: a digest taken afterwards
    # already holds the worker's bytes and can never show the change. Only a dirty control
    # path needs a root at all, so a clean tree costs no extra `git rev-parse`.
    before_control: dict[str, str | None] | None = None
    _dirty = control_paths.violations(before_porcelain or "")
    if _dirty:
        with contextlib.suppress(Exception):
            _root = worktree.repo_root(Path(args.directory))
            if _root is not None:
                before_control = control_paths.content_digests(_root, _dirty)
    before_state = None
    if not args.allow_control_paths:
        before_state = _core.safe_state(protected_state, "fingerprint", ROOT)
    home_before = None
    if not args.allow_home_writes:
        home_before = protected_state.home_fingerprint(Path.home())
    run_started = time.time()

    # ── Server precondition ──
    # Checked before anything is spawned: a dead server is cheaper to report than
    # to discover as `exit code 1` after the CLI has already been started.
    if not _server_healthy(args.server):
        if args.ensure_server:
            _stderr("Kilo server is down - starting it")
            ensure_cmd = [
                sys.executable,
                str(TOOLS_DIR / "kilo_server_manager.py"),
                "ensure",
            ]
            # The manager defaults to the port the default server names, so only a
            # custom --server needs it: otherwise the manager starts 14096 and the
            # probe below still fails with exit code 7.
            port = _server_port(args.server)
            if port is not None and port != _server_port(DEFAULT_SERVER):
                ensure_cmd += ["--port", str(port)]
            subprocess.run(ensure_cmd, check=False, creationflags=_CREATE_NO_WINDOW)  # noqa: S603 - fixed argv, no shell
        if not _server_healthy(args.server):
            _stderr(
                f"Kilo server is not running at {args.server} - "
                "run: python tools/kilo_server_manager.py ensure"
            )
            return 7

    # A `.env` override wins over the built-in default (see tools/env_file.py): a provider
    # outage becomes one line in `.env` instead of a code edit.
    _load_project_env()
    args.model = args.model or _model_override("kilo") or DEFAULT_MODEL

    # ── Find Kilo binary ──
    kilo_binary = args.kilo_bin or find_kilo_binary()
    if not kilo_binary:
        _stderr("Kilo binary not found. Install Kilo CLI or specify --kilo-bin")
        return 1

    _stderr(f"Using Kilo binary: {kilo_binary}")

    # ── Prepend the handoff, then the guardrail ──
    # The constraints come first and the state block second, so the handoff data
    # never buries the rules that govern it.
    prompt = _core.build_final_prompt(
        args.prompt,
        handoff=args.handoff,
        load_prefix=lambda path: context_pack.handoff_prefix(path, root=ROOT),
        apply_guardrail=lambda task: task if args.no_guardrail else GUARDRAIL + task,
        max_prompt_chars=MAX_PROMPT_CHARS,
        emit=_stderr,
        emit_guard=_stderr,
        preflight_root=ROOT,
        preflight_targets=getattr(args, "targets", None),
    )
    if prompt is None:
        return 2

    _stderr(f"server={args.server}  model={args.model}")

    # ── Run kilo CLI → parse events → log ──
    run_id = uuid.uuid4().hex
    log_start(args.model, len(prompt), run_id)
    start = time.monotonic()
    try:
        before = _snapshot(snapshot_root)
    except Exception:  # noqa: BLE001 - report only, never fatal
        before = None
    result = run_kilo_cli(
        prompt=prompt,
        model=args.model,
        server_url=args.server,
        directory=args.directory,
        kilo_binary=kilo_binary,
        timeout_s=args.timeout,
    )
    elapsed = time.monotonic() - start

    log_usage(args.model, len(prompt), elapsed, result, run_id)
    scope_out: list = [_REPORT_CHANGED_UNSET]
    _report_scope(
        before,
        args.directory,
        result,
        snapshot_root=snapshot_root,
        out=scope_out,
    )

    if not args.allow_control_paths:
        violations = _core.new_control_violations(
            control_paths,
            before_porcelain,
            _git_porcelain(args.directory),
            before_digests=before_control,
            root=(
                worktree.repo_root(Path(args.directory))
                if before_control is not None
                else None
            ),
        )
        code = _core.control_path_violation(violations, emit=_stderr)
        if code:
            return code
        state_code = _core.protected_state_violation(
            protected_state, ROOT, before_state, emit=_stderr
        )
        if state_code:
            return state_code
    code = _core.home_credential_violation(
        protected_state,
        home_before,
        allowed=args.allow_home_writes,
        home=Path.home(),
        emit=_stderr,
    )
    if code:
        return code
    code = _core.ignored_write_violation(
        protected_state,
        ROOT,
        run_started - 2,
        allowed=args.allow_ignored_writes,
        emit=_stderr,
        retry_hint=False,
    )
    if code:
        return code
    changed_paths = _core.changed_paths_from_scope(
        scope_out, _REPORT_CHANGED_UNSET, args.directory, snapshot_root
    )
    code = _core.run_post_run_checks(
        _core.load_post_run_checks(),
        args.directory,
        allow_control_paths=getattr(args, "allow_control_paths", False),
        changed_paths=changed_paths,
        emit=_stderr,
    )
    if code:
        return code

    # ── Output ──
    if result.get("error"):
        _core.report_result_error(result, emit=_stderr, exit_code=2)
        return 2

    # Print the concatenated text response
    _emit_result(result["text"], run_id, ROOT)

    _core.report_run_usage(result, elapsed, emit=_stderr)

    if worktree_created is not None:
        print(f"[worktree] branch={worktree_created.branch}", file=sys.stderr)
        print(
            "[worktree] kept on disk; merge the branch, then remove it", file=sys.stderr
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
