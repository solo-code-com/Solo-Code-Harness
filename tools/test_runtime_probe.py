#!/usr/bin/env python3
"""Unit tests for the runtime probe runner and its bounded report store."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import runtime_probe  # noqa: E402


def _probe(probe_id: str, code: str) -> dict[str, object]:
    return {"id": probe_id, "command": ["@python", "-c", code]}


def _feature(*probes: dict[str, object]) -> dict[str, object]:
    return {
        "module": "tools/x.py",
        "risk": "low",
        "probes": list(probes) or [_probe("p", "raise SystemExit(0)")],
    }


def _write_map(root: Path, features: dict[str, object], schema: object = 1) -> None:
    contracts = root / "contracts"
    contracts.mkdir(parents=True, exist_ok=True)
    (contracts / "feature-map.json").write_text(
        json.dumps({"schema": schema, "features": features}), encoding="utf-8"
    )


def test_load_feature_map_parses_a_valid_map(tmp_path):
    _write_map(tmp_path, {"tier-gate": _feature(_probe("a", "raise SystemExit(0)"))})

    loaded = runtime_probe.load_feature_map(tmp_path)

    assert loaded["schema"] == 1
    assert loaded["features"]["tier-gate"]["module"] == "tools/x.py"


def test_load_feature_map_raises_when_the_map_is_absent(tmp_path):
    with pytest.raises(FileNotFoundError):
        runtime_probe.load_feature_map(tmp_path)


def test_load_feature_map_rejects_another_schema(tmp_path):
    _write_map(tmp_path, {"tier-gate": _feature()}, schema=2)

    with pytest.raises(runtime_probe.ProbeConfigError):
        runtime_probe.load_feature_map(tmp_path)


def test_load_feature_map_rejects_a_duplicate_probe_id(tmp_path):
    _write_map(
        tmp_path,
        {
            "tier-gate": _feature(_probe("shared", "raise SystemExit(0)")),
            "context-pack": _feature(_probe("shared", "raise SystemExit(0)")),
        },
    )

    with pytest.raises(runtime_probe.ProbeConfigError):
        runtime_probe.load_feature_map(tmp_path)


def test_load_feature_map_rejects_a_command_that_is_not_python(tmp_path):
    feature = _feature({"id": "shell", "command": ["python", "-c", "pass"]})
    _write_map(tmp_path, {"tier-gate": feature})

    with pytest.raises(runtime_probe.ProbeConfigError):
        runtime_probe.load_feature_map(tmp_path)


def test_run_probes_passes_a_zero_exit_probe(tmp_path):
    feature_map = {
        "schema": 1,
        "features": {"tier-gate": _feature(_probe("ok", "raise SystemExit(0)"))},
    }

    report = runtime_probe.run_probes(feature_map, root=tmp_path, index_tree="deadbeef")

    assert report["features"]["tier-gate"]["status"] == "pass"
    assert report["features"]["tier-gate"]["probes"][0]["status"] == "pass"
    assert report["summary"] == {"total": 1, "pass": 1, "fail": 0, "ok": True}
    assert report["generated_at"].endswith("Z")


def test_run_probes_records_a_non_zero_exit_as_failure(tmp_path):
    feature_map = {
        "schema": 1,
        "features": {"tier-gate": _feature(_probe("bad", "raise SystemExit(3)"))},
    }

    report = runtime_probe.run_probes(feature_map, root=tmp_path, index_tree="deadbeef")

    probe = report["features"]["tier-gate"]["probes"][0]
    assert probe["status"] == "fail"
    assert probe["exit"] == 3
    assert report["summary"]["ok"] is False


def test_run_probes_catches_a_timeout(tmp_path):
    feature_map = {
        "schema": 1,
        "features": {
            "tier-gate": _feature(_probe("slow", "import time;time.sleep(5)"))
        },
    }

    report = runtime_probe.run_probes(
        feature_map, root=tmp_path, index_tree="deadbeef", timeout=0.2
    )

    probe = report["features"]["tier-gate"]["probes"][0]
    assert probe["status"] == "fail"
    assert probe["reason"] == "timeout"
    assert report["summary"]["ok"] is False


def test_run_probes_with_a_feature_filter_runs_only_that_feature(tmp_path):
    feature_map = {
        "schema": 1,
        "features": {
            "tier-gate": _feature(_probe("a", "raise SystemExit(0)")),
            "context-pack": _feature(_probe("b", "raise SystemExit(0)")),
        },
    }

    report = runtime_probe.run_probes(
        feature_map, root=tmp_path, index_tree="deadbeef", feature=["tier-gate"]
    )

    assert "tier-gate" in report["features"]
    assert "context-pack" not in report["features"]


def test_run_probes_runs_independent_probes_concurrently(tmp_path, monkeypatch):
    """Each probe waits for the other to start: a sequential loop times out.

    The events are the proof of overlap, not a wall-clock bound: probe `a` only
    reports a pass once probe `b` has entered `_run_one`, and vice versa.
    """
    started = {"a": threading.Event(), "b": threading.Event()}

    def fake_run_one(probe, root, timeout):
        probe_id = str(probe["id"])
        other = "b" if probe_id == "a" else "a"
        started[probe_id].set()
        met = started[other].wait(timeout=5)
        return {
            "id": probe_id,
            "status": "pass" if met else "fail",
            "exit": 0 if met else 1,
            "duration_ms": 0,
            "reason": None,
            "stdout_tail": "",
            "stderr_tail": "",
        }

    monkeypatch.setattr(runtime_probe, "_run_one", fake_run_one)
    feature_map = {
        "schema": 1,
        "features": {"tier-gate": _feature(_probe("a", ""), _probe("b", ""))},
    }

    report = runtime_probe.run_probes(feature_map, root=tmp_path, index_tree="deadbeef")

    assert report["summary"] == {"total": 2, "pass": 2, "fail": 0, "ok": True}


def test_run_probes_preserves_declaration_order(tmp_path, monkeypatch):
    """Features and probes keep the feature map's order, not completion order."""

    def fake_run_one(probe, root, timeout):
        return {
            "id": str(probe["id"]),
            "status": "pass",
            "exit": 0,
            "duration_ms": 0,
            "reason": None,
            "stdout_tail": "",
            "stderr_tail": "",
        }

    monkeypatch.setattr(runtime_probe, "_run_one", fake_run_one)
    feature_map = {
        "schema": 1,
        "features": {
            "zeta": _feature(_probe("z-first", ""), _probe("z-second", "")),
            "alpha": _feature(_probe("a-first", "")),
        },
    }

    report = runtime_probe.run_probes(feature_map, root=tmp_path, index_tree="deadbeef")

    assert list(report["features"]) == ["zeta", "alpha"]
    assert [probe["id"] for probe in report["features"]["zeta"]["probes"]] == [
        "z-first",
        "z-second",
    ]
    assert [probe["id"] for probe in report["features"]["alpha"]["probes"]] == [
        "a-first",
    ]


def test_write_report_round_trips_through_read_report(tmp_path):
    feature_map = {
        "schema": 1,
        "features": {"tier-gate": _feature(_probe("ok", "raise SystemExit(0)"))},
    }
    report = runtime_probe.run_probes(feature_map, root=tmp_path, index_tree="cafe1234")

    path = runtime_probe.write_report(report, tmp_path)

    assert path == tmp_path / ".solocode" / "runtime" / "cafe1234.json"
    assert json.loads(path.read_text(encoding="utf-8"))["index_tree"] == "cafe1234"
    assert runtime_probe.read_report(tmp_path, "cafe1234")["summary"]["ok"] is True


def test_prune_reports_keeps_only_the_newest(tmp_path):
    directory = tmp_path / ".solocode" / "runtime"
    directory.mkdir(parents=True)
    for index, name in enumerate(("a", "b", "c", "d")):
        path = directory / f"{name}.json"
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (1000 + index, 1000 + index))

    deleted = runtime_probe.prune_reports(tmp_path, keep=2)

    assert deleted == 2
    assert sorted(path.name for path in directory.glob("*.json")) == [
        "c.json",
        "d.json",
    ]


def test_report_ok_reflects_the_summary_flag(tmp_path):
    passing = {"summary": {"ok": True}}
    failing = {"summary": {"ok": False}}

    assert runtime_probe.report_ok(passing) is True
    assert runtime_probe.report_ok(failing) is False
    assert runtime_probe.report_ok(None) is False


def test_gate_mode_defaults_to_advisory(tmp_path):
    assert runtime_probe.gate_mode(tmp_path) == "advisory"


def test_gate_mode_enforce(tmp_path):
    path = tmp_path / "tools" / "config" / "runtime-gate.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"schema": 1, "mode": "enforce"}', encoding="utf-8")
    assert runtime_probe.gate_mode(tmp_path) == "enforce"


def test_gate_mode_malformed_is_advisory(tmp_path):
    path = tmp_path / "tools" / "config" / "runtime-gate.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert runtime_probe.gate_mode(tmp_path) == "advisory"


def test_check_returns_one_when_no_report_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(
        runtime_probe, "current_index_tree", lambda *a, **k: "fixed1234"
    )

    assert runtime_probe.main(["--check", "--root", str(tmp_path)]) == 1


def test_check_reads_the_report_for_the_current_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(
        runtime_probe, "current_index_tree", lambda *a, **k: "fixed1234"
    )
    passing = {
        "schema": 1,
        "index_tree": "fixed1234",
        "features": {},
        "summary": {"total": 1, "pass": 1, "fail": 0, "ok": True},
    }
    runtime_probe.write_report(passing, tmp_path)

    assert runtime_probe.main(["--check", "--root", str(tmp_path)]) == 0

    failing = {
        "schema": 1,
        "index_tree": "fixed1234",
        "features": {},
        "summary": {"total": 1, "pass": 0, "fail": 1, "ok": False},
    }
    runtime_probe.write_report(failing, tmp_path)

    assert runtime_probe.main(["--check", "--root", str(tmp_path)]) == 1


def test_main_returns_two_without_a_feature_map(tmp_path, monkeypatch):
    monkeypatch.setattr(
        runtime_probe, "current_index_tree", lambda *a, **k: "fixed1234"
    )

    assert runtime_probe.main(["--root", str(tmp_path)]) == 2


def _write_gate_config(root: Path, payload: object) -> None:
    path = root / "tools" / "config" / "runtime-gate.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_invariants(
    root: Path, entries: list[dict[str, object]], schema: object = 2
) -> None:
    contracts = root / "contracts"
    contracts.mkdir(parents=True, exist_ok=True)
    (contracts / "invariants.json").write_text(
        json.dumps({"schema": schema, "invariants": entries}), encoding="utf-8"
    )


def _report(*rows: tuple[str, str]) -> dict[str, object]:
    probes = [
        {
            "id": probe_id,
            "status": status,
            "exit": None,
            "duration_ms": 0,
            "reason": None,
        }
        for probe_id, status in rows
    ]
    return {
        "schema": 1,
        "index_tree": "deadbeef",
        "features": {
            "f": {
                "module": "tools/x.py",
                "risk": "low",
                "status": "fail",
                "probes": probes,
            }
        },
        "summary": {"total": len(probes), "pass": 0, "fail": len(probes), "ok": False},
    }


def test_resolve_gate_mode_defaults_to_per_invariant(tmp_path):
    assert runtime_probe.resolve_gate_mode(tmp_path) == "per-invariant"


def test_resolve_gate_mode_reads_each_supported_mode(tmp_path):
    for mode in ("per-invariant", "advisory", "blocking"):
        _write_gate_config(tmp_path, {"schema": 1, "mode": mode})
        assert runtime_probe.resolve_gate_mode(tmp_path) == mode


def test_resolve_gate_mode_reads_legacy_enforce_as_blocking(tmp_path):
    _write_gate_config(tmp_path, {"schema": 1, "mode": "enforce"})

    assert runtime_probe.resolve_gate_mode(tmp_path) == "blocking"


def test_resolve_gate_mode_missing_mode_key_is_per_invariant(tmp_path):
    _write_gate_config(tmp_path, {"schema": 1})

    assert runtime_probe.resolve_gate_mode(tmp_path) == "per-invariant"


def test_resolve_gate_mode_invalid_json_warns_and_is_per_invariant(tmp_path, capsys):
    path = tmp_path / "tools" / "config" / "runtime-gate.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    assert runtime_probe.resolve_gate_mode(tmp_path) == "per-invariant"
    assert "not valid JSON" in capsys.readouterr().err


def test_resolve_gate_mode_unsupported_value_is_per_invariant(tmp_path, capsys):
    _write_gate_config(tmp_path, {"schema": 1, "mode": "blockng"})

    assert runtime_probe.resolve_gate_mode(tmp_path) == "per-invariant"
    assert "is not supported" in capsys.readouterr().err


def test_gate_mode_maps_blocking_to_the_legacy_enforce(tmp_path):
    _write_gate_config(tmp_path, {"schema": 1, "mode": "blocking"})

    assert runtime_probe.gate_mode(tmp_path) == "enforce"


def test_load_invariants_defaults_a_schema_one_entry_to_advisory(tmp_path):
    _write_invariants(tmp_path, [{"id": "a", "probe": "probe-a"}], schema=1)

    loaded = runtime_probe.load_invariants(tmp_path)

    assert loaded == [{"id": "a", "probe": "probe-a", "enforcement": "advisory"}]


def test_load_invariants_rejects_an_unknown_enforcement(tmp_path):
    _write_invariants(
        tmp_path, [{"id": "a", "probe": "probe-a", "enforcement": "blockng"}]
    )

    with pytest.raises(runtime_probe.ProbeConfigError):
        runtime_probe.load_invariants(tmp_path)


def test_evaluate_per_invariant_blocks_on_a_blocking_failure():
    invariants = [{"id": "a", "probe": "probe-a", "enforcement": "blocking"}]

    should_block, detail = runtime_probe.evaluate(
        _report(("probe-a", "fail")), invariants, "per-invariant"
    )

    assert should_block is True
    assert detail["blocking"] == ["probe-a"]
    assert detail["advisory"] == []


def test_evaluate_per_invariant_does_not_block_on_an_advisory_failure():
    invariants = [{"id": "b", "probe": "probe-b", "enforcement": "advisory"}]

    should_block, detail = runtime_probe.evaluate(
        _report(("probe-b", "fail")), invariants, "per-invariant"
    )

    assert should_block is False
    assert detail["blocking"] == []
    assert detail["advisory"] == ["probe-b"]


def test_evaluate_per_invariant_reports_an_unbacked_failure_as_advisory():
    should_block, detail = runtime_probe.evaluate(
        _report(("orphan", "fail")), [], "per-invariant"
    )

    assert should_block is False
    assert detail["advisory"] == ["orphan"]


def test_evaluate_advisory_mode_never_blocks_even_a_blocking_failure():
    invariants = [{"id": "a", "probe": "probe-a", "enforcement": "blocking"}]

    should_block, detail = runtime_probe.evaluate(
        _report(("probe-a", "fail")), invariants, "advisory"
    )

    assert should_block is False
    assert detail["advisory"] == ["probe-a"]


def test_evaluate_blocking_mode_blocks_any_failure():
    invariants = [{"id": "b", "probe": "probe-b", "enforcement": "advisory"}]

    should_block, detail = runtime_probe.evaluate(
        _report(("probe-b", "fail"), ("orphan", "fail")), invariants, "blocking"
    )

    assert should_block is True
    assert detail["blocking"] == ["probe-b", "orphan"]


def test_evaluate_ignores_a_passing_probe():
    invariants = [{"id": "a", "probe": "probe-a", "enforcement": "blocking"}]

    should_block, detail = runtime_probe.evaluate(
        _report(("probe-a", "pass")), invariants, "per-invariant"
    )

    assert should_block is False
    assert detail["failures"] == []


def test_gate_exits_one_when_a_blocking_invariant_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        runtime_probe, "current_index_tree", lambda *a, **k: "fixed1234"
    )
    _write_map(tmp_path, {"tier-gate": _feature(_probe("boom", "raise SystemExit(3)"))})
    _write_invariants(
        tmp_path, [{"id": "i", "probe": "boom", "enforcement": "blocking"}]
    )

    assert runtime_probe.main(["--root", str(tmp_path), "--gate"]) == 1
    assert runtime_probe.read_report(tmp_path, "fixed1234") is not None
    assert "blocking probe failure(s)" in capsys.readouterr().err


def test_gate_exits_zero_when_only_an_advisory_invariant_fails(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        runtime_probe, "current_index_tree", lambda *a, **k: "fixed1234"
    )
    _write_map(tmp_path, {"tier-gate": _feature(_probe("boom", "raise SystemExit(3)"))})
    _write_invariants(
        tmp_path, [{"id": "i", "probe": "boom", "enforcement": "advisory"}]
    )

    assert runtime_probe.main(["--root", str(tmp_path), "--gate"]) == 0
    assert runtime_probe.ADVISORY_MARKER in capsys.readouterr().err


def test_gate_exits_zero_when_every_probe_passes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        runtime_probe, "current_index_tree", lambda *a, **k: "fixed1234"
    )
    _write_map(tmp_path, {"tier-gate": _feature(_probe("ok", "raise SystemExit(0)"))})
    _write_invariants(tmp_path, [{"id": "i", "probe": "ok", "enforcement": "blocking"}])

    assert runtime_probe.main(["--root", str(tmp_path), "--gate"]) == 0
    assert runtime_probe.ADVISORY_MARKER not in capsys.readouterr().err


def test_plain_run_without_gate_still_exits_one_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(
        runtime_probe, "current_index_tree", lambda *a, **k: "fixed1234"
    )
    _write_map(tmp_path, {"tier-gate": _feature(_probe("boom", "raise SystemExit(3)"))})
    _write_invariants(
        tmp_path, [{"id": "i", "probe": "boom", "enforcement": "advisory"}]
    )

    assert runtime_probe.main(["--root", str(tmp_path)]) == 1
