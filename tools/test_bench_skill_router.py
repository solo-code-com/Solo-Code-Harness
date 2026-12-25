#!/usr/bin/env python3
"""
Bench skill router tests
========================
Offline coverage for tools/bench_skill_router.py -- percentiles, judging
rules, table and threshold printing, and main(). Prompts and the index are
injected so every test runs a handful of real route() calls.

Usage:
    python -m pytest tools/test_bench_skill_router.py -v
"""

from __future__ import annotations

import itertools
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import pytest  # noqa: E402

from tools import bench_skill_router as bsr  # noqa: E402


def _index():
    return {
        "skills": [
            {
                "id": "alpha",
                "description": "alpha beta",
                "keywords": ["alpha", "beta"],
            },
            {
                "id": "beta",
                "description": "beta gamma",
                "keywords": ["beta", "gamma"],
            },
        ]
    }


def _fake_clock(monkeypatch):
    ticks = itertools.count(0.0, 0.0005)
    monkeypatch.setattr(
        bsr, "time", types.SimpleNamespace(perf_counter=lambda: next(ticks))
    )


def test_percentile_is_nearest_rank():
    assert bsr._percentile([], 0.95) == 0.0
    assert bsr._percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.50) == 3.0
    assert bsr._percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.95) == 5.0


def test_ids_caps_at_top_three():
    assert bsr._ids({"skills": []}) == []
    assert bsr._ids(
        {
            "skills": [
                {"id": "a"},
                {"id": "b"},
                {"id": "c"},
                {"id": "d"},
            ]
        }
    ) == ["a", "b", "c"]


def test_recall_counts_expected_ids_in_top_three():
    assert bsr._recall([], ["a"]) == 0.0
    assert bsr._recall(["a", "b"], ["a", "z"]) == 0.5
    assert bsr._recall(["a", "b"], ["a", "b", "c"]) == 1.0


@pytest.mark.parametrize(
    ("entry", "ids", "expected"),
    [
        ({"group": "single", "expect": ["a"]}, ["a", "b"], True),
        ({"group": "single", "expect": ["a"]}, ["b"], False),
        ({"group": "multi", "expect": ["a", "b"]}, ["a", "b", "c"], True),
        ({"group": "multi", "expect": ["a", "b"]}, ["a"], False),
        ({"group": "negative", "expect": []}, [], True),
        ({"group": "negative", "expect": []}, ["a"], False),
        ({"group": "ambiguous", "expect": ["a", "b"]}, ["b"], True),
        ({"group": "ambiguous", "expect": ["a", "b"]}, ["c"], False),
    ],
)
def test_judge_group_rules(entry, ids, expected):
    assert bsr._judge(entry, ids) is expected


def test_run_routes_every_prompt_for_each_repetition(monkeypatch):
    monkeypatch.setattr(
        bsr,
        "PROMPTS",
        [
            {"prompt": "alpha", "expect": ["alpha"], "group": "single"},
            {"prompt": "qqq zzz", "expect": [], "group": "negative"},
        ],
    )
    monkeypatch.setattr(bsr, "REPETITIONS", 2)
    _fake_clock(monkeypatch)

    results, latencies, hints = bsr._run(_index())

    assert len(results) == 2
    assert len(latencies) == 4
    assert len(hints) == 2
    assert results[0]["mode"] == "top1"
    assert results[0]["skills"][0]["id"] == "alpha"
    assert results[1]["mode"] == "none"
    assert "no skill matched" in hints[1]
    assert all(latency >= 0.0 for latency in latencies)


def test_fmt_renders_nan_and_rates():
    assert bsr._fmt(float("nan")) == "-"
    assert bsr._fmt(0.5) == "0.500"


def test_print_group_table_reports_failures(monkeypatch, capsys):
    monkeypatch.setattr(
        bsr,
        "PROMPTS",
        [
            {"prompt": "p1", "expect": ["alpha"], "group": "single"},
            {"prompt": "p2", "expect": ["beta"], "group": "multi"},
            {"prompt": "p3", "expect": [], "group": "negative"},
            {"prompt": "p4", "expect": ["alpha", "beta"], "group": "ambiguous"},
        ],
    )
    results = [
        {"skills": [{"id": "alpha"}], "hint": "hi", "mode": "top1"},
        {"skills": [{"id": "alpha"}], "hint": "", "mode": "top1"},
        {"skills": [], "hint": "none", "mode": "none"},
        {"skills": [{"id": "beta"}], "hint": "b", "mode": "top1"},
    ]

    failures = bsr._print_group_table(results)

    out = capsys.readouterr().out
    assert "single" in out
    assert "multi" in out
    assert "negative" in out
    assert "ambiguous" in out
    assert failures == ["[multi] 'p2' expected ['beta'] got ['alpha'] (top1)"]


def test_print_group_table_passes_clean_run(monkeypatch, capsys):
    monkeypatch.setattr(
        bsr,
        "PROMPTS",
        [
            {"prompt": "alpha", "expect": ["alpha"], "group": "single"},
            {"prompt": "beta", "expect": ["beta"], "group": "multi"},
        ],
    )
    results = [
        {"skills": [{"id": "alpha"}], "hint": "hi", "mode": "top1"},
        {"skills": [{"id": "beta"}], "hint": "yo", "mode": "top1"},
    ]

    failures = bsr._print_group_table(results)

    assert failures == []
    out = capsys.readouterr().out
    assert "single" in out
    assert "multi" in out


def test_print_thresholds_reports_pass_and_fail(capsys):
    assert bsr._print_thresholds(1.0, 0.9, 0.9, 0) is True
    assert "PASS" in capsys.readouterr().out

    assert bsr._print_thresholds(20.0, 0.5, 0.5, 2) is False
    assert "FAIL" in capsys.readouterr().out


def test_main_returns_one_without_index(monkeypatch, capsys):
    monkeypatch.setattr(bsr.skill_index, "read", lambda: None)

    code = bsr.main()

    assert code == 1
    assert "No usable .kilo/skill-index.json" in capsys.readouterr().out


def test_main_passes_all_thresholds(monkeypatch, capsys):
    monkeypatch.setattr(bsr.skill_index, "read", _index)
    monkeypatch.setattr(
        bsr,
        "PROMPTS",
        [
            {"prompt": "alpha", "expect": ["alpha"], "group": "single"},
            {"prompt": "beta", "expect": ["alpha", "beta"], "group": "multi"},
            {"prompt": "ppp", "expect": [], "group": "negative"},
            {"prompt": "alpha", "expect": ["alpha"], "group": "ambiguous"},
        ],
    )
    monkeypatch.setattr(bsr, "REPETITIONS", 1)
    _fake_clock(monkeypatch)

    code = bsr.main()

    assert code == 0
    out = capsys.readouterr().out
    assert "No failing prompts." in out
    assert "Latency over 4 calls (1 x 4 prompts):" in out
    assert "Hint tokens: mean " in out
    assert "Negative prompts returning a skill: 0/1" in out


def test_main_reports_failing_prompt_and_threshold(monkeypatch, capsys):
    monkeypatch.setattr(bsr.skill_index, "read", _index)
    monkeypatch.setattr(
        bsr,
        "PROMPTS",
        [
            {"prompt": "alpha", "expect": ["beta"], "group": "single"},
            {"prompt": "beta", "expect": ["alpha", "beta"], "group": "multi"},
            {"prompt": "qqq zzz", "expect": [], "group": "negative"},
        ],
    )
    monkeypatch.setattr(bsr, "REPETITIONS", 1)
    _fake_clock(monkeypatch)

    code = bsr.main()

    assert code == 1
    out = capsys.readouterr().out
    assert "Failing prompts:" in out
    assert "[single] 'alpha' expected ['beta'] got ['alpha'] (top1)" in out
    assert "FAIL" in out
