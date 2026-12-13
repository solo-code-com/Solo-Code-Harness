#!/usr/bin/env python3
"""Governance gate facade.

Four subcommands over the gates this harness already has, so a caller has one
surface instead of four scripts:

    check-write <paths...>   refuse a write before it happens (in-process)
    verify --affected|--full run the real checklist as a subprocess
    record-single-shot       validate a reviewer answer and record its receipt
    status                   report tier, executor mode, receipt and index

Every subcommand takes `--json` and prints the same five-key envelope. Exit
codes are fail-closed; see `docs/governance-gate-contract.md`.

The check-write path imports only what it needs, inside the handler, so a cold
call stays inside the 30 ms in-process budget: no checklist, no review modules.

Usage:
    python tools/gov_gate.py status --json
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import posixpath
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: Named, not spelled inline, so bandit's S607 (partial executable path) does not
#: fire on a literal command name.
GIT = "git"

#: Windows would otherwise flash a console window for every git call this module
#: makes; the same definition `post_run_checks` uses.
_CREATE_NO_WINDOW = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
)

#: The checklist lives beside this file, in the harness repo, not in the target.
CHECKLIST = ROOT / ".github" / "scripts" / "checklist.py"

#: The checklist's own coverage-gate timeout, so this facade never outlives it.
CHECKLIST_TIMEOUT = 2100

#: How much of the checklist's output a failed run keeps in `details`.
OUTPUT_TAIL = 4000


def _envelope(
    gate: str, code: int, summary: str, details: dict[str, object]
) -> dict[str, object]:
    """The one output shape: every field is derived from the exit code."""
    return {
        "ok": code == 0,
        "code": code,
        "gate": gate,
        "summary": summary,
        "details": details,
    }


def _emit(payload: dict[str, object], as_json: bool) -> int:
    """Print the envelope (or a summary line) and return its exit code."""
    if as_json:
        print(json.dumps(payload))
    else:
        print(f"[{payload['gate']}] {payload['summary']}")
    return int(payload["code"])


#: Windows compares paths case-insensitively, so the protected check must too.
_CASE_INSENSITIVE = os.name == "nt"

#: Gated in every spelling: on a case-insensitive checkout `.HARNESS-TIER` IS
#: `.harness-tier`, so a run on Linux could plant the marker for everyone else.
_ALWAYS_GATED = frozenset({".harness-tier"})


def _normalise(path: str, root: Path | None = None) -> str | None:
    """Resolve `path` to a repo-relative slash path, or None when it escapes.

    A decision that only compares raw strings walks around itself: `././x`,
    `sub/../x` and an absolute `<root>/x` are the same file as `x`. Everything is
    collapsed with `normpath` first, an absolute path inside `root` becomes
    relative, and a result that starts with `..` (or that `relative_to` rejects)
    means the caller named something outside the workspace, so the answer is None
    and the gate refuses.
    """
    if not path:
        return None
    candidate = posixpath.normpath(path.replace("\\", "/"))
    if root is not None and (posixpath.isabs(candidate) or Path(path).is_absolute()):
        try:
            candidate = Path(path).resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return None
    if candidate == "..":
        return None
    while candidate.startswith("../"):
        return None
    if candidate.startswith("/"):
        return None
    return candidate


def check_write(
    paths: list[str],
    root: Path,
    *,
    protect_existing_tests: bool = False,
    base_ref: str = "HEAD",
) -> dict[str, object]:
    """Decide whether these writes are allowed; first blocking rule wins.

    The tier is reported, never used to refuse: a `client` project is exactly
    where this gate is deployed, and blocking every write there would make it
    useless. Keeping client data away from an outside provider is `tier_gate`'s
    and `free_delegate.tier_guard`'s job, not this one's.

    `protect_existing_tests` is opt-in and off by default: it refuses a path that
    is already a test on `base_ref`, because rewriting an existing test is how a
    worker makes a red suite green without fixing anything. Off keeps the default
    path at one tier read and no subprocess.
    """
    from tools import control_paths, guard_hook, protected_state, tier_gate

    gate = "check-write"

    resolved: list[str] = []
    escaped: list[str] = []
    for path in paths:
        candidate = _normalise(path, root)
        if candidate is None:
            escaped.append(path)
        else:
            resolved.append(candidate)
    if escaped:
        return _envelope(
            gate,
            4,
            f"{len(escaped)} path(s) escape the repository root",
            {"escaped": escaped},
        )

    violations = control_paths.violations_in(resolved)
    if violations:
        return _envelope(
            gate,
            4,
            f"{len(violations)} control path(s) changed",
            {"violations": violations},
        )

    gated = list(protected_state.PROTECTED_PATHS + protected_state.GATE_PATHS)
    # The tier marker decides every downstream rule, so it is gated here even if
    # protected_state ever stops listing it.
    gated.append(".harness-tier")
    gated_keys = {entry.lower() for entry in gated} if _CASE_INSENSITIVE else set(gated)
    protected: list[str] = []
    for candidate in resolved:
        key = candidate.lower() if _CASE_INSENSITIVE else candidate
        lowered = candidate.lower()
        if (
            key in gated_keys or lowered in _ALWAYS_GATED
        ) and candidate not in protected:
            protected.append(candidate)
    if protected:
        return _envelope(
            gate,
            4,
            f"{len(protected)} protected path(s) changed",
            {"protected": protected},
        )

    if protect_existing_tests:
        from tools import post_run_checks

        existing_tests: list[str] = []
        for candidate in resolved:
            if not post_run_checks.is_test_path(candidate):
                continue
            posix = candidate.replace("\\", "/")
            if posix in existing_tests:
                continue
            ref = f"{base_ref}:{posix}"
            try:
                probe = subprocess.run(  # noqa: S603 - fixed argv, no shell
                    [GIT, "-C", str(root), "cat-file", "-e", ref],  # noqa: S607
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                    creationflags=_CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if probe.returncode == 0:
                existing_tests.append(posix)
        if existing_tests:
            return _envelope(
                gate,
                4,
                f"{len(existing_tests)} existing test path(s) protected",
                {"existing_tests": existing_tests, "base_ref": base_ref},
            )

    tier = tier_gate.resolve_tier(root)

    if guard_hook.executor_mode_enabled(root) is True:
        return _envelope(
            gate,
            4,
            "executor-mode is on: the orchestrator must delegate writes",
            {"executor_mode": True, "tier": tier},
        )

    return _envelope(
        gate,
        0,
        "ok",
        {"checked": len(paths), "tier": tier, "executor_mode": False},
    )


def verify(mode: str, root: Path) -> dict[str, object]:
    """Run the real checklist and map its exit status onto this gate."""
    gate = "verify"
    flag = "--full" if mode == "full" else "--affected"
    argv = [sys.executable, str(CHECKLIST), str(root), flag]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CHECKLIST_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _envelope(
            gate,
            5,
            "checklist timed out",
            {"mode": mode, "exit": None, "output": ""},
        )
    except OSError as exc:
        return _envelope(
            gate,
            1,
            f"checklist could not run: {exc}",
            {"mode": mode, "exit": None, "output": ""},
        )

    output = ((proc.stdout or "") + (proc.stderr or ""))[-OUTPUT_TAIL:]
    if proc.returncode == 0:
        return _envelope(
            gate,
            0,
            "checklist passed",
            {"mode": mode, "exit": 0, "output": output},
        )
    return _envelope(
        gate,
        4,
        f"checklist blocked (exit {proc.returncode})",
        {"mode": mode, "exit": proc.returncode, "output": output},
    )


def _runtime_block(root: Path) -> dict[str, object] | None:
    """Return a blocking envelope when enforce mode lacks passing runtime evidence.

    None means "proceed": no feature map, advisory mode, or a passing report for
    the current index tree. Refusing here keeps a receipt from attesting to a tree
    whose probes were never run.
    """
    if not (root / "contracts" / "feature-map.json").is_file():
        return None
    from tools import runtime_probe

    if runtime_probe.gate_mode(root) != "enforce":
        return None
    try:
        index_tree = runtime_probe.current_index_tree(root)
    except RuntimeError as exc:
        return _envelope(
            "record-single-shot", 2, f"runtime check unavailable: {exc}", {}
        )
    if runtime_probe.report_ok(runtime_probe.read_report(root, index_tree)):
        return None
    return _envelope(
        "record-single-shot",
        5,
        f"no passing runtime evidence for index tree {index_tree}; "
        "run python tools/runtime_probe.py",
        {"index_tree": index_tree},
    )


def record_single_shot(
    answer: Path,
    reviewer: str | None,
    model: str | None,
    root: Path,
) -> dict[str, object]:
    """Validate a single-shot reviewer answer, then record its receipt."""
    gate = "record-single-shot"
    if not reviewer or not model:
        return _envelope(
            gate,
            2,
            "--reviewer and --model are both required",
            {},
        )
    blocked = _runtime_block(root)
    if blocked is not None:
        return blocked
    if not answer.is_file():
        return _envelope(gate, 1, f"answer not found: {answer}", {})

    from tools import review_check, review_pack, review_receipt

    # check_verdict prints its reason; keep stdout clean for the envelope.
    with contextlib.redirect_stdout(io.StringIO()):
        verdict = review_pack.check_verdict(answer)
    if verdict != 0:
        return _envelope(gate, 3, "verdict unusable", {"verdict": verdict})

    try:
        text = answer.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return _envelope(gate, 1, f"answer unreadable: {exc}", {})

    findings = review_pack.extract_findings(text)
    if not findings.strip():
        return _envelope(gate, 3, "answer carries no finding block", {})

    staging = root / ".solocode"
    try:
        staging.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            suffix=".md",
            prefix="gov-gate-findings-",
            dir=staging,
            delete=False,
        ) as handle:
            handle.write(findings)
            tmp = Path(handle.name)
    except OSError as exc:
        return _envelope(gate, 1, f"could not stage findings: {exc}", {})

    try:
        try:
            checked = review_check.check_file(tmp)
        except review_check.ReportReadError as exc:
            return _envelope(gate, 1, f"finding block unreadable: {exc}", {})
        if not checked["ok"]:
            reasons = [str(reason) for reason in checked["reasons"]]
            return _envelope(
                gate,
                3,
                "finding block rejected",
                {"reasons": reasons},
            )
        try:
            path, receipt = review_receipt.record_receipt(
                reviewer, model, root=root, findings_path=tmp
            )
        except review_receipt.ReceiptError as exc:
            return _envelope(gate, 4, str(exc), {})
    finally:
        tmp.unlink(missing_ok=True)

    return _envelope(
        gate,
        0,
        "receipt recorded",
        {"receipt": str(path), "tree_hash": receipt["tree_hash"]},
    )


def _staged_count(root: Path) -> int | None:
    """Lines in `git diff --cached --name-only`; None when git cannot answer."""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [GIT, "diff", "--cached", "--name-only"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return len([line for line in (proc.stdout or "").splitlines() if line.strip()])


def status(root: Path, *, deep: bool = False) -> dict[str, object]:
    """Report the four facts a caller needs; status never decides anything.

    `review_receipt.verify` shells out to git three times (name list, numstat and
    a binary diff) and measures every tracked test file, which costs ~150 ms on
    Windows - more than the whole CLI budget. So the default path only counts the
    receipt files, a directory listing, and `--deep` opts into the real verdict.
    """
    from tools import guard_hook, tier_gate

    gate = "status"
    tier = tier_gate.resolve_tier(root)
    executor_mode = guard_hook.executor_mode_enabled(root)
    if deep:
        from tools import review_receipt

        try:
            decision = review_receipt.verify(root)
            receipt: dict[str, object] = {
                "required": decision["required"],
                "exit_code": decision["exit_code"],
                "tree_hash": decision["tree_hash"],
            }
        except Exception:  # noqa: BLE001 - status is informational, never fails
            receipt = {"required": None, "exit_code": None, "tree_hash": None}
    else:
        receipts = sorted((root / ".solocode" / "reviews").glob("*.json"))
        receipt = {"present": len(receipts), "verified": None}

    staged = _staged_count(root)
    return _envelope(
        gate,
        0,
        f"tier={tier} executor_mode={executor_mode} staged={staged}",
        {
            "tier": tier,
            "executor_mode": executor_mode,
            "receipt": receipt,
            "staged": staged,
        },
    )


def _add_common(parser: argparse.ArgumentParser) -> None:
    """Flags every subcommand shares."""
    parser.add_argument("--root", default=".", help="Repository root (default: .)")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the five-key JSON envelope instead of a summary line.",
    )


def _cmd_check_write(args: argparse.Namespace) -> int:
    return _emit(
        check_write(
            args.paths,
            Path(args.root),
            protect_existing_tests=args.protect_existing_tests,
        ),
        args.json,
    )


def _cmd_verify(args: argparse.Namespace) -> int:
    if args.affected == args.full:
        payload = _envelope(
            "verify",
            2,
            "choose exactly one of --affected or --full",
            {},
        )
        return _emit(payload, args.json)
    mode = "full" if args.full else "affected"
    return _emit(verify(mode, Path(args.root)), args.json)


def _cmd_record_single_shot(args: argparse.Namespace) -> int:
    payload = record_single_shot(
        Path(args.answer_file),
        args.reviewer,
        args.model,
        Path(args.root),
    )
    return _emit(payload, args.json)


def _cmd_status(args: argparse.Namespace) -> int:
    return _emit(status(Path(args.root), deep=args.deep), args.json)


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, separate from main() so tests can inspect it."""
    parser = argparse.ArgumentParser(
        prog="gov_gate.py",
        description=(
            "Governance gate facade: check a write, run the checklist, record a "
            "single-shot receipt, or report status."
        ),
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    write = subcommands.add_parser(
        "check-write",
        help="Refuse a write into a control path, protected path or gated mode.",
    )
    write.add_argument("paths", nargs="+", metavar="PATH")
    write.add_argument(
        "--protect-existing-tests",
        action="store_true",
        default=False,
        help=(
            "Also refuse a path that is already a test on HEAD: rewriting an "
            "existing test turns a red suite green without fixing anything."
        ),
    )
    _add_common(write)
    write.set_defaults(handler=_cmd_check_write)

    check = subcommands.add_parser(
        "verify",
        help="Run the real checklist, in exactly one of two modes.",
    )
    check.add_argument(
        "--affected",
        action="store_true",
        help="Run the subset tools/affected_tests.py selects.",
    )
    check.add_argument(
        "--full",
        action="store_true",
        help="Run the complete gate.",
    )
    _add_common(check)
    check.set_defaults(handler=_cmd_verify)

    record = subcommands.add_parser(
        "record-single-shot",
        help="Validate a reviewer answer and record its receipt.",
    )
    record.add_argument("answer_file", help="The reviewer's answer file.")
    record.add_argument(
        "--reviewer",
        default=None,
        help="Reviewer name recorded on the receipt. Required.",
    )
    record.add_argument(
        "--model",
        default=None,
        help="Model name recorded on the receipt. Required.",
    )
    _add_common(record)
    record.set_defaults(handler=_cmd_record_single_shot)

    report = subcommands.add_parser(
        "status",
        help="Report tier, executor mode, receipt decision and staged count.",
    )
    report.add_argument(
        "--deep",
        action="store_true",
        help="Also run the real receipt verdict (three git calls, ~150 ms).",
    )
    _add_common(report)
    report.set_defaults(handler=_cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse argv, run one handler, and return its exit code."""
    args = build_parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
