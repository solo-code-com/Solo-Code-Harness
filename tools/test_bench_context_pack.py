#!/usr/bin/env python3
"""
Bench context pack tests
========================
Offline coverage for tools/bench_context_pack.py -- artifact discovery, the
representative sample builder, percentile math, timing loop and main().
Artifacts live under tmp_path; timing uses the real context_pack module.

Usage:
    python -m pytest tools/test_bench_context_pack.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import context_pack  # noqa: E402

from tools import bench_context_pack as bcp  # noqa: E402


def test_is_jsonl_log_detects_event_logs(tmp_path):
    event_log = tmp_path / "events.md"
    event_log.write_text('{"event": "done"}\nmore\n', encoding="utf-8")
    prose = tmp_path / "report.md"
    prose.write_text("# Report\n\n- done\n", encoding="utf-8")

    assert bcp._is_jsonl_log(event_log) is True
    assert bcp._is_jsonl_log(prose) is False
    assert bcp._is_jsonl_log(tmp_path / "missing.md") is False


def test_artifacts_reports_every_absence(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    tempdir = tmp_path / "tmp"
    tempdir.mkdir()
    monkeypatch.setattr(bcp, "REPORTS", reports)
    monkeypatch.setattr(bcp.tempfile, "gettempdir", lambda: str(tempdir))

    items, notes = bcp._artifacts()

    assert items == []
    assert notes == [
        f"skip: {reports / 'step4-plan.md'} is absent",
        f"skip: no *.md under {reports}",
        "skip: no arm*-brief.md under %TEMP%",
    ]


def test_artifacts_skips_jsonl_logs_and_picks_largest_of_each(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    step4 = reports / "step4-plan.md"
    step4.write_text("# Plan\n", encoding="utf-8")
    other = reports / "other.md"
    other.write_text("# Other\n" + "x" * 100, encoding="utf-8")
    (reports / "events.md").write_text('{"event": "start"}\n', encoding="utf-8")
    tempdir = tmp_path / "tmp"
    tempdir.mkdir()
    (tempdir / "arm-a-brief.md").write_text("small", encoding="utf-8")
    biggest = tempdir / "arm-b-brief.md"
    biggest.write_text("bigger brief", encoding="utf-8")
    monkeypatch.setattr(bcp, "REPORTS", reports)
    monkeypatch.setattr(bcp.tempfile, "gettempdir", lambda: str(tempdir))

    items, notes = bcp._artifacts()

    assert [label for label, _ in items] == [
        "step4-plan.md",
        "largest report (other.md)",
        "largest brief (arm-b-brief.md)",
    ]
    assert items[2][1] == biggest
    assert notes == [f"skip: 1 JSONL event logs under {reports} (not prose reports)"]


def test_artifacts_does_not_repeat_step4_as_largest_report(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "step4-plan.md").write_text("# Plan\n", encoding="utf-8")
    tempdir = tmp_path / "tmp"
    tempdir.mkdir()
    monkeypatch.setattr(bcp, "REPORTS", reports)
    monkeypatch.setattr(bcp.tempfile, "gettempdir", lambda: str(tempdir))

    items, notes = bcp._artifacts()

    assert [label for label, _ in items] == ["step4-plan.md"]
    assert notes == ["skip: no arm*-brief.md under %TEMP%"]


def test_artifacts_notes_when_only_jsonl_logs_exist(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "events.md").write_text('{"event": "start"}\n', encoding="utf-8")
    tempdir = tmp_path / "tmp"
    tempdir.mkdir()
    monkeypatch.setattr(bcp, "REPORTS", reports)
    monkeypatch.setattr(bcp.tempfile, "gettempdir", lambda: str(tempdir))

    items, notes = bcp._artifacts()

    assert items == []
    assert notes == [
        f"skip: {reports / 'step4-plan.md'} is absent",
        f"{reports}: only JSONL logs found",
        f"skip: 1 JSONL event logs under {reports} (not prose reports)",
        "skip: no arm*-brief.md under %TEMP%",
    ]


def test_representative_extracts_paths_and_decisions():
    text = (
        "Paths: `./tools/lead.py`, `tools/a.py`, `tools/a.py`, "
        "`src/b.md`, `cfg/c.json`, `extra/d.ts`\n"
        "- first decision\n"
        "* second decision\n"
        "- third decision\n"
        "- fourth decision\n"
    )

    targets, decisions, verify = bcp._representative(text, "sample")

    assert [target["path"] for target in targets] == [
        "tools/lead.py",
        "tools/a.py",
        "src/b.md",
    ]
    assert all(target["lines"] == [1, 40] for target in targets)
    assert all("sample" in target["intent"] for target in targets)
    assert decisions == ["first decision", "second decision", "third decision"]
    assert verify == ["python -m pytest tools/test_context_pack.py -q"]


def test_representative_falls_back_when_no_paths_or_bullets():
    targets, decisions, verify = bcp._representative("plain text only", "label")

    assert targets == [
        {
            "path": "tools/context_pack.py",
            "lines": [1, 40],
            "intent": "handoff for label",
        }
    ]
    assert decisions == []
    assert verify == ["python -m pytest tools/test_context_pack.py -q"]


def test_percentile_rounds_to_a_sample():
    samples = [5.0, 1.0, 4.0, 2.0, 3.0]

    assert bcp._percentile(samples, 0.0) == 1.0
    assert bcp._percentile(samples, 0.5) == 3.0
    assert bcp._percentile(samples, 0.95) == 5.0


def test_timing_uses_real_context_pack(tmp_path, monkeypatch):
    monkeypatch.setattr(bcp, "TIMING_ITERS", 3)

    p50, p95, read_p50, read_p95 = bcp._timing(context_pack)

    assert all(value >= 0.0 for value in (p50, p95, read_p50, read_p95))
    assert p50 <= p95
    assert read_p50 <= read_p95


def _artifact(tmp_path, body):
    path = tmp_path / "artifact.md"
    path.write_text(body, encoding="utf-8")
    return [("sample", path)], ["note: one"]


def test_main_success_prints_report(tmp_path, monkeypatch, capsys):
    items, notes = _artifact(tmp_path, "# Report\n- decision\n")
    monkeypatch.setattr(bcp, "_artifacts", lambda: (items, notes))
    monkeypatch.setattr(bcp, "_timing", lambda module: (1.0, 2.0, 1.0, 2.0))

    code = bcp.main()

    assert code == 0
    out = capsys.readouterr().out
    assert "note: one" in out
    assert "pack+write+read over 100 iters: p50=1.000 ms p95=2.000 ms" in out
    assert "OK: every pack under the token cap and the timing target." in out


def test_main_handles_empty_artifact(tmp_path, monkeypatch, capsys):
    items, notes = _artifact(tmp_path, "")
    monkeypatch.setattr(bcp, "_artifacts", lambda: (items, notes))
    monkeypatch.setattr(bcp, "_timing", lambda module: (1.0, 2.0, 1.0, 2.0))

    code = bcp.main()

    assert code == 0
    assert "0.0%" in capsys.readouterr().out


def test_main_returns_one_when_no_artifacts(capsys, monkeypatch):
    monkeypatch.setattr(bcp, "_artifacts", lambda: ([], ["skip: nothing"]))
    monkeypatch.setattr(bcp, "_timing", lambda module: (1.0, 2.0, 1.0, 2.0))

    code = bcp.main()

    assert code == 1
    out = capsys.readouterr().out
    assert "skip: nothing" in out
    assert "No artifacts available to benchmark." in out


def test_main_fails_when_pack_exceeds_token_cap(tmp_path, monkeypatch, capsys):
    items, notes = _artifact(tmp_path, "# Report\n- decision\n")
    monkeypatch.setattr(bcp, "_artifacts", lambda: (items, notes))
    monkeypatch.setattr(bcp, "_timing", lambda module: (1.0, 2.0, 1.0, 2.0))
    monkeypatch.setattr(
        context_pack, "trim", lambda packed, max_chars=1200: {"blob": "x" * 3000}
    )

    code = bcp.main()

    assert code == 1
    out = capsys.readouterr().out
    assert "FAIL: sample:" in out
    assert "exceeds the 350 token cap" in out


def test_main_fails_when_timing_target_is_missed(tmp_path, monkeypatch, capsys):
    items, notes = _artifact(tmp_path, "# Report\n- decision\n")
    monkeypatch.setattr(bcp, "_artifacts", lambda: (items, notes))
    monkeypatch.setattr(bcp, "_timing", lambda module: (1.0, 2.0, 1.0, 12.5))

    code = bcp.main()

    assert code == 1
    out = capsys.readouterr().out
    assert "FAIL: pack+read p95 12.500 ms >= 10 ms timing target" in out
