#!/usr/bin/env python3
"""runtime_probe.py — capture runtime evidence for the probes in contracts/feature-map.json.

A feature map names, per governed module, the commands that prove the module's
behaviour at runtime. This module runs those commands and stores one report per
git index tree, so a gate can ask "does the current tree have passing evidence?"
without re-running anything and without trusting a stale report.

The report identity is the index tree (`git write-tree`) rather than a digest of
the staged diff: in CI the index is clean, so the tree is a stable name for the
report, while a staged-change digest collapses to one constant when nothing is
staged and would let an old report stand in for a new tree.

Probes are untrusted child processes. A probe that hangs is killed and recorded
as a failure — never propagated — and a probe whose executable cannot be
launched is recorded as a failure too. The gate must always get an answer.

Usage:
    python tools/runtime_probe.py --root . --json
    python tools/runtime_probe.py --root . --check
    python tools/runtime_probe.py --feature tier-gate
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess  # noqa: S404 - fixed argv, no shell, runs the project's own probes
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1

#: Keeping the report directory bounded stops a long-lived checkout from growing
#: it without limit while still leaving recent trees available to the gate.
MAX_RUNTIME_REPORTS = 30

#: Where a project opts into a blocking gate. Advisory is the default everywhere
#: else, so this file is the only switch that changes behaviour.
GATE_CONFIG = Path("tools") / "config" / "runtime-gate.json"

#: A probe that runs longer than this is hung, not merely slow.
PROBE_TIMEOUT = 60

RUNTIME_SUBDIR = Path(".solocode") / "runtime"
ROOT = Path(__file__).resolve().parent.parent

#: The only risk values the feature map may carry.
_RISKS = frozenset({"low", "medium", "high"})


class ProbeConfigError(ValueError):
    """The feature map is malformed; a gate must not run on a map it cannot read."""


def current_index_tree(root: Path = ROOT, git: str = "git") -> str:
    """Return the SHA of the git index tree for `root`.

    `git write-tree` names the staged tree, which is stable in CI where the index
    is clean. That stability is the point: a report can be written once and read
    back for the same tree, unlike a digest of the staged diff that collapses to
    one constant when nothing is staged.
    """
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell
            [git, "write-tree"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"could not run git write-tree in {root}: {exc}") from exc
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        cause = lines[0] if lines else f"exit code {proc.returncode}"
        raise RuntimeError(f"git write-tree failed in {root}: {cause}")
    return proc.stdout.strip()


def load_feature_map(root: Path = ROOT) -> dict[str, object]:
    """Read and validate root/contracts/feature-map.json.

    Validation is strict because a map that half-parses would let a gate run a
    subset of the intended probes and still report a pass. Duplicate probe ids
    are rejected across the whole map: a gate that keys evidence on the id cannot
    tell two probes apart when they share one.
    """
    path = Path(root) / "contracts" / "feature-map.json"
    try:
        # utf-8-sig matches the rest of the harness: a BOM is platform noise.
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ProbeConfigError(f"cannot read feature map ({path}): {exc}") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProbeConfigError(
            f"feature map is not valid JSON ({path}): {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ProbeConfigError(f"feature map must be a JSON object ({path})")
    schema = data.get("schema")
    if isinstance(schema, bool) or schema != SCHEMA_VERSION:
        raise ProbeConfigError(f"feature map schema must be {SCHEMA_VERSION} ({path})")

    features = data.get("features")
    if not isinstance(features, dict):
        raise ProbeConfigError(f"feature map features must be an object ({path})")

    seen: set[str] = set()
    for feature_id, entry in features.items():
        if not isinstance(entry, dict):
            raise ProbeConfigError(f"feature {feature_id!r} must be an object ({path})")
        module = entry.get("module")
        if not isinstance(module, str) or not module:
            raise ProbeConfigError(f"feature {feature_id!r} needs a module ({path})")
        risk = entry.get("risk")
        if not isinstance(risk, str) or risk not in _RISKS:
            raise ProbeConfigError(
                f"feature {feature_id!r} risk must be low, medium or high ({path})"
            )
        probes = entry.get("probes")
        if not isinstance(probes, list) or not probes:
            raise ProbeConfigError(
                f"feature {feature_id!r} needs a non-empty probes list ({path})"
            )
        for probe in probes:
            if not isinstance(probe, dict):
                raise ProbeConfigError(
                    f"feature {feature_id!r} has a probe that is not an object ({path})"
                )
            probe_id = probe.get("id")
            if not isinstance(probe_id, str) or not probe_id:
                raise ProbeConfigError(
                    f"feature {feature_id!r} has a probe without an id ({path})"
                )
            if probe_id in seen:
                raise ProbeConfigError(f"duplicate probe id {probe_id!r} ({path})")
            seen.add(probe_id)
            command = probe.get("command")
            if (
                not isinstance(command, list)
                or not command
                or not all(isinstance(token, str) for token in command)
            ):
                raise ProbeConfigError(
                    f"probe {probe_id!r} needs a non-empty list of strings ({path})"
                )
            if command[0] != "@python":
                raise ProbeConfigError(
                    f"probe {probe_id!r} must start with '@python' ({path})"
                )
    return data


def _tail(value: object, limit: int = 500) -> str:
    """Keep the end of a captured stream.

    The verdict is printed last, so the tail of stdout/stderr carries the failure
    line while the head is startup noise.
    """
    if not isinstance(value, str):
        return ""
    return value[-limit:]


def _run_one(probe: dict[str, object], root: Path, timeout: int) -> dict[str, object]:
    """Run one probe and normalise every outcome to the same evidence row."""
    probe_id = str(probe.get("id", ""))
    command = [str(token) for token in probe.get("command", [])]  # type: ignore[union-attr]
    argv = (
        [sys.executable, *command[1:]]
        if command and command[0] == "@python"
        else command
    )

    start = time.perf_counter()
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            argv,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        duration = int(round((time.perf_counter() - start) * 1000))
        return {
            "id": probe_id,
            "status": "fail",
            "exit": None,
            "duration_ms": duration,
            "reason": "timeout",
            "stdout_tail": _tail(exc.stdout),
            "stderr_tail": _tail(exc.stderr),
        }
    except OSError:
        duration = int(round((time.perf_counter() - start) * 1000))
        return {
            "id": probe_id,
            "status": "fail",
            "exit": None,
            "duration_ms": duration,
            "reason": "launch",
            "stdout_tail": "",
            "stderr_tail": "",
        }

    duration = int(round((time.perf_counter() - start) * 1000))
    return {
        "id": probe_id,
        "status": "pass" if proc.returncode == 0 else "fail",
        "exit": proc.returncode,
        "duration_ms": duration,
        "reason": None,
        "stdout_tail": _tail(proc.stdout),
        "stderr_tail": _tail(proc.stderr),
    }


def run_probes(
    feature_map: dict[str, object],
    *,
    root: Path = ROOT,
    index_tree: str,
    feature: list[str] | None = None,
    timeout: int = PROBE_TIMEOUT,
) -> dict[str, object]:
    """Run every probe (or only the named features) and build the report.

    Nothing here raises for a probe's own failure: a hang, a missing interpreter
    or a non-zero exit all become a `fail` row, so the caller always has a report
    to write and a gate always has an answer.
    """
    selected = set(feature) if feature is not None else None
    features = feature_map.get("features")
    if not isinstance(features, dict):
        features = {}

    features_result: dict[str, object] = {}
    total = 0
    passed = 0
    failed = 0
    for feature_id, entry in features.items():
        if selected is not None and feature_id not in selected:
            continue
        if not isinstance(entry, dict):
            continue
        probes_out: list[dict[str, object]] = []
        feature_ok = True
        probes = entry.get("probes")
        for probe in probes if isinstance(probes, list) else []:
            if not isinstance(probe, dict):
                continue
            result = _run_one(probe, Path(root), timeout)
            probes_out.append(result)
            total += 1
            if result["status"] == "pass":
                passed += 1
            else:
                failed += 1
                feature_ok = False
        features_result[feature_id] = {
            "module": entry.get("module", ""),
            "risk": entry.get("risk", ""),
            "status": "pass" if feature_ok else "fail",
            "probes": probes_out,
        }

    return {
        "schema": SCHEMA_VERSION,
        "index_tree": index_tree,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "features": features_result,
        "summary": {
            "total": total,
            "pass": passed,
            "fail": failed,
            "ok": failed == 0 and total > 0,
        },
    }


def write_report(report: dict[str, object], root: Path = ROOT) -> Path:
    """Write the report for the current index tree, atomically and pruned.

    A temp file in the same directory then `os.replace` means a concurrent reader
    sees either the old report or the new one, never a half-written file. Pruning
    after the write keeps the directory bounded without a separate cron job.
    """
    index_tree = str(report["index_tree"])
    directory = Path(root) / RUNTIME_SUBDIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{index_tree}.json"
    temp = path.with_name(f"{path.name}.tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp, path)
    prune_reports(root)
    return path


def _mtime(path: Path) -> float:
    """Stat a file for the prune sort, treating a vanished file as oldest."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def prune_reports(root: Path = ROOT, keep: int = MAX_RUNTIME_REPORTS) -> int:
    """Delete all but the newest `keep` report files; return how many went.

    A missing directory is not an error: a project that has never run a probe has
    nothing to prune. An unlink failure is ignored rather than raised, because a
    report that could not be removed must not fail the run that wrote one.
    """
    directory = Path(root) / RUNTIME_SUBDIR
    if not directory.is_dir():
        return 0
    entries = [path for path in directory.glob("*.json") if path.is_file()]
    entries.sort(key=_mtime)
    excess = len(entries) - max(0, keep)
    if excess <= 0:
        return 0
    deleted = 0
    for path in entries[:excess]:
        try:
            path.unlink()
            deleted += 1
        except OSError:
            pass
    return deleted


def read_report(root: Path, index_tree: str) -> dict[str, object] | None:
    """Return the report stored for `index_tree`, or None when it is not usable.

    A report naming a different tree is treated as absent, not as evidence: the
    filename is the tree, so a mismatch means something wrote the wrong bytes.
    """
    path = Path(root) / RUNTIME_SUBDIR / f"{index_tree}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("index_tree") != index_tree:
        return None
    return data


def report_ok(report: dict[str, object] | None) -> bool:
    """True only for a report whose summary says every probe passed."""
    if not isinstance(report, dict):
        return False
    summary = report.get("summary")
    return isinstance(summary, dict) and summary.get("ok") is True


def gate_mode(root: Path = ROOT) -> str:
    """Return 'enforce' or 'advisory' from tools/config/runtime-gate.json.

    Missing, unreadable or malformed config is advisory: the default must be the
    non-blocking one, because this gate ships advisory first. A caller that wants
    a hard gate opts in with {"mode": "enforce"}.
    """
    path = Path(root) / GATE_CONFIG
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return "advisory"
    if isinstance(payload, dict) and payload.get("mode") == "enforce":
        return "enforce"
    return "advisory"


def _print_summary(report: dict[str, object]) -> None:
    """Print the human summary, naming only the probes that failed."""
    summary = report.get("summary")
    if not isinstance(summary, dict):
        summary = {}
    print(
        f"{summary.get('total', 0)} probe(s): "
        f"{summary.get('pass', 0)} passed, {summary.get('fail', 0)} failed"
    )
    features = report.get("features")
    if not isinstance(features, dict):
        return
    for feature_id in sorted(features):
        entry = features[feature_id]
        if not isinstance(entry, dict):
            continue
        probes = entry.get("probes")
        for probe in probes if isinstance(probes, list) else []:
            if isinstance(probe, dict) and probe.get("status") != "pass":
                print(
                    f"  FAIL {feature_id}/{probe.get('id')} "
                    f"exit={probe.get('exit')} reason={probe.get('reason')}"
                )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runtime_probe.py",
        description=(
            "Run the probes declared in contracts/feature-map.json and record "
            "their evidence keyed on the git index tree."
        ),
    )
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument(
        "--feature",
        action="append",
        metavar="ID",
        help="limit to this feature; repeat the flag for more than one",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=PROBE_TIMEOUT,
        metavar="SECONDS",
        help=f"per-probe timeout (default: {PROBE_TIMEOUT})",
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument(
        "--check",
        action="store_true",
        help="read the report for the current index tree instead of running probes",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI.

    Exit codes: 0 all probes pass (or --check found a passing report); 1 a probe
    failed or --check found no passing report; 2 a config or git failure, because
    a broken environment must never read as a pass.
    """
    args = _build_parser().parse_args(argv)
    root = Path(args.root).resolve()

    try:
        index_tree = current_index_tree(root)
    except RuntimeError as exc:
        print(f"[runtime_probe] {exc}", file=sys.stderr)
        return 2

    if args.check:
        report = read_report(root, index_tree)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        elif report is None:
            print(f"no runtime report for index tree {index_tree}", file=sys.stderr)
        else:
            _print_summary(report)
        return 0 if report_ok(report) else 1

    try:
        feature_map = load_feature_map(root)
    except FileNotFoundError:
        print(
            f"[runtime_probe] no contracts/feature-map.json under {root}",
            file=sys.stderr,
        )
        return 2
    except ProbeConfigError as exc:
        print(f"[runtime_probe] {exc}", file=sys.stderr)
        return 2

    report = run_probes(
        feature_map,
        root=root,
        index_tree=index_tree,
        feature=args.feature,
        timeout=args.timeout,
    )
    try:
        write_report(report, root)
    except OSError as exc:
        print(f"[runtime_probe] cannot write report: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_summary(report)
    return 0 if report_ok(report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
