#!/usr/bin/env python3
"""Tests for tools/mutate_security.py.

The mutation engine is what measures whether the guard tests can see a weakened
guard, so the operators, the skip rules and the isolated runner each get pinned
here. The end-to-end test builds a tiny repository in tmp_path and proves one
mutant is killed, one survives and the original tree is byte-identical after
the run.

Usage:
    python -m pytest tools/test_mutate_security.py -q
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import mutate_security  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _by_operator(source: str, operator: str) -> list[mutate_security.Mutant]:
    return [
        mutant
        for mutant in mutate_security.generate_mutants(source, "tools/sample.py")
        if mutant.operator == operator
    ]


# --- mutation operators ----------------------------------------------------


def test_cmp_flip_flips_each_comparison_operator():
    pairs = (
        ("a == b", "a != b"),
        ("a != b", "a == b"),
        ("a < b", "a <= b"),
        ("a <= b", "a < b"),
        ("a > b", "a >= b"),
        ("a >= b", "a > b"),
        ("a is b", "a is not b"),
        ("a is not b", "a is b"),
        ("a in b", "a not in b"),
        ("a not in b", "a in b"),
    )
    for expression, expected in pairs:
        mutants = _by_operator(f"result = {expression}\n", "cmp_flip")
        assert len(mutants) == 1, expression
        assert f"result = {expected}" in mutants[0].source


def test_bool_flip_toggles_constants_and_boolean_operators():
    source = "a = True\nb = False\nc = a and b\n"
    mutants = _by_operator(source, "bool_flip")
    sources = [mutant.source for mutant in mutants]
    assert len(mutants) == 3
    assert any("a = False\nb = False" in text for text in sources)
    assert any("b = True" in text for text in sources)
    assert any("c = a or b" in text for text in sources)


def test_const_flip_nudges_numbers_and_empties_strings():
    source = 'COUNT = 3\nNAME = "hello"\nTOTAL = 2.5\n'
    mutants = _by_operator(source, "const_flip")
    sources = [mutant.source for mutant in mutants]
    assert len(mutants) == 3
    assert any("COUNT = 4" in text for text in sources)
    assert any("NAME = ''" in text for text in sources)
    assert any("TOTAL = 3.5" in text for text in sources)


def test_deny_neuter_replaces_deny_and_exits_with_pass():
    source = (
        "import sys\n"
        "def deny(msg):\n"
        "    return msg\n"
        "def guard(ok, reason):\n"
        "    if not ok:\n"
        "        deny(reason)\n"
        "        policy.deny('x')\n"
        "        sys.exit(2)\n"
        "    raise SystemExit(1)\n"
    )
    mutants = _by_operator(source, "deny_neuter")
    sources = [mutant.source for mutant in mutants]
    assert len(mutants) == 4
    assert any("deny(reason)" not in text and "policy.deny" in text for text in sources)
    assert any("policy.deny" not in text for text in sources)
    assert any("sys.exit(2)" not in text for text in sources)
    assert any("raise SystemExit(1)" not in text for text in sources)
    assert all("pass" in text for text in sources)
    assert all("def deny(msg):" in text for text in sources)


def test_boundary_nudge_only_touches_integers_inside_compare():
    source = "limit = 5\ndef ok(x):\n    return 1 <= x < 10\n"
    mutants = _by_operator(source, "boundary_nudge")
    sources = [mutant.source for mutant in mutants]
    assert len(mutants) == 2
    assert any("2 <= x < 10" in text for text in sources)
    assert any("1 <= x < 11" in text for text in sources)
    assert all("limit = 5" in text for text in sources)


def test_guard_branch_drop_replaces_if_body_with_pass():
    source = "def guard(x):\n    if x > 0:\n        return 1\n    return 2\n"
    mutants = _by_operator(source, "guard_branch_drop")
    assert len(mutants) == 1
    assert "pass" in mutants[0].source
    assert "return 1" not in mutants[0].source
    assert "return 2" in mutants[0].source


# --- skip rules and ids ----------------------------------------------------


def test_docstrings_are_never_mutated():
    source = (
        '"""Module doc 42 and "text"."""\n'
        "class C:\n"
        '    """Class doc 7."""\n'
        "    def method(self):\n"
        '        """Method doc 9."""\n'
        "        return 1\n"
    )
    mutants = mutate_security.generate_mutants(source, "tools/sample.py")
    assert len(mutants) == 1
    assert mutants[0].operator == "const_flip"
    assert "return 2" in mutants[0].source
    for fragment in ("Module doc 42", "Class doc 7", "Method doc 9"):
        assert fragment in mutants[0].source


def test_annotations_are_never_mutated():
    source = (
        "from typing import Literal\n"
        'def f(x: "MyType" = 1) -> Literal[3]:\n'
        "    y: Literal[True] = 2\n"
        "    return x and True\n"
    )
    mutants = mutate_security.generate_mutants(source, "tools/sample.py")
    assert len([m for m in mutants if m.operator == "bool_flip"]) == 2
    for mutant in mutants:
        assert "'MyType'" in mutant.source
        assert "Literal[3]" in mutant.source
        assert "Literal[True]" in mutant.source


def test_main_guard_is_never_mutated():
    source = 'import sys\nVALUE = 5\nif __name__ == "__main__":\n    sys.exit(main())\n'
    mutants = mutate_security.generate_mutants(source, "tools/sample.py")
    assert len(mutants) == 1
    mutant = mutants[0]
    assert mutant.operator == "const_flip"
    assert "VALUE = 6" in mutant.source
    assert "__name__ ==" in mutant.source
    assert "sys.exit(main())" in mutant.source


def test_ids_are_deterministic_and_unique():
    source = "def f(a, b):\n    return a == b == a and b and True\n"
    first = mutate_security.generate_mutants(source, "tools/sample.py")
    second = mutate_security.generate_mutants(source, "tools/sample.py")
    assert [m.id for m in first] == [m.id for m in second]
    assert len({m.id for m in first}) == len(first)
    for mutant in first:
        assert mutant.id == (
            f"{mutant.file}:{mutant.line}:{mutant.operator}:{mutant.occurrence}"
        )
    cmp_mutants = [m for m in first if m.operator == "cmp_flip"]
    assert [m.occurrence for m in cmp_mutants] == [0, 1]


# --- end-to-end isolation --------------------------------------------------


def test_end_to_end_runs_in_copy_and_leaves_original_intact(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    _write(tools / "__init__.py", "")
    _write(
        tools / "tiny.py",
        'MESSAGE = "hello"\n\n\ndef double(x):\n    return x * 2\n',
    )
    _write(
        tools / "test_tiny.py",
        "from tools import tiny\n\n\ndef test_double():\n"
        "    assert tiny.double(2) == 4\n",
    )
    _write(
        tools / "test_adversarial_harness.py",
        "def test_placeholder():\n    assert True\n",
    )
    monkeypatch.setattr(
        mutate_security,
        "select_tests",
        lambda target: [
            "tools/test_tiny.py",
            "tools/test_adversarial_harness.py",
        ],
    )

    source = (tools / "tiny.py").read_text(encoding="utf-8")
    mutants = mutate_security.generate_mutants(source, "tools/tiny.py")
    assert len(mutants) == 2

    tracked = (tools / "tiny.py", tools / "test_tiny.py")
    before_hashes = {
        path.relative_to(tmp_path).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in tracked
    }
    temp_dir = Path(tempfile.gettempdir())
    before_temps = set(temp_dir.glob(mutate_security.TEMP_PREFIX + "*"))

    results = mutate_security.run_mutants(mutants, root=tmp_path, timeout=60, workers=1)

    after_temps = set(temp_dir.glob(mutate_security.TEMP_PREFIX + "*"))
    assert after_temps == before_temps
    for path in tracked:
        key = path.relative_to(tmp_path).as_posix()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == before_hashes[key]

    report = mutate_security.build_report(results)
    assert report["total"] == 2
    assert report["killed"] == 1
    assert report["survived"] == 1
    assert report["timeout"] == 0
    assert report["error"] == 0
    assert len(report["survivors"]) == 1
    assert report["survivors"][0]["operator"] == "const_flip"
    assert report["survivors"][0]["line"] == 1


# --- deterministic stratified sampling ------------------------------------

_SAMPLE_SOURCE = (
    "def guard(a, b):\n"
    "    if a == b and True:\n"
    "        if a > 3:\n"
    "            deny('x')\n"
    "            deny('y')\n"
    "    return 1 == 2\n"
    "def deny(msg):\n"
    "    return msg\n"
)


def test_limit_sampling_same_seed_yields_identical_ids():
    first = mutate_security.generate_mutants(
        _SAMPLE_SOURCE, "tools/sample.py", limit=6, seed=7
    )
    second = mutate_security.generate_mutants(
        _SAMPLE_SOURCE, "tools/sample.py", limit=6, seed=7
    )
    assert [m.id for m in first] == [m.id for m in second]


def test_limit_sampling_different_seed_changes_selection():
    first = mutate_security.generate_mutants(
        _SAMPLE_SOURCE, "tools/sample.py", limit=6, seed=7
    )
    second = mutate_security.generate_mutants(
        _SAMPLE_SOURCE, "tools/sample.py", limit=6, seed=8
    )
    assert {m.id for m in first} != {m.id for m in second}


def test_limit_sampling_covers_all_six_operators():
    mutants = mutate_security.generate_mutants(
        _SAMPLE_SOURCE, "tools/sample.py", limit=6, seed=7
    )
    assert len(mutants) == 6
    assert {m.operator for m in mutants} == set(mutate_security.OPERATORS)


def test_limit_zero_keeps_all_mutants_in_order():
    all_mutants = mutate_security.generate_mutants(_SAMPLE_SOURCE, "tools/sample.py")
    zero = mutate_security.generate_mutants(
        _SAMPLE_SOURCE, "tools/sample.py", limit=0, seed=7
    )
    assert [m.id for m in zero] == [m.id for m in all_mutants]


def test_report_lists_timeouts_and_detected_pct():
    killed = mutate_security.Mutant(
        "tools/sample.py:1:cmp_flip:0",
        "tools/sample.py",
        1,
        "cmp_flip",
        0,
        "if a == b:",
        "source",
    )
    timed_out = mutate_security.Mutant(
        "tools/sample.py:2:const_flip:0",
        "tools/sample.py",
        2,
        "const_flip",
        0,
        "LIMIT = 5",
        "source",
    )
    report = mutate_security.build_report([(killed, "killed"), (timed_out, "timeout")])
    assert report["kill_rate_pct"] == 50.0
    assert report["detected_pct"] == 100.0
    assert report["timeouts"] == [
        {
            "id": "tools/sample.py:2:const_flip:0",
            "file": "tools/sample.py",
            "line": 2,
            "operator": "const_flip",
            "snippet": "LIMIT = 5",
        }
    ]


# --- two-stage fast-fail ---------------------------------------------------


def test_stage_one_mapping_for_six_targets():
    expected = {
        "tools/guard_hook.py": [
            "tools/test_guard.py",
            "tools/test_claude_guard.py",
        ],
        "tools/guard_rules.py": [
            "tools/test_guard.py",
            "tools/test_claude_guard.py",
        ],
        "tools/protected_state.py": ["tools/test_protected_state.py"],
        "tools/control_paths.py": ["tools/test_control_paths.py"],
        "tools/post_run_checks.py": ["tools/test_post_run_checks.py"],
        "tools/review_receipt.py": ["tools/test_review_receipt.py"],
    }
    for target, files in expected.items():
        assert mutate_security.stage_one_tests(target) == files
    assert mutate_security.stage_one_tests("tools/unmapped.py") == []


def test_survived_stage_one_runs_stage_two(tmp_path, monkeypatch):
    source = 'MESSAGE = "hello"\n'
    _write(tmp_path / "tools" / "tiny.py", source)
    mutant = mutate_security.generate_mutants(source, "tools/tiny.py")[0]
    calls: list[list[str]] = []

    def fake_runner(copy_root, tests, timeout):
        calls.append(list(tests))
        return "survived"

    monkeypatch.setattr(mutate_security, "_run_pytest", fake_runner)
    outcome = mutate_security.run_mutant(
        mutant,
        root=tmp_path,
        tests=["tools/test_tiny.py"],
        timeout=60,
        stage2_tests=["tools/test_adversarial_harness.py"],
    )
    assert outcome == "survived"
    assert calls == [
        ["tools/test_tiny.py"],
        ["tools/test_adversarial_harness.py"],
    ]


def test_stage_one_kill_skips_stage_two(tmp_path, monkeypatch):
    source = 'MESSAGE = "hello"\n'
    _write(tmp_path / "tools" / "tiny.py", source)
    mutant = mutate_security.generate_mutants(source, "tools/tiny.py")[0]
    calls: list[list[str]] = []

    def fake_runner(copy_root, tests, timeout):
        calls.append(list(tests))
        return "killed"

    monkeypatch.setattr(mutate_security, "_run_pytest", fake_runner)
    outcome = mutate_security.run_mutant(
        mutant,
        root=tmp_path,
        tests=["tools/test_tiny.py"],
        timeout=60,
        stage2_tests=["tools/test_adversarial_harness.py"],
    )
    assert outcome == "killed"
    assert calls == [["tools/test_tiny.py"]]


def test_stage_split_excludes_stage_one_from_stage_two(monkeypatch):
    selected = [
        "tools/test_guard.py",
        "tools/test_claude_guard.py",
        "tools/test_adversarial_harness.py",
    ]
    monkeypatch.setattr(mutate_security, "select_tests", lambda target: list(selected))
    stage1, stage2 = mutate_security._stage_tests("tools/guard_hook.py")
    assert stage1 == ["tools/test_guard.py", "tools/test_claude_guard.py"]
    assert stage2 == ["tools/test_adversarial_harness.py"]


# --- CLI, reporting and remaining edge paths -------------------------------


def test_module_import_adds_repo_root_to_sys_path(monkeypatch):
    monkeypatch.setattr(
        sys, "path", [entry for entry in sys.path if entry != str(ROOT)]
    )
    spec = importlib.util.spec_from_file_location(
        "mutate_security_fresh", mutate_security.__file__
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert sys.path[0] == str(ROOT)


def test_main_guard_rejects_chained_comparison():
    tree = ast.parse("if a == b == c:\n    pass\n")
    assert mutate_security._is_main_guard(tree.body[0]) is False


def test_apply_site_rejects_unknown_operator():
    site = {"operator": "nope", "path": (), "op_index": 0}
    with pytest.raises(ValueError, match="unknown operator"):
        mutate_security._apply_site("x = 1\n", site)


def test_limit_above_mutant_count_keeps_full_list():
    all_mutants = mutate_security.generate_mutants(_SAMPLE_SOURCE, "tools/sample.py")
    sampled = mutate_security.generate_mutants(
        _SAMPLE_SOURCE,
        "tools/sample.py",
        limit=len(all_mutants) + 5,
        seed=1,
    )
    assert [m.id for m in sampled] == [m.id for m in all_mutants]


def test_limit_round_robins_past_an_exhausted_operator_group():
    sampled = mutate_security.generate_mutants(
        _SAMPLE_SOURCE, "tools/sample.py", limit=13, seed=7
    )
    assert len(sampled) == 13


def test_select_tests_includes_adversarial_suite_sorted():
    selected = mutate_security.select_tests("tools/guard_hook.py")
    assert selected == sorted(set(selected))
    assert "tools/test_adversarial_harness.py" in selected
    assert "tools/test_guard.py" in selected


@pytest.mark.parametrize(
    ("returncode", "output", "expected"),
    [
        (0, "", "survived"),
        (1, "1 failed", "killed"),
        (2, "1 FAILED", "killed"),
        (2, "collection error", "error"),
        (3, "", "error"),
    ],
)
def test_classify_maps_pytest_exit_codes(returncode, output, expected):
    assert mutate_security._classify(returncode, output) == expected


def test_run_pytest_maps_timeout_exception(tmp_path, monkeypatch):
    def raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="pytest", timeout=1)

    monkeypatch.setattr(mutate_security.subprocess, "run", raise_timeout)
    outcome = mutate_security._run_pytest(tmp_path, ["tools/test_x.py"], 1.0)
    assert outcome == "timeout"


def test_run_mutant_without_tests_returns_error(tmp_path):
    source = 'MESSAGE = "hello"\n'
    mutant = mutate_security.generate_mutants(source, "tools/tiny.py")[0]
    outcome = mutate_security.run_mutant(mutant, root=tmp_path, tests=[], timeout=60)
    assert outcome == "error"


def test_run_mutant_copy_failure_returns_error(tmp_path):
    source = 'MESSAGE = "hello"\n'
    mutant = mutate_security.generate_mutants(source, "tools/tiny.py")[0]
    outcome = mutate_security.run_mutant(
        mutant,
        root=tmp_path / "missing",
        tests=["tools/test_tiny.py"],
        timeout=60,
    )
    assert outcome == "error"


def test_run_mutants_empty_list_returns_empty():
    assert mutate_security.run_mutants([]) == []


def test_run_mutants_parallel_preserves_order(tmp_path, monkeypatch):
    source = "A = 1\nB = 2\n"
    mutants = mutate_security.generate_mutants(source, "tools/tiny.py")
    monkeypatch.setattr(
        mutate_security, "_stage_tests", lambda target: (["tools/t.py"], [])
    )
    monkeypatch.setattr(
        mutate_security,
        "run_mutant",
        lambda mutant, root, tests, timeout, stage2_tests=None: "killed",
    )
    results = mutate_security.run_mutants(mutants, root=tmp_path, timeout=60, workers=2)
    assert [mutant.id for mutant, _ in results] == [mutant.id for mutant in mutants]
    assert [outcome for _, outcome in results] == ["killed", "killed"]


def _mutant(line: int, operator: str, snippet: str) -> mutate_security.Mutant:
    return mutate_security.Mutant(
        f"tools/sample.py:{line}:{operator}:0",
        "tools/sample.py",
        line,
        operator,
        0,
        snippet,
        "source",
    )


def test_print_summary_prints_timeouts_and_survivors(capsys):
    results = [
        (_mutant(1, "cmp_flip", "if a == b:"), "killed"),
        (_mutant(2, "const_flip", "LIMIT = 5"), "survived"),
        (_mutant(3, "bool_flip", "FLAG = True"), "timeout"),
        (_mutant(4, "deny_neuter", "deny('x')"), "error"),
    ]
    report = mutate_security.build_report(results)
    mutate_security._print_summary(results, report, 95.0)
    out = capsys.readouterr().out
    assert "kill rate: 25.00%" in out
    assert "detected: 50.00%" in out
    assert "timeouts: tools/sample.py:3:bool_flip:0" in out
    assert "tools/sample.py:2:const_flip:0  LIMIT = 5" in out


def test_print_summary_prints_none_for_empty_sections(capsys):
    report = mutate_security.build_report([])
    mutate_security._print_summary([], report, 95.0)
    out = capsys.readouterr().out
    assert "timeouts: (none)" in out
    assert "  (none)" in out


def test_normalise_target_relative_absolute_and_outside(tmp_path):
    root = tmp_path / "repo"
    inside = root / "tools" / "guard_hook.py"
    outside = tmp_path / "other" / "x.py"
    assert (
        mutate_security._normalise_target("tools/guard_hook.py", root)
        == "tools/guard_hook.py"
    )
    assert mutate_security._normalise_target(str(inside), root) == "tools/guard_hook.py"
    assert mutate_security._normalise_target(str(outside), root) == outside.as_posix()


@pytest.mark.parametrize(
    ("outcome", "min_kill_rate", "expected"),
    [
        ("killed", 95.0, 0),
        ("survived", 95.0, 1),
    ],
)
def test_main_prints_report_writes_json_and_sets_exit_code(
    tmp_path, monkeypatch, capsys, outcome, min_kill_rate, expected
):
    _write(tmp_path / "tools" / "tiny.py", 'MESSAGE = "hello"\n')
    monkeypatch.setattr(mutate_security, "ROOT", tmp_path)
    monkeypatch.setattr(
        mutate_security,
        "run_mutants",
        lambda mutants, root, timeout, workers: [
            (mutant, outcome) for mutant in mutants
        ],
    )
    json_path = tmp_path / "report.json"
    code = mutate_security.main(
        [
            "--file",
            "tools/tiny.py",
            "--workers",
            "1",
            "--timeout",
            "1",
            "--min-kill-rate",
            str(min_kill_rate),
            "--json",
            str(json_path),
        ]
    )
    assert code == expected
    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert report["total"] == 1
    out = capsys.readouterr().out
    assert "survived:" in out


@pytest.mark.parametrize(
    "argv",
    [
        ["--workers", "0"],
        ["--limit", "-1"],
        ["--timeout", "0"],
    ],
)
def test_main_rejects_invalid_arguments(argv):
    with pytest.raises(SystemExit) as exc:
        mutate_security.main(argv)
    assert exc.value.code == 2


def test_main_skips_unreadable_and_unparseable_targets(tmp_path, monkeypatch, capsys):
    _write(tmp_path / "tools" / "broken.py", "def broken(:\n")
    monkeypatch.setattr(mutate_security, "ROOT", tmp_path)
    monkeypatch.setattr(
        mutate_security,
        "run_mutants",
        lambda mutants, root, timeout, workers: [],
    )
    code = mutate_security.main(
        [
            "--file",
            "tools/missing.py",
            "--file",
            "tools/broken.py",
            "--min-kill-rate",
            "0",
        ]
    )
    assert code == 0
    err = capsys.readouterr().err
    assert "cannot read tools/missing.py" in err
    assert "cannot parse tools/broken.py" in err
