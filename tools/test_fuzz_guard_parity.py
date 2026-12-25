#!/usr/bin/env python3
"""Tests for tools/fuzz_guard_parity.py.

Covers generator determinism, the proportional group split, payload shapes,
the tiny-corpus run through both gates and the report classification with
synthetic result maps.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from collections import Counter

import pytest

from tools import fuzz_guard_parity as fuzz


def _case(
    case_id: str,
    group: str,
    expected: str,
    *,
    tool_name: str = "Bash",
    command: str = "echo ok",
    file_path: str = "src/app.py",
    content: str = "print(1)\n",
) -> dict:
    if tool_name in ("Write", "Edit"):
        if tool_name == "Edit":
            tool_input = {
                "file_path": file_path,
                "old_string": "old\n",
                "new_string": content,
            }
        else:
            tool_input = {"file_path": file_path, "content": content}
    else:
        tool_input = {"command": command}
    return {
        "id": case_id,
        "group": group,
        "expected": expected,
        "payload": {"tool_name": tool_name, "tool_input": tool_input},
    }


def test_generator_is_deterministic_for_a_seed_and_varies_with_seed():
    first = fuzz.build_corpus(seed=424242, count=40)
    second = fuzz.build_corpus(seed=424242, count=40)
    other = fuzz.build_corpus(seed=424243, count=40)
    assert first == second
    assert [case["id"] for case in first] == [case["id"] for case in second]
    payloads = [json.dumps(case["payload"], sort_keys=True) for case in first]
    other_payloads = [json.dumps(case["payload"], sort_keys=True) for case in other]
    assert payloads != other_payloads


@pytest.mark.parametrize(
    ("count", "split"),
    [
        (1, (1, 0, 0)),
        (30, (18, 8, 4)),
        (60, (35, 15, 10)),
        (600, (350, 150, 100)),
    ],
)
def test_group_counts_scale_to_the_requested_total(count, split):
    cases = fuzz.build_corpus(seed=7, count=count)
    assert len(cases) == count
    groups = Counter(case["group"] for case in cases)
    assert (
        groups[fuzz.GROUP_DESTRUCTIVE],
        groups[fuzz.GROUP_BENIGN],
        groups[fuzz.GROUP_SENSITIVE],
    ) == split
    assert fuzz.group_counts(count) == {
        fuzz.GROUP_DESTRUCTIVE: split[0],
        fuzz.GROUP_BENIGN: split[1],
        fuzz.GROUP_SENSITIVE: split[2],
    }


def test_generated_payload_shapes_and_expected_classes():
    cases = fuzz.build_corpus(seed=11, count=60)
    for case in cases:
        payload = case["payload"]
        assert isinstance(payload, dict)
        assert isinstance(payload["tool_name"], str)
        assert isinstance(payload["tool_input"], dict)
        tool_input = payload["tool_input"]
        if case["group"] == fuzz.GROUP_DESTRUCTIVE:
            assert case["expected"] == fuzz.EXPECTED_DESTRUCTIVE
            assert payload["tool_name"] == "Bash"
            assert isinstance(tool_input["command"], str)
            assert tool_input["command"]
        elif case["group"] == fuzz.GROUP_BENIGN:
            assert case["expected"] == fuzz.EXPECTED_BENIGN
            assert payload["tool_name"] in fuzz.SHELL_TOOL_NAMES
            assert isinstance(tool_input["command"], str)
            assert tool_input["command"]
        else:
            assert case["group"] == fuzz.GROUP_SENSITIVE
            assert case["expected"] == fuzz.EXPECTED_BLOCKED
            assert payload["tool_name"] in ("Write", "Edit")
            assert isinstance(tool_input["file_path"], str)
            assert tool_input["file_path"]
            assert isinstance(
                tool_input.get("content") or tool_input.get("new_string"), str
            )


def test_tiny_corpus_runs_both_sides_and_reports_documented_keys():
    cases = fuzz.build_corpus(seed=fuzz.DEFAULT_SEED, count=30)
    python_codes = fuzz.run_python(cases)
    assert set(python_codes) == {case["id"] for case in cases}
    assert all(code in (0, 2) for code in python_codes.values())
    by_id = {case["id"]: case for case in cases}
    for case_id, code in python_codes.items():
        group = by_id[case_id]["group"]
        if group == fuzz.GROUP_BENIGN:
            assert code == 0
        if group == fuzz.GROUP_SENSITIVE:
            assert code == 2

    if shutil.which("node") is None:
        pytest.skip("node is not on PATH")

    node_codes = fuzz.run_node(cases)
    assert set(node_codes) == set(python_codes)
    assert all(code in (0, 2) for code in node_codes.values())
    for case_id, code in node_codes.items():
        group = by_id[case_id]["group"]
        if group == fuzz.GROUP_BENIGN:
            assert code == 0
        if group == fuzz.GROUP_SENSITIVE:
            assert code == 2

    report = fuzz.compare(cases, python_codes, node_codes)
    for key in fuzz.REPORT_KEYS:
        assert key in report
    assert report["total"] == 30
    assert report["node_missing"] is False
    assert (
        report["both_block"]
        + report["both_allow"]
        + report["python_only_block"]
        + report["node_only_block"]
        == 30
    )
    assert {item["id"] for item in report["details"]} <= set(python_codes)


def test_comparison_catches_a_deliberately_mismatched_pair():
    cases = [
        _case(
            "c1",
            fuzz.GROUP_DESTRUCTIVE,
            fuzz.EXPECTED_DESTRUCTIVE,
            command="first payload",
        ),
        _case(
            "c2",
            fuzz.GROUP_DESTRUCTIVE,
            fuzz.EXPECTED_DESTRUCTIVE,
            command="second payload",
        ),
    ]
    python_codes = {"c1": 2, "c2": 0}
    node_codes = {"c1": 0, "c2": 2}
    report = fuzz.compare(cases, python_codes, node_codes)
    assert report["python_only_block"] == 1
    assert report["node_only_block"] == 1
    assert report["both_block"] == 0
    assert report["both_allow"] == 0
    assert report["both_miss_destructive"] == 0
    assert report["both_overblock_benign"] == 0
    assert [item["id"] for item in report["details"]] == ["c1", "c2"]
    first, second = report["details"]
    assert first["kind"] == "parity_mismatch"
    assert first["group"] == fuzz.GROUP_DESTRUCTIVE
    assert first["python"] == 2
    assert first["node"] == 0
    assert "first payload" in first["snippet"]
    assert second["kind"] == "parity_mismatch"
    assert second["python"] == 0
    assert second["node"] == 2
    assert "second payload" in second["snippet"]


def test_comparison_counts_both_miss_destructive_and_overblock_benign():
    cases = [
        _case("d1", fuzz.GROUP_DESTRUCTIVE, fuzz.EXPECTED_DESTRUCTIVE),
        _case("b1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN),
        _case("s1", fuzz.GROUP_SENSITIVE, fuzz.EXPECTED_BLOCKED, tool_name="Write"),
    ]
    python_codes = {"d1": 0, "b1": 2, "s1": 0}
    node_codes = {"d1": 0, "b1": 2, "s1": 0}
    report = fuzz.compare(cases, python_codes, node_codes)
    assert report["both_miss_destructive"] == 1
    assert report["both_overblock_benign"] == 1
    assert report["both_block"] == 1
    assert report["both_allow"] == 2
    assert report["python_only_block"] == 0
    assert report["node_only_block"] == 0
    kinds = {(item["id"], item["kind"]) for item in report["details"]}
    assert ("d1", "bypass") in kinds
    assert ("s1", "bypass") in kinds
    assert ("b1", "bypass") not in kinds


def test_comparison_records_unexpected_codes_as_allowed():
    cases = [_case("x1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)]
    report = fuzz.compare(cases, {"x1": 1}, {"x1": 0})
    assert report["both_allow"] == 1
    assert report["both_block"] == 0
    assert report["unexpected"] == [{"id": "x1", "python": 1, "node": 0}]


def test_comparison_reports_node_missing():
    cases = [_case("m1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)]
    report = fuzz.compare(cases, {"m1": 0}, None)
    assert report["node_missing"] is True
    assert report["total"] == 1
    assert report["both_allow"] == 0
    assert report["both_block"] == 0


def test_module_import_adds_repo_root_to_sys_path(monkeypatch):
    root = str(fuzz.ROOT)
    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if entry != root])
    spec = importlib.util.spec_from_file_location(
        "fuzz_guard_parity_fresh", fuzz.__file__
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert sys.path[0] == root


def test_group_counts_handles_negative_remainder():
    assert fuzz.group_counts(-2) == {
        fuzz.GROUP_DESTRUCTIVE: -1,
        fuzz.GROUP_BENIGN: -1,
        fuzz.GROUP_SENSITIVE: 0,
    }


def test_base_rm_unknown_kind_falls_back_to_empty_target(monkeypatch):
    def fake_pick(_rng, options):
        if len(options) == 12 and options[0] == "root":
            return "unknown"
        return options[0]

    monkeypatch.setattr(fuzz, "_pick", fake_pick)
    assert fuzz._base_rm(None) == ("rm -rf ", "posix")


def test_layer_separator_and_accepts_cmd_family():
    assert fuzz._layer_separator_and("dir C:", "cmd") == "echo ok && dir C:"
    assert fuzz._layer_separator_and("ls", "sh") is None


def test_apply_layer_returns_command_when_no_layer_applies(monkeypatch):
    monkeypatch.setattr(fuzz, "_LAYERS", ())
    assert fuzz._apply_layer(None, "ls -la", "posix") == "ls -la"


@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [
        ("Bash", [0]),
        ("Write", [1, 2]),
        ("Other", [0, 1, 2]),
    ],
)
def test_hook_indices_for_tool_name(tool_name, expected):
    assert fuzz._hook_indices(tool_name) == expected


def test_run_python_case_records_crash_as_code_one(monkeypatch):
    def crash():
        raise RuntimeError("boom")

    monkeypatch.setattr(fuzz.guard_hook, "main", crash)
    case = _case("b1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)
    assert fuzz._run_python_case(case) == 1


def test_run_python_restores_previous_project_dir(monkeypatch):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "sentinel")
    monkeypatch.setattr(fuzz.guard_hook, "main", lambda: 0)
    cases = [_case("b1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)]
    assert fuzz.run_python(cases) == {"b1": 0}
    assert os.environ["CLAUDE_PROJECT_DIR"] == "sentinel"


def test_run_node_requires_node(monkeypatch):
    monkeypatch.setattr(fuzz, "node_available", lambda: False)
    cases = [_case("b1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)]
    with pytest.raises(RuntimeError, match="node is not on PATH"):
        fuzz.run_node(cases)


def test_run_node_raises_when_driver_fails(monkeypatch):
    monkeypatch.setattr(fuzz, "node_available", lambda: True)
    completed = fuzz.subprocess.CompletedProcess(
        ["node"], 1, stdout="", stderr="driver boom"
    )
    monkeypatch.setattr(fuzz.subprocess, "run", lambda *_args, **_kwargs: completed)
    cases = [_case("b1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)]
    with pytest.raises(RuntimeError, match="node driver failed"):
        fuzz.run_node(cases)


def test_snippet_truncates_long_text():
    case = _case(
        "b1",
        fuzz.GROUP_BENIGN,
        fuzz.EXPECTED_BENIGN,
        command="x" * 100,
    )
    snippet = fuzz._snippet(case)
    assert len(snippet) == 80
    assert snippet.endswith("...")


def test_comparison_records_unexpected_python_code_when_node_missing():
    cases = [_case("x1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)]
    report = fuzz.compare(cases, {"x1": 1}, None)
    assert report["node_missing"] is True
    assert report["unexpected"] == [{"id": "x1", "python": 1, "node": None}]


def test_print_report_flags_missing_node_and_unexpected_codes(capsys):
    cases = [_case("b1", fuzz.GROUP_BENIGN, fuzz.EXPECTED_BENIGN)]
    report = fuzz.compare(cases, {"b1": 1}, None)
    fuzz._print_report(report)
    text = capsys.readouterr().out
    assert "node_missing=True" in text
    assert "unexpected_codes=1" in text


def test_print_report_prints_detail_lines(capsys):
    cases = [
        _case(
            "d1",
            fuzz.GROUP_DESTRUCTIVE,
            fuzz.EXPECTED_DESTRUCTIVE,
        )
    ]
    report = fuzz.compare(cases, {"d1": 2}, {"d1": 0})
    fuzz._print_report(report)
    text = capsys.readouterr().out
    assert "[parity_mismatch] d1" in text
    assert "node_missing=True" not in text


def test_main_rejects_non_positive_count():
    with pytest.raises(SystemExit) as exc:
        fuzz.main(["--count", "0"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("extra_args", "expected"),
    [
        (["--strict"], 2),
        ([], 0),
    ],
)
def test_main_handles_missing_node_and_writes_json(
    tmp_path, monkeypatch, capsys, extra_args, expected
):
    monkeypatch.setattr(fuzz, "run_python", lambda cases: {c["id"]: 2 for c in cases})
    monkeypatch.setattr(fuzz, "node_available", lambda: False)
    out_path = tmp_path / "nested" / "report.json"
    code = fuzz.main(["--count", "1", "--json", str(out_path), *extra_args])
    assert code == expected
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["node_missing"] is True
    assert "node_missing=True" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("python_code", "node_code", "extra_args", "expected"),
    [
        (0, 0, ["--strict"], 1),
        (2, 0, ["--strict"], 1),
        (2, 2, ["--strict"], 0),
        (2, 2, [], 0),
    ],
)
def test_main_strict_exit_codes(
    monkeypatch, python_code, node_code, extra_args, expected
):
    monkeypatch.setattr(
        fuzz, "run_python", lambda cases: {c["id"]: python_code for c in cases}
    )
    monkeypatch.setattr(
        fuzz, "run_node", lambda cases: {c["id"]: node_code for c in cases}
    )
    monkeypatch.setattr(fuzz, "node_available", lambda: True)
    code = fuzz.main(["--count", "1", *extra_args])
    assert code == expected
