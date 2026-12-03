#!/usr/bin/env python3
"""bench_context_pack.py — measure the handoff packer on real repo artifacts.

Three real artifacts, never synthetic strings: the Step-4 plan, the largest report
under `.solocode/reports/`, and the largest `arm*-brief.md` under the temp dir
(skipped, with a note, when it is absent). For each, the raw size is measured,
a representative handoff is packed and trimmed to the cap, and the reduction is
printed. The same run reports pack+write+read latency and fails when a pack
exceeds 350 tokens (chars / 3.6) or the timing target. The largest-report sample
deliberately excludes JSONL event logs, because they are not handoff prose.

Usage:
    python tools/bench_context_pack.py
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORTS = ROOT / ".solocode" / "reports"

#: Tokens are estimated as characters divided by this ratio, per the handoff design.
TOKEN_CHARS = 3.6
TOKEN_CAP = 350
CHAR_CAP = 1200
TIMING_ITERS = 100
TIMING_LIMIT_MS = 10.0

_PATH_PATTERN = re.compile(r"`([A-Za-z0-9_./-]+\.(?:py|md|json|js|ts|tsx|toml))`")


def _is_jsonl_log(path: Path) -> bool:
    """A JSONL event log, not a prose report: its first line starts with `{"event"`."""
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
    except OSError:
        return False
    return first.startswith('{"event"')


def _artifacts() -> tuple[list[tuple[str, Path]], list[str]]:
    """The real artifacts to benchmark, plus a note for any that is absent."""
    items: list[tuple[str, Path]] = []
    notes: list[str] = []

    step4 = REPORTS / "step4-plan.md"
    if step4.is_file():
        items.append(("step4-plan.md", step4))
    else:
        notes.append(f"skip: {step4} is absent")

    reports = sorted(
        REPORTS.glob("*.md"), key=lambda path: path.stat().st_size, reverse=True
    )
    if reports:
        prose: list[Path] = []
        log_names: list[str] = []
        for report in reports:
            if _is_jsonl_log(report):
                log_names.append(report.name)
            else:
                prose.append(report)
        if prose:
            largest = prose[0]
            if largest != step4:
                items.append((f"largest report ({largest.name})", largest))
        else:
            notes.append(f"{REPORTS}: only JSONL logs found")
        if log_names:
            notes.append(
                f"skip: {len(log_names)} JSONL event logs under {REPORTS} "
                "(not prose reports)"
            )
    else:
        notes.append(f"skip: no *.md under {REPORTS}")

    briefs = sorted(
        Path(tempfile.gettempdir()).glob("arm*-brief.md"),
        key=lambda path: path.stat().st_size,
        reverse=True,
    )
    if briefs:
        items.append((f"largest brief ({briefs[0].name})", briefs[0]))
    else:
        notes.append("skip: no arm*-brief.md under %TEMP%")
    return items, notes


def _representative(text: str, label: str) -> tuple[list[dict], list[str], list[str]]:
    """Pick targets, decisions and a verify command from an artifact's content."""
    paths: list[str] = []
    for match in _PATH_PATTERN.finditer(text):
        candidate = match.group(1).strip("./")
        if candidate and candidate not in paths:
            paths.append(candidate)
        if len(paths) >= 3:
            break
    if not paths:
        paths = ["tools/context_pack.py"]
    targets = [
        {"path": path, "lines": [1, 40], "intent": f"handoff for {label}"}
        for path in paths[:3]
    ]

    decisions: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("- ", "* ")):
            decisions.append(stripped[2:].strip())
        if len(decisions) >= 3:
            break

    verify = ["python -m pytest tools/test_context_pack.py -q"]
    return targets, decisions, verify


def _percentile(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _timing(context_pack) -> tuple[float, float, float, float]:
    """p50/p95 for pack+write+read and for pack+read, in milliseconds.

    The two are measured in one loop. `pack+write+read` includes the OS flush a
    write incurs on the next open; `pack+read` is what the timing target names.
    """
    targets = [{"path": "tools/context_pack.py", "lines": [1, 40], "intent": "timing"}]
    decisions = ["timing decision"]
    verify = ["python -m pytest tools/test_context_pack.py -q"]
    totals: list[float] = []
    pack_reads: list[float] = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for _ in range(TIMING_ITERS):
            start = time.perf_counter()
            packed = context_pack.pack(
                branch="main",
                sha="deadbee",
                targets=targets,
                decisions=decisions,
                verify=verify,
            )
            pack_ms = (time.perf_counter() - start) * 1000.0
            start = time.perf_counter()
            context_pack.write(packed, root=root)
            write_ms = (time.perf_counter() - start) * 1000.0
            start = time.perf_counter()
            context_pack.read(root=root)
            read_ms = (time.perf_counter() - start) * 1000.0
            totals.append(pack_ms + write_ms + read_ms)
            pack_reads.append(pack_ms + read_ms)
    return (
        _percentile(totals, 0.5),
        _percentile(totals, 0.95),
        _percentile(pack_reads, 0.5),
        _percentile(pack_reads, 0.95),
    )


def main() -> int:
    import context_pack

    artifacts, notes = _artifacts()
    for note in notes:
        print(note)
    if not artifacts:
        print("No artifacts available to benchmark.")
        return 1

    failures: list[str] = []
    print(
        f"{'artifact':<38} {'raw chars':>10} {'raw tok':>9} "
        f"{'pack chars':>10} {'pack tok':>8} {'reduction':>10}"
    )
    for label, path in artifacts:
        text = path.read_text(encoding="utf-8", errors="replace")
        raw_chars = len(text)
        targets, decisions, verify = _representative(text, label)
        packed = context_pack.pack(
            branch="main",
            sha="deadbee",
            targets=targets,
            decisions=decisions,
            verify=verify,
        )
        trimmed = context_pack.trim(packed, max_chars=CHAR_CAP)
        pack_chars = len(json.dumps(trimmed, separators=(",", ":")))
        raw_tokens = raw_chars / TOKEN_CHARS
        pack_tokens = pack_chars / TOKEN_CHARS
        reduction = (1.0 - pack_chars / raw_chars) * 100.0 if raw_chars else 0.0
        print(
            f"{label:<38} {raw_chars:>10} {raw_tokens:>9.0f} "
            f"{pack_chars:>10} {pack_tokens:>8.0f} {reduction:>9.1f}%"
        )
        if pack_tokens >= TOKEN_CAP:
            failures.append(
                f"{label}: {pack_tokens:.0f} tokens exceeds the {TOKEN_CAP} token cap"
            )

    p50, p95, read_p50, read_p95 = _timing(context_pack)
    print(
        f"pack+write+read over {TIMING_ITERS} iters: p50={p50:.3f} ms p95={p95:.3f} ms"
    )
    print(
        f"pack+read       over {TIMING_ITERS} iters: p50={read_p50:.3f} ms "
        f"p95={read_p95:.3f} ms (target p95 < {TIMING_LIMIT_MS:.0f} ms)"
    )
    if read_p95 >= TIMING_LIMIT_MS:
        failures.append(
            f"pack+read p95 {read_p95:.3f} ms >= {TIMING_LIMIT_MS:.0f} ms timing target"
        )

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}")
        return 1
    print("OK: every pack under the token cap and the timing target.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
