#!/usr/bin/env python3
"""
Hook Runner - the five always-run gates, run concurrently
=========================================================
`.pre-commit-config.yaml` declares its local gates, and pre-commit runs them one
after another, so the wait is their sum. This runner executes the five gates
that run on every commit in one pre-commit entry, in parallel, and prints a
report that is identical between runs.

This runner holds the five gates that run on every commit: garden-drift,
security-scan, review-advisory, review-receipt, prose-lint. validate-schemas
and eslint are separate pre-commit entries because their filters need the staged
filename list, which this runner does not receive when pre-commit calls it with
`pass_filenames: false`.

The file-writing hooks stay in pre-commit and must run first. trailing-
whitespace, end-of-file-fixer, `ruff --fix` and ruff-format live in their own
repos above the local block, and pre-commit runs `repos:` from top to bottom -
that order is the contract, not a preference. A scanner that reads a file while
`ruff --fix` is rewriting it reports drift that is not there, so those hooks are
deliberately absent here.

The runner snapshots `git status --porcelain --untracked-files=all` before and
after the gates and fails when the tree changed, so a gate that writes is caught
instead of silently corrupting what gets committed.

A missing gate script is a SKIP, not a failure: this file ships into target
projects, where a gate may legitimately not be present.

Usage:
    python tools/hook_runner.py                  # manual full run
    python tools/hook_runner.py --list
    python tools/hook_runner.py --only garden-drift
    python tools/hook_runner.py --jobs 2
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import subprocess  # noqa: S404 - fixed argv, no shell
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATE_TIMEOUT = 300


@dataclass(frozen=True)
class Gate:
    """One read-only gate: how to run it, and when it applies to a change."""

    id: str
    runner: Callable[[Sequence[str]], tuple[int, str]]
    files: re.Pattern[str] | None = None
    skip_reason: str | None = None


@dataclass(frozen=True)
class Outcome:
    """The measured result of one gate: status, readable detail, duration."""

    id: str
    status: str  # "PASS", "FAIL" or "SKIP"
    detail: str
    seconds: float


def _unused_runner(names: Sequence[str]) -> tuple[int, str]:
    """Placeholder for a gate that is already known to be a skip."""
    return 0, ""


def _command_gate(
    gate_id: str,
    script: str,
    args: Sequence[str] = (),
    files: re.Pattern[str] | None = None,
    root: Path = ROOT,
) -> Gate:
    """Build a gate that runs one python script, or skips when it is absent.

    The missing-script rule lives here alone, so every command gate skips for
    the same reason and none of them turns a deployed project into a failing
    one just because a tool was not shipped with it.
    """
    target = root / script
    if not target.is_file():
        return Gate(gate_id, _unused_runner, files, f"{script} not found")

    def runner(names: Sequence[str]) -> tuple[int, str]:
        proc = subprocess.run(  # noqa: S603 - list argv, no shell
            [sys.executable, str(target), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=root,
            timeout=GATE_TIMEOUT,
            check=False,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    return Gate(gate_id, runner, files)


def _review_receipt_gates(root: Path) -> list[Gate]:
    """The two review gates share one `verify --with-advisory` subprocess.

    Running `verify --advisory` and `verify` separately measured the same change
    set twice. One memoised subprocess reports both gates: the advisory gate keeps
    its always-PASS semantics and firing message, and the receipt gate reflects the
    real verify exit code. A missing script skips both with the usual reason.
    """
    script = "tools/review_receipt.py"
    target = root / script
    if not target.is_file():
        reason = f"{script} not found"
        return [
            Gate("review-advisory", _unused_runner, None, reason),
            Gate("review-receipt", _unused_runner, None, reason),
        ]

    cached: list[tuple[int, str, dict[str, object] | None, str]] = []
    lock = threading.Lock()

    def run_once() -> tuple[int, str, dict[str, object] | None, str]:
        """One shared run; the lock guarantees the second caller reuses it."""
        with lock:
            if cached:
                return cached[0]
            try:
                proc = subprocess.run(  # noqa: S603 - list argv, no shell
                    [sys.executable, str(target), "verify", "--with-advisory"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=root,
                    timeout=GATE_TIMEOUT,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                outcome = (-1, str(exc), None, str(exc))
                cached.append(outcome)
                return outcome
            output = (proc.stdout or "") + (proc.stderr or "")
            try:
                parsed = json.loads(proc.stdout or "")
            except ValueError as exc:
                error = f"cannot parse review_receipt --with-advisory output: {exc}"
                outcome = (proc.returncode, output, None, error)
            else:
                if isinstance(parsed, dict):
                    outcome = (proc.returncode, output, parsed, "")
                else:
                    error = "review_receipt --with-advisory output is not a JSON object"
                    outcome = (proc.returncode, output, None, error)
            cached.append(outcome)
            return outcome

    def advisory_runner(names: Sequence[str]) -> tuple[int, str]:
        _code, output, payload, error = run_once()
        if payload is None:
            return 1, error or output
        advisory = payload.get("advisory")
        if not isinstance(advisory, dict):
            return 1, "review_receipt --with-advisory payload has no advisory block"
        message = advisory.get("message")
        return 0, message if isinstance(message, str) else ""

    def receipt_runner(names: Sequence[str]) -> tuple[int, str]:
        code, output, payload, error = run_once()
        if payload is None:
            return 1, error or output
        verdict = payload.get("verify")
        if isinstance(verdict, dict):
            reason = verdict.get("reason")
            return code, reason if isinstance(reason, str) else ""
        return code, str(payload.get("error") or output)

    return [
        Gate("review-advisory", advisory_runner),
        Gate("review-receipt", receipt_runner),
    ]


def build_gates(root: Path = ROOT) -> list[Gate]:
    """The five gates that always run, in the order they are reported.

    `validate-schemas` and `eslint` are deliberately absent: their behaviour
    depends on whether the staged file list matches a filter, and a runner
    invoked with `pass_filenames: false` never sees that list. They keep their
    own pre-commit entries, with their original filters.
    """
    return [
        _command_gate("garden-drift", "tools/garden.py", root=root),
        _command_gate(
            "security-scan",
            ".github/scripts/security_scan.py",
            (".", "--strict"),
            root=root,
        ),
        *_review_receipt_gates(root),
        _command_gate("prose-lint", "tools/prose_lint.py", root=root),
    ]


def _run_one(gate: Gate, files: Sequence[str]) -> Outcome:
    """Run one gate and time it. A raise is a failure, never a crashed run."""
    started = time.monotonic()
    try:
        code, output = gate.runner(files)
    except Exception as exc:  # noqa: BLE001 - a broken gate must fail the run, not the runner
        return Outcome(gate.id, "FAIL", str(exc), time.monotonic() - started)
    status = "PASS" if code == 0 else "FAIL"
    return Outcome(gate.id, status, output, time.monotonic() - started)


def run_gates(gates: Sequence[Gate], files: Sequence[str], jobs: int) -> list[Outcome]:
    """Run the applicable gates concurrently; return them in gate order.

    An empty `files` means a manual run, so every filter passes. A gate whose
    filter matches nothing is a skip rather than a pass: nothing was checked.
    Outcomes are indexed by gate position, so completion order cannot reorder
    the report.
    """
    outcomes: list[Outcome | None] = [None] * len(gates)
    runnable: list[tuple[int, Gate]] = []
    for index, gate in enumerate(gates):
        if gate.skip_reason is not None:
            outcomes[index] = Outcome(gate.id, "SKIP", gate.skip_reason, 0.0)
            continue
        if (
            gate.files is not None
            and files
            and not any(gate.files.match(name) for name in files)
        ):
            outcomes[index] = Outcome(
                gate.id, "SKIP", "no matching file in this change", 0.0
            )
            continue
        runnable.append((index, gate))

    if runnable:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            pending = {
                pool.submit(_run_one, gate, files): index for index, gate in runnable
            }
            for future in concurrent.futures.as_completed(pending):
                outcomes[pending[future]] = future.result()

    return [outcome for outcome in outcomes if outcome is not None]


def _normalise(names: Sequence[str]) -> list[str]:
    """Normalise staged names to repo-relative posix paths.

    pre-commit already passes names relative to the repository root, so this
    only strips a leading `./` and the Windows separator. An entry that is
    absolute or climbs out of the root is dropped instead of matched: a gate
    must never be told about a file this repository does not own.
    """
    kept: list[str] = []
    for name in names:
        cleaned = name.replace("\\", "/")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        candidate = Path(cleaned)
        if (
            not cleaned
            or cleaned.startswith("/")
            or candidate.drive
            or candidate.is_absolute()
            or ".." in candidate.parts
        ):
            continue
        kept.append(cleaned)
    return kept


def _snapshot(root: Path = ROOT) -> str:
    """`git status --porcelain` for this tree, or "" when git cannot answer.

    A checkout installed without git must not break the runner: the snapshot is
    a safety net for gates that write, and an unreadable tree cannot be shown to
    have changed. Decoding is pinned to utf-8 with errors="replace": without it
    the locale codec decodes in subprocess's reader thread, a bad byte makes
    stdout None instead of raising, and the caller then crashes on a None
    snapshot.
    """
    try:
        proc = subprocess.run(  # noqa: S603 - list argv, no shell
            ["git", "status", "--porcelain", "--untracked-files=all"],  # noqa: S607 - resolved via PATH
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout or ""


def _changed_lines(before: str, after: str) -> list[str]:
    """Lines that differ between the two snapshots, sorted.

    Both directions count: a gate that deletes an entry changed the tree just as
    much as one that added it.
    """
    return sorted(set(before.splitlines()) ^ set(after.splitlines()))


def build_parser() -> argparse.ArgumentParser:
    """CLI parser for a manual run in addition to the pre-commit call."""
    parser = argparse.ArgumentParser(
        prog="hook_runner.py",
        description=(
            "Run the read-only pre-commit gates concurrently and report one line "
            "per gate. Filenames are the staged files pre-commit passes."
        ),
    )
    parser.add_argument("filenames", nargs="*", help="staged files from pre-commit")
    parser.add_argument(
        "--jobs",
        type=int,
        default=0,
        help="worker threads; 0 runs one worker per gate",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ID",
        help="run only this gate id (repeatable)",
    )
    parser.add_argument("--list", action="store_true", help="print the gate ids")
    return parser


def ensure_mirrors_if_stale(root: Path) -> int:
    """Materialise missing mirrors through generate_harness, if any are damaged.

    The import is local and the root is put on `sys.path` here because pre-commit runs
    this file as `python tools/hook_runner.py`: `sys.path[0]` is then `tools/`, and
    `tools` itself is not importable. Measured: without this, every commit failed with
    `ModuleNotFoundError: No module named 'tools'` before any gate ran.
    """
    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from tools import generate_harness

    return generate_harness.ensure_mirrors_if_stale(root)


def main(
    argv: list[str] | None = None,
    gates: Sequence[Gate] | None = None,
    root: Path | None = None,
    snapshot: Callable[[], str] | None = None,
) -> int:
    """CLI entry point. `gates`, `root` and `snapshot` exist so tests can fence."""
    args = build_parser().parse_args(argv)
    base = ROOT if root is None else root
    catalog = list(build_gates(base) if gates is None else gates)

    if args.list:
        for gate in catalog:
            print(gate.id)
        return 0

    if args.only:
        wanted = set(args.only)
        known = {gate.id for gate in catalog}
        unknown = [name for name in args.only if name not in known]
        if unknown:
            for name in unknown:
                print(f"[FAIL] unknown gate id: {name}", file=sys.stderr)
            print(
                "known gate ids: " + ", ".join(gate.id for gate in catalog),
                file=sys.stderr,
            )
            return 2
        selected = [gate for gate in catalog if gate.id in wanted]
    else:
        selected = catalog

    files = _normalise(args.filenames)
    take_snapshot = snapshot if snapshot is not None else lambda: _snapshot(base)
    workers = args.jobs if args.jobs > 0 else max(1, len(selected))

    ensure_mirrors_if_stale(base)
    before = take_snapshot()
    print(f"[hook_runner] {len(selected)} gate(s), {workers} job(s)")
    started = time.monotonic()
    outcomes = run_gates(selected, files, workers)
    elapsed = time.monotonic() - started

    for outcome in outcomes:
        print(f"  {outcome.status:<5} {outcome.id:<24} {outcome.seconds:.1f}s")
        if outcome.status != "FAIL":
            continue
        for line in outcome.detail.rstrip("\n").splitlines()[-40:]:
            print(f"    {line}")

    changed = _changed_lines(before, take_snapshot())
    if changed:
        print("[FAIL] a gate modified the tree; the diff is:")
        for line in changed:
            print(line)

    passed = sum(1 for outcome in outcomes if outcome.status == "PASS")
    skipped = sum(1 for outcome in outcomes if outcome.status == "SKIP")
    failed = sum(1 for outcome in outcomes if outcome.status == "FAIL")
    print(
        f"[hook_runner] {passed} passed, {skipped} skipped, {failed} failed "
        f"in {elapsed:.1f}s"
    )
    return 0 if not failed and not changed else 1


if __name__ == "__main__":
    raise SystemExit(main())
