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
    python tools/runtime_probe.py --root . --gate
    python tools/runtime_probe.py --feature tier-gate

Gate modes (`tools/config/runtime-gate.json`, resolved by resolve_gate_mode):

    per-invariant  the default. A failing probe blocks only when it backs an
                   invariant in contracts/invariants.json whose "enforcement"
                   is "blocking". An advisory invariant's failure is reported
                   and does not block.
    advisory       global force-OFF: nothing blocks, not even a blocking
                   invariant.
    blocking       global force-ON: any failing probe blocks.

The legacy value "enforce" means "blocking". A missing file, a missing "mode"
key, an unsupported value, or a file that cannot be read or parsed resolves to
"per-invariant" with a warning on stderr: a broken config must not turn the
gate off quietly. gate_mode() keeps the old two-state view for callers that
predate per-invariant blocking.
"""

from __future__ import annotations

import argparse
import concurrent.futures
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

#: The modes the config may name. "per-invariant" is also the fallback for every
#: broken-config case, so a gate that cannot read its own settings never lands on
#: the mode that never blocks.
GATE_MODES = frozenset({"per-invariant", "advisory", "blocking"})

#: What an absent or unusable config means. Fail closed: "per-invariant".
DEFAULT_GATE_MODE = "per-invariant"

#: The retired name for a blocking gate, still accepted in an existing config.
_GATE_MODE_ALIASES = {"enforce": "blocking"}

#: The invariant registry. Its "enforcement" field decides, under "per-invariant",
#: whether a failing probe blocks.
INVARIANTS_PATH = Path("contracts") / "invariants.json"

#: The only enforcement values an invariant may carry. A v1 registry has no field
#: at all, and DEFAULT_ENFORCEMENT keeps that file loading.
INVARIANT_ENFORCEMENTS = frozenset({"blocking", "advisory"})
DEFAULT_ENFORCEMENT = "advisory"

#: Printed to stderr when failures were seen and none of them blocked. The
#: checklist reads this marker instead of re-parsing the gate config.
ADVISORY_MARKER = "[runtime_probe] advisory"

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

    # Collect every (feature, probe) pair in declaration order first, so the
    # results can be assembled back in that order however the threads finish.
    planned: list[tuple[str, dict[str, object], list[dict[str, object]]]] = []
    work: list[dict[str, object]] = []
    for feature_id, entry in features.items():
        if selected is not None and feature_id not in selected:
            continue
        if not isinstance(entry, dict):
            continue
        probes = entry.get("probes")
        probes_out = [
            probe
            for probe in (probes if isinstance(probes, list) else [])
            if isinstance(probe, dict)
        ]
        planned.append((feature_id, entry, probes_out))
        work.extend(probes_out)

    if work:
        workers = min(8, os.cpu_count() or 4)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(
                pool.map(lambda probe: _run_one(probe, Path(root), timeout), work)
            )
    else:
        results = []

    offset = 0
    for feature_id, entry, probes_out in planned:
        feature_ok = True
        chunk = results[offset : offset + len(probes_out)]
        offset += len(probes_out)
        for result in chunk:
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
            "probes": chunk,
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


def resolve_gate_mode(root: Path = ROOT) -> str:
    """Return 'per-invariant', 'advisory' or 'blocking' for the project at `root`.

    Precedence: whatever tools/config/runtime-gate.json says, with "enforce"
    read as "blocking". Every failure to read an answer resolves to
    "per-invariant": a missing file, a missing "mode" key, a non-string or
    unsupported value, and a file that cannot be read or parsed. The last three
    also warn on stderr, because a typo must not turn a blocking gate off in
    silence.
    """
    path = Path(root) / GATE_CONFIG
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return DEFAULT_GATE_MODE
    except (OSError, UnicodeDecodeError) as exc:
        print(
            f"[runtime_probe] cannot read {GATE_CONFIG.as_posix()}, "
            f"using {DEFAULT_GATE_MODE}: {exc}",
            file=sys.stderr,
        )
        return DEFAULT_GATE_MODE
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        print(
            f"[runtime_probe] {GATE_CONFIG.as_posix()} is not valid JSON, "
            f"using {DEFAULT_GATE_MODE}: {exc}",
            file=sys.stderr,
        )
        return DEFAULT_GATE_MODE
    raw = payload.get("mode") if isinstance(payload, dict) else None
    if raw is None:
        return DEFAULT_GATE_MODE
    if isinstance(raw, str):
        named = raw.strip().lower()
        mode = _GATE_MODE_ALIASES.get(named, named)
        if mode in GATE_MODES:
            return mode
    print(
        f"[runtime_probe] {GATE_CONFIG.as_posix()} mode {raw!r} is not supported, "
        f"using {DEFAULT_GATE_MODE}",
        file=sys.stderr,
    )
    return DEFAULT_GATE_MODE


def gate_mode(root: Path = ROOT) -> str:
    """Return the legacy two-state view: 'enforce' or 'advisory'.

    Kept for tools/gov_gate.py and tools/review_receipt.py, which compare the
    result to 'enforce' and predate per-invariant blocking. Anything that is not
    a global force-ON reads as advisory here, so an old caller cannot start
    blocking on a mode it does not understand. The gate itself asks
    resolve_gate_mode.
    """
    return "enforce" if resolve_gate_mode(root) == "blocking" else "advisory"


def load_invariants(root: Path = ROOT) -> list[dict[str, object]]:
    """Read and validate root/contracts/invariants.json.

    Schema 1 (no "enforcement" field) still loads: a missing field means
    "advisory". An unrecognised value is rejected rather than coerced, because a
    typo such as "blockng" would otherwise demote a blocking invariant without a
    word. Only the fields the gate uses are returned.
    """
    path = Path(root) / INVARIANTS_PATH
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ProbeConfigError(f"cannot read invariants ({path}): {exc}") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProbeConfigError(
            f"invariants are not valid JSON ({path}): {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ProbeConfigError(f"invariants must be a JSON object ({path})")
    schema = data.get("schema")
    if isinstance(schema, bool) or schema not in (1, 2):
        raise ProbeConfigError(f"invariants schema must be 1 or 2 ({path})")

    entries = data.get("invariants")
    if not isinstance(entries, list):
        raise ProbeConfigError(f"invariants must carry a list ({path})")

    loaded: list[dict[str, object]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ProbeConfigError(f"invariant entry must be an object ({path})")
        ident = entry.get("id")
        if not isinstance(ident, str) or not ident:
            raise ProbeConfigError(f"invariant entry needs an id ({path})")
        probe_id = entry.get("probe")
        if not isinstance(probe_id, str) or not probe_id:
            raise ProbeConfigError(f"invariant {ident!r} needs a probe ({path})")
        enforcement = entry.get("enforcement", DEFAULT_ENFORCEMENT)
        if (
            not isinstance(enforcement, str)
            or enforcement not in INVARIANT_ENFORCEMENTS
        ):
            raise ProbeConfigError(
                f"invariant {ident!r} enforcement must be blocking or advisory ({path})"
            )
        loaded.append({"id": ident, "probe": probe_id, "enforcement": enforcement})
    return loaded


def _failing_probe_ids(report: dict[str, object]) -> list[str]:
    """Every probe id the report marks as anything other than a pass."""
    features = report.get("features")
    if not isinstance(features, dict):
        return []
    failed: list[str] = []
    for entry in features.values():
        if not isinstance(entry, dict):
            continue
        probes = entry.get("probes")
        for probe in probes if isinstance(probes, list) else []:
            if isinstance(probe, dict) and probe.get("status") != "pass":
                failed.append(str(probe.get("id", "")))
    return failed


def evaluate(
    report: dict[str, object],
    invariants: list[dict[str, object]],
    mode: str = DEFAULT_GATE_MODE,
) -> tuple[bool, dict[str, object]]:
    """Decide whether this report blocks, and which probe ids decided it.

    Under "per-invariant" a failing probe blocks only when the invariant naming
    it in its "probe" field carries "enforcement": "blocking". A failing probe
    that no invariant names is reported as advisory: the registry cannot classify
    it, and an unclassified failure must not block a gate the project set to
    per-invariant. "advisory" forces the answer to False and "blocking" forces it
    to True for any failure. Both keep the detail lists, so a caller can name
    what failed either way.
    """
    failures = _failing_probe_ids(report)
    enforcement_by_probe: dict[str, str] = {}
    for entry in invariants:
        probe_id = entry.get("probe")
        if not isinstance(probe_id, str) or not probe_id:
            continue
        level = str(entry.get("enforcement", DEFAULT_ENFORCEMENT))
        # Two invariants naming one probe: the stricter verdict wins, so a
        # duplicate cannot demote a blocking probe to advisory.
        if enforcement_by_probe.get(probe_id) == "blocking":
            continue
        enforcement_by_probe[probe_id] = level

    blocking = [pid for pid in failures if enforcement_by_probe.get(pid) == "blocking"]
    advisory = [pid for pid in failures if pid not in blocking]
    if mode == "advisory":
        should_block = False
        blocking, advisory = [], list(failures)
    elif mode == "blocking":
        should_block = bool(failures)
        blocking, advisory = list(failures), []
    else:
        should_block = bool(blocking)
    detail: dict[str, object] = {
        "mode": mode,
        "failures": failures,
        "blocking": blocking,
        "advisory": advisory,
    }
    return should_block, detail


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
    parser.add_argument(
        "--gate",
        action="store_true",
        help=(
            "exit nonzero only when the resolved gate mode blocks, and write the "
            "report either way"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI.

    Exit codes: 0 all probes pass, --check found a passing report, or --gate
    decided not to block; 1 a probe failed, --check found no passing report, or
    --gate decided a blocking invariant's probe failed; 2 a config or git
    failure, because a broken environment must never read as a pass.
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
    if not args.gate:
        return 0 if report_ok(report) else 1

    try:
        invariants = load_invariants(root)
    except FileNotFoundError:
        # No registry: nothing declares an invariant blocking, so only a global
        # mode can block. Any failure still prints, so it stays visible.
        invariants = []
    except ProbeConfigError as exc:
        print(f"[runtime_probe] {exc}", file=sys.stderr)
        return 2
    mode = resolve_gate_mode(root)
    should_block, detail = evaluate(report, invariants, mode)
    blocking_ids = [str(pid) for pid in detail.get("blocking") or []]  # type: ignore[union-attr]
    advisory_ids = [str(pid) for pid in detail.get("advisory") or []]  # type: ignore[union-attr]
    if should_block:
        print(
            f"[runtime_probe] blocking probe failure(s) under mode {mode}: "
            + ", ".join(blocking_ids),
            file=sys.stderr,
        )
        return 1
    if advisory_ids:
        print(
            f"{ADVISORY_MARKER} probe failure(s), gate not blocking: "
            + ", ".join(advisory_ids),
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
