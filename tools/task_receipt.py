#!/usr/bin/env python3
"""task_receipt.py — record and verify lightweight receipts for delegated agent runs.

Why this exists: A delegated agent (OpenCode, Codex, Antigravity) executes work
asynchronously or in a separate session. The orchestrator and human operator
need a concise, durable proof record of:
  1. What the task was (brief/prompt)
  2. Which worker & model executed it
  3. What scope was allowed vs what actually changed (git status, diffstat)
  4. What commands were executed and their verification outcomes
  5. The review status (VERIFIED, SCOPE_VIOLATION, FAILED, PENDING)

This enables review without forcing the operator to read thousands of lines
of raw execution transcripts.

Receipts live in `.solocode/task-receipts/<timestamp>-<run_id>.json`.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import subprocess  # noqa: S404 — fixed argv
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RECEIPT_DIR = ROOT / ".solocode" / "task-receipts"

#: Porcelain puts a one- or two-character status code before the path column.
_PORCELAIN_STATUS_CHARS = "MADRCU?!"

#: Porcelain spells a rename as `<old> -> <new>` in the path column.
_RENAME_ARROW = " -> "


def _git_diff_stat(root: Path = ROOT) -> str:
    """Capture git diff --stat of unstaged + staged changes."""
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(root), "diff", "HEAD", "--stat"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _git_status_porcelain(root: Path = ROOT) -> list[str]:
    """Capture list of modified/added files from git status."""
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(root), "status", "--porcelain"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def _normalize_rel_path(path: str) -> str:
    """The path as a repo-relative, slash-separated spelling.

    Folds the quirks porcelain emits: backslash separators on Windows,
    double quotes around a name holding a special character, and one or more
    leading `./` segments. `.` means the repo root rather than a file, so it
    comes back as an empty string.
    """
    candidate = path.replace("\\", "/")
    if len(candidate) > 1 and candidate[0] == '"' and candidate[-1] == '"':
        candidate = candidate[1:-1]
    while candidate.startswith("./"):
        candidate = candidate[2:]
    normalised = posixpath.normpath(candidate)
    return "" if normalised == "." else normalised


def _strip_status_prefix(entry: str) -> str:
    """The path column of a porcelain entry, or the entry itself when bare.

    Porcelain gives two status columns before the path: `M tools/a.py` holds one
    letter and a space, `MM tools/a.py` two letters, and `R  old -> new` one
    letter and two spaces. A bare path starts with neither shape, so it is
    returned untouched.
    """
    for width in (2, 1):
        if (
            len(entry) > width
            and entry[width].isspace()
            and all(char in _PORCELAIN_STATUS_CHARS for char in entry[:width])
        ):
            return entry[width:].lstrip()
    return entry


def _split_on_rename_arrow(column: str) -> list[str]:
    """The one or two path tokens in a porcelain path column.

    The arrow separates a rename's two names only OUTSIDE double quotes, so a
    quoted name holding the arrow sequence stays one token. Quoted names come
    back still quoted: `_normalize_rel_path` strips the quotes after the split,
    because unquoting first would put the arrow back into the text.
    """
    tokens: list[str] = []
    start = 0
    index = 0
    in_quote = False
    while index < len(column):
        char = column[index]
        if char == '"':
            in_quote = not in_quote
        elif not in_quote and column.startswith(_RENAME_ARROW, index):
            tokens.append(column[start:index])
            index += len(_RENAME_ARROW)
            start = index
            continue
        index += 1
    tokens.append(column[start:])
    return tokens


def _extract_porcelain_paths(entry: str) -> list[str]:
    """Normalised paths named by one entry, old then new for a rename.

    The entry may be a porcelain line (`M tools/a.py`, `?? tools/new.py`,
    `R  tools/old.py -> tools/new.py`) or a bare path, because callers pass
    `git status --porcelain` output and plain path lists alike.
    """
    paths: list[str] = []
    for token in _split_on_rename_arrow(_strip_status_prefix(entry)):
        normalised = _normalize_rel_path(token)
        if normalised:
            paths.append(normalised)
    return paths


def find_scope_violations(
    changed_files: list[str], allowed_files: list[str]
) -> list[str]:
    """Changed paths outside `allowed_files`, normalised and sorted.

    `changed_files` entries are porcelain lines or bare paths, and a rename
    names two files: leaving the old path counts as touching it.
    """
    allowed_set = {_normalize_rel_path(path) for path in allowed_files if path.strip()}
    violations: list[str] = []
    for entry in changed_files:
        for path in _extract_porcelain_paths(entry):
            if path and path not in allowed_set:
                violations.append(path)
    return sorted(set(violations))


def format_receipt_markdown(receipt: dict[str, Any]) -> str:
    """Format a structured task receipt into human-readable markdown."""
    status_icon = (
        "[PASS]"
        if receipt.get("status") == "VERIFIED"
        else f"[{receipt.get('status', 'PENDING')}]"
    )
    lines = [
        f"# Task Receipt: {receipt.get('run_id')} {status_icon}",
        f"- **Timestamp**: {receipt.get('created_at')}",
        f"- **Worker**: `{receipt.get('worker')}` (`{receipt.get('model')}`)",
        f"- **Scope**: `{receipt.get('allowed_directory') or 'unrestricted'}`",
        f"- **Status**: `{receipt.get('status')}`",
        "",
        "## 1. Task Brief",
        "```text",
        receipt.get("task", "").strip(),
        "```",
        "",
        "## 2. Changes Detected",
    ]
    scope_violations = receipt.get("scope_violations", [])
    if scope_violations:
        lines.append("### Scope Violations:")
        for item in scope_violations:
            lines.append(f"- `{item}`")
        lines.append("")

    changed_files = receipt.get("changed_files", [])
    if changed_files:
        lines.append("### Modified Paths:")
        for item in changed_files:
            lines.append(f"- `{item}`")
    else:
        lines.append("*(No workspace files modified)*")

    diffstat = receipt.get("diffstat", "")
    if diffstat:
        lines.extend(["", "### Diffstat:", "```text", diffstat, "```"])

    verifications = receipt.get("verifications", [])
    lines.extend(["", "## 3. Verifications"])
    if verifications:
        for v in verifications:
            v_status = (
                "PASS"
                if v.get("exit_code") == 0
                else f"FAIL (exit {v.get('exit_code')})"
            )
            lines.append(f"- `{v.get('command')}` -> **{v_status}**")
            if v.get("note"):
                lines.append(f"  Note: {v.get('note')}")
    else:
        lines.append("*(No automated verification recorded)*")

    rejected_attempts = receipt.get("rejected_attempts", [])
    if rejected_attempts:
        lines.extend(["", "## 4. Rejected Attempts"])
        for attempt in rejected_attempts:
            lines.append(f"- {attempt}")

    lines.append("")
    return "\n".join(lines)


def record_task_receipt(
    task: str,
    worker: str,
    model: str,
    *,
    run_id: str | None = None,
    allowed_directory: str | None = None,
    status: str = "PENDING",
    verifications: list[dict[str, Any]] | None = None,
    receipt_dir: Path | None = None,
    root: Path = ROOT,
    allowed_files: list[str] | None = None,
    rejected_attempts: list[str] | None = None,
) -> Path:
    """Create and persist a task receipt file.

    `receipt_dir=None` resolves `DEFAULT_RECEIPT_DIR` at call time. A default
    argument would bind the path at import, so a test that patches the module
    constant would still write into the real `.solocode/task-receipts/`.
    """
    receipt_dir = receipt_dir or DEFAULT_RECEIPT_DIR
    run_id = run_id or uuid.uuid4().hex[:12]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    receipt_dir.mkdir(parents=True, exist_ok=True)

    changed_files = _git_status_porcelain(root)
    diffstat = _git_diff_stat(root)

    data: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "task": task,
        "worker": worker,
        "model": model,
        "allowed_directory": allowed_directory,
        "status": status,
        "changed_files": changed_files,
        "diffstat": diffstat,
        "verifications": verifications or [],
    }

    if allowed_files is not None:
        data["allowed_files"] = sorted(
            {_normalize_rel_path(path) for path in allowed_files if path.strip()}
        )
        data["scope_violations"] = find_scope_violations(changed_files, allowed_files)
        if data["scope_violations"] and status in ("PENDING", "VERIFIED"):
            data["status"] = "SCOPE_VIOLATION"

    if rejected_attempts:
        data["rejected_attempts"] = [
            item.strip() for item in rejected_attempts if item.strip()
        ]

    filename = f"{timestamp}_{run_id}.json"
    target_path = receipt_dir / filename
    target_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    # Also emit a human-readable companion .md
    md_path = receipt_dir / f"{timestamp}_{run_id}.md"
    md_path.write_text(format_receipt_markdown(data), encoding="utf-8")

    return target_path


def list_receipts(receipt_dir: Path | None = None) -> list[dict[str, Any]]:
    """List all receipts sorted newest first.

    `receipt_dir=None` resolves `DEFAULT_RECEIPT_DIR` at call time, for the same
    reason as `record_task_receipt`: a bound default defeats a patched constant.
    """
    receipt_dir = receipt_dir or DEFAULT_RECEIPT_DIR
    if not receipt_dir.is_dir():
        return []
    receipts = []
    for file in sorted(receipt_dir.glob("*.json"), reverse=True):
        try:
            content = json.loads(file.read_text(encoding="utf-8"))
            content["_file"] = str(file)
            receipts.append(content)
        except (OSError, json.JSONDecodeError):
            continue
    return receipts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Task receipt recorder and viewer")
    sub = parser.add_subparsers(dest="command")

    record_cmd = sub.add_parser("record", help="Record a new task receipt")
    record_cmd.add_argument("--task", required=True, help="Task description or brief")
    record_cmd.add_argument(
        "--worker", required=True, help="Worker name (opencode, codex, gemini)"
    )
    record_cmd.add_argument("--model", required=True, help="Model ID used")
    record_cmd.add_argument("--scope", default=None, help="Allowed directory scope")
    record_cmd.add_argument(
        "--status",
        default="PENDING",
        choices=["PENDING", "VERIFIED", "FAILED", "SCOPE_VIOLATION"],
    )
    record_cmd.add_argument("--run-id", default=None, help="Explicit run ID")
    record_cmd.add_argument(
        "--allowed-file",
        action="append",
        default=None,
        dest="allowed_files",
        help="File the task may touch; may be repeated. Any other change is a scope violation",
    )
    record_cmd.add_argument(
        "--rejected",
        action="append",
        default=None,
        dest="rejected_attempts",
        help="Approach a reviewer already rejected; may be repeated",
    )

    sub.add_parser("list", help="List recorded receipts")

    show_cmd = sub.add_parser("show", help="Show receipt details")
    show_cmd.add_argument("run_id", help="Run ID or partial filename")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "record":
        path = record_task_receipt(
            task=args.task,
            worker=args.worker,
            model=args.model,
            allowed_directory=args.scope,
            status=args.status,
            run_id=args.run_id,
            allowed_files=args.allowed_files,
            rejected_attempts=args.rejected_attempts,
        )
        print(f"Receipt recorded: {path}")
        return 0

    if args.command == "list":
        receipts = list_receipts()
        if not receipts:
            print("No task receipts found.")
            return 0
        for r in receipts:
            print(
                f"[{r.get('status', 'UNKNOWN')}] {r.get('run_id')} ({r.get('created_at')}) worker={r.get('worker')} files={len(r.get('changed_files', []))}"
            )
        return 0

    if args.command == "show":
        for r in list_receipts():
            if args.run_id in r.get("run_id", "") or args.run_id in r.get("_file", ""):
                print(format_receipt_markdown(r))
                return 0
        print(f"Receipt matching '{args.run_id}' not found.", file=sys.stderr)
        return 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
