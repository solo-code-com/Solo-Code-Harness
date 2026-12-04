"""Tests for tools/check_lint_budget.py — the S/BLE ratchet.

The gate exists because `ruff check .` reports "All checks passed" while
security findings sit in the tree: `.ruff.toml`'s `select` omits the `S` and
`BLE` families, and `.ruff.toml` is protected config. So these tests care most
about the two ways such a gate fails silently -- counting wrong, and passing
when it should fail.
"""

from __future__ import annotations

import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import check_lint_budget as budget  # noqa: E402

# --- load_budget -------------------------------------------------------------


def test_load_budget_reads_max_findings(tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps({"maxFindings": 12}), encoding="utf-8")
    assert budget.load_budget(f) == 12


@pytest.mark.parametrize(
    "payload",
    [
        {},  # key absent
        {"maxFindings": -1},  # negative
        {"maxFindings": "12"},  # string, not int
        {"maxFindings": 1.5},  # float
        {"maxFindings": True},  # bool is an int subclass -- must still fail
    ],
)
def test_load_budget_rejects_malformed(tmp_path, payload):
    """A budget that silently defaults to a large number is a gate that passes
    for the wrong reason, so every malformed shape must raise."""
    f = tmp_path / "b.json"
    f.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        budget.load_budget(f)


def test_load_budget_raises_on_missing_file(tmp_path):
    with pytest.raises(OSError):
        budget.load_budget(tmp_path / "absent.json")


# --- count_findings ----------------------------------------------------------


def test_count_findings_counts_one_line_per_finding(tmp_path):
    """The default `full` output format adds source-context lines, which
    counted 381 for the same 38 findings. One line per finding is the whole
    contract of this function."""
    src = tmp_path / "m.py"
    src.write_text(
        "import subprocess\n"
        "def f():\n"
        "    try:\n"
        "        subprocess.run(['ls'])\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )

    count, raw = budget.count_findings(tmp_path)

    non_empty = [ln for ln in raw.splitlines() if ln.strip()]
    assert count == len(non_empty)
    assert count > 0, raw
    # Every line must be a finding, i.e. carry a rule code -- not context.
    assert all(":" in ln for ln in non_empty), raw


def test_count_findings_ignores_test_asserts(tmp_path):
    """S101 flags every `assert`, of which this repo has ~324 in pytest files.
    Counting them would add noise that can never reach zero."""
    src = tmp_path / "t.py"
    src.write_text("def test_x():\n    assert True\n", encoding="utf-8")

    count, raw = budget.count_findings(tmp_path)

    assert count == 0, raw


def test_count_findings_sees_rules_absent_from_ruff_toml(tmp_path):
    """The reason this gate exists: these findings are invisible to
    `ruff check .` because `select` omits their families."""
    src = tmp_path / "m.py"
    src.write_text(
        "def f():\n    try:\n        pass\n    except Exception:\n        return 1\n",
        encoding="utf-8",
    )

    _, raw = budget.count_findings(tmp_path)

    assert "BLE001" in raw, raw


def test_count_findings_zero_on_clean_tree(tmp_path):
    (tmp_path / "m.py").write_text("x = 1\n", encoding="utf-8")
    count, raw = budget.count_findings(tmp_path)
    assert count == 0, raw


def test_count_findings_uses_the_root_ruff_configuration(tmp_path):
    """Fixture config files must not change the repository-wide lint budget."""
    (tmp_path / ".ruff.toml").write_text("{}", encoding="utf-8")
    (tmp_path / "m.py").write_text("x = 1\n", encoding="utf-8")

    count, raw = budget.count_findings(tmp_path)

    assert (count, raw) == (0, "")


def test_count_findings_raises_when_ruff_itself_fails(monkeypatch):
    """ruff exits 1 on findings, which is the expected case. Anything above that
    is a broken invocation (bad config, unusable CLI), and counting it as zero
    findings would turn the gate into a pass for the wrong reason."""

    def failing_run(*_a, **_k):
        return subprocess.CompletedProcess(
            args=[], returncode=2, stdout="", stderr="error: bad config"
        )

    monkeypatch.setattr(budget.subprocess, "run", failing_run)

    with pytest.raises(RuntimeError, match="bad config"):
        budget.count_findings(ROOT)


# --- main (the ratchet itself) -----------------------------------------------


def _patch(monkeypatch, actual, budget_value):
    monkeypatch.setattr(budget, "count_findings", lambda *a, **k: (actual, ""))
    monkeypatch.setattr(budget, "harness_scope", lambda *a, **k: None)
    monkeypatch.setattr(budget, "load_budget", lambda *a, **k: budget_value)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py"])


def test_main_fails_when_over_budget(monkeypatch, capsys):
    """The one behaviour that makes this a gate rather than a report."""
    _patch(monkeypatch, actual=40, budget_value=39)
    assert budget.main() == 1
    assert "over budget" in capsys.readouterr().out


def test_main_passes_at_budget(monkeypatch, capsys):
    _patch(monkeypatch, actual=39, budget_value=39)
    assert budget.main() == 0
    assert "At budget" in capsys.readouterr().out


def test_main_passes_under_budget_and_asks_for_a_ratchet(monkeypatch, capsys):
    """Under budget must not just pass quietly: an un-lowered budget lets the
    gain be silently lost the next time someone adds a finding."""
    _patch(monkeypatch, actual=30, budget_value=39)
    assert budget.main() == 0
    out = capsys.readouterr().out
    assert "Lower maxFindings to 30" in out


def test_main_fails_on_malformed_budget(monkeypatch, capsys):
    def boom(*a, **k):
        raise ValueError("bad budget")

    monkeypatch.setattr(budget, "load_budget", boom)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py"])
    assert budget.main() == 1
    assert "bad budget" in capsys.readouterr().out


def test_main_help_flag(monkeypatch, capsys):
    """--help prints usage docstring, exits 0, and does NOT call count_findings()."""

    def boom(*a, **k):
        raise AssertionError(
            "expensive linter path count_findings() must not be called on --help"
        )

    monkeypatch.setattr(budget, "count_findings", boom)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py", "--help"])
    assert budget.main() == 0
    out = capsys.readouterr().out
    assert "Lint Budget" in out
    assert "--list" in out


def test_main_short_help_flag(monkeypatch, capsys):
    """-h prints usage docstring, exits 0, and does NOT call count_findings()."""

    def boom(*a, **k):
        raise AssertionError(
            "expensive linter path count_findings() must not be called on -h"
        )

    monkeypatch.setattr(budget, "count_findings", boom)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py", "-h"])
    assert budget.main() == 0
    out = capsys.readouterr().out
    assert "Lint Budget" in out


def test_main_list_prints_the_findings(monkeypatch, capsys):
    """--list is the remediation the failure message points at, so it must show
    the findings ruff actually produced."""
    monkeypatch.setattr(
        budget, "count_findings", lambda *a, **k: (1, "m.py:1:1: S603 subprocess")
    )
    monkeypatch.setattr(budget, "harness_scope", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py", "--list"])

    assert budget.main() == 0
    assert "S603" in capsys.readouterr().out


def test_main_list_says_so_when_there_is_nothing_to_show(monkeypatch, capsys):
    monkeypatch.setattr(budget, "count_findings", lambda *a, **k: (0, ""))
    monkeypatch.setattr(budget, "harness_scope", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py", "--list"])

    assert budget.main() == 0
    assert "(no findings)" in capsys.readouterr().out


def test_main_skips_when_ruff_is_not_installed(monkeypatch, capsys):
    """No ruff means the families were never checked; the gate must say so
    instead of silently reporting a clean tree."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py"])

    assert budget.main() == 0
    assert "[SKIP] lint budget: ruff not installed on PATH" in capsys.readouterr().out


def test_main_fails_when_counting_raises(monkeypatch, capsys):
    """A counter that raises (ruff broken, unreadable config) is a failed gate,
    not an empty finding list."""

    def boom(*a, **k):
        raise RuntimeError("ruff failed: bad config")

    monkeypatch.setattr(budget, "load_budget", lambda *a, **k: 39)
    monkeypatch.setattr(budget, "count_findings", boom)
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/ruff")
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py"])

    assert budget.main() == 1
    assert "ruff failed: bad config" in capsys.readouterr().out


def test_module_entry_point_exits_with_the_main_status(monkeypatch, capsys):
    """`if __name__ == "__main__"` must exit with main()'s status rather than
    falling off the end and exiting 0 whatever the budget said."""
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(
            str(ROOT / "tools" / "check_lint_budget.py"), run_name="__main__"
        )

    assert excinfo.value.code == 0
    assert "Lint Budget" in capsys.readouterr().out


# --- scope -------------------------------------------------------------------


def _lock(tmp_path, mode, paths=()):
    body = "".join(f'    "{p}",\n' for p in paths)
    (tmp_path / ".harness.lock").write_text(
        f'[harness]\nmode = "{mode}"\n\n[shared_files]\npaths = [\n{body}]\n',
        encoding="utf-8",
    )


def test_a_root_lock_keeps_the_whole_tree_in_scope(tmp_path):
    _lock(tmp_path, "root", ["tools/a.py"])
    assert budget.harness_scope(tmp_path) is None


def test_a_missing_lock_falls_back_to_the_whole_tree(tmp_path):
    assert budget.harness_scope(tmp_path) is None


def test_a_malformed_paths_block_falls_back_to_the_whole_tree(tmp_path):
    (tmp_path / ".harness.lock").write_text(
        '[harness]\nmode = "target"\n[shared_files]\npaths = "oops"\n',
        encoding="utf-8",
    )
    assert budget.harness_scope(tmp_path) is None


def test_a_target_scope_is_the_declared_python_that_exists(tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tools" / "notes.md").write_text("x\n", encoding="utf-8")
    _lock(tmp_path, "target", ["tools/a.py", "tools/notes.md", "tools/missing.py"])

    assert budget.harness_scope(tmp_path) == [tmp_path / "tools" / "a.py"]


def test_force_returns_the_declared_set_in_root_mode(tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _lock(tmp_path, "root", ["tools/a.py"])

    assert budget.harness_scope(tmp_path) is None
    assert budget.harness_scope(tmp_path, force=True) == [tmp_path / "tools" / "a.py"]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], "auto"),
        (["--list", "--scope", "all"], "all"),
        (["--scope=harness"], "harness"),
    ],
)
def test_scope_mode_reads_both_forms(argv, expected):
    assert budget.scope_mode(argv) == expected


@pytest.mark.parametrize("argv", [["--scope", "everything"], ["--scope="], ["--scope"]])
def test_scope_mode_rejects_an_unknown_or_missing_value(argv):
    with pytest.raises(SystemExit, match="--scope must be one of"):
        budget.scope_mode(argv)


def test_count_findings_with_an_empty_scope_never_runs_ruff(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("ruff must not run for an empty scope")

    monkeypatch.setattr(budget.subprocess, "run", boom)
    assert budget.count_findings(tmp_path, []) == (0, "")


def test_count_findings_passes_the_scope_instead_of_the_root(tmp_path, monkeypatch):
    captured = {}

    def fake_run(argv, **_kwargs):
        captured["argv"] = argv
        return subprocess.CompletedProcess(
            args=argv, returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr(budget.subprocess, "run", fake_run)
    first, second = tmp_path / "a.py", tmp_path / "b.py"

    budget.count_findings(tmp_path, [first, second])

    assert captured["argv"][-2:] == [str(first), str(second)]
    assert str(tmp_path) not in captured["argv"]


def test_count_findings_without_a_scope_checks_the_root(tmp_path, monkeypatch):
    captured = {}

    def fake_run(argv, **_kwargs):
        captured["argv"] = argv
        return subprocess.CompletedProcess(
            args=argv, returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr(budget.subprocess, "run", fake_run)

    budget.count_findings(tmp_path)

    assert captured["argv"][-1] == str(tmp_path)


def test_a_target_scope_ignores_the_project_own_code(tmp_path):
    """The defect: a project's blind except used to fail the harness budget."""
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "project.py").write_text(
        "def f():\n    try:\n        pass\n    except Exception:\n        return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "clean.py").write_text("x = 1\n", encoding="utf-8")
    _lock(tmp_path, "target", ["tools/clean.py"])

    scoped = budget.harness_scope(tmp_path)
    assert budget.count_findings(tmp_path, scoped)[0] == 0
    assert budget.count_findings(tmp_path)[0] == 1


def test_main_scope_all_checks_the_whole_tree(monkeypatch, capsys):
    def never(*_a, **_k):
        raise AssertionError("harness_scope must not be called for --scope all")

    monkeypatch.setattr(budget, "harness_scope", never)
    monkeypatch.setattr(budget, "count_findings", lambda *a, **k: (22, ""))
    monkeypatch.setattr(budget, "load_budget", lambda *a, **k: 22)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py", "--scope", "all"])

    assert budget.main() == 0
    assert "whole tree" in capsys.readouterr().out


def test_main_scope_harness_forces_the_declared_set(monkeypatch, capsys):
    seen = {}

    def fake_scope(root, *, force=False):
        seen["force"] = force
        return [root / "a.py"]

    monkeypatch.setattr(budget, "harness_scope", fake_scope)
    monkeypatch.setattr(budget, "count_findings", lambda *a, **k: (19, ""))
    monkeypatch.setattr(budget, "load_budget", lambda *a, **k: 22)
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py", "--scope", "harness"])

    assert budget.main() == 0
    assert seen["force"] is True
    assert "in the harness files" in capsys.readouterr().out


def test_main_does_not_ask_a_target_to_lower_the_budget(monkeypatch, capsys):
    monkeypatch.setattr(budget, "count_findings", lambda *a, **k: (19, ""))
    monkeypatch.setattr(budget, "load_budget", lambda *a, **k: 22)
    monkeypatch.setattr(budget, "harness_scope", lambda *a, **k: [ROOT / "a.py"])
    monkeypatch.setattr(sys, "argv", ["check_lint_budget.py"])

    assert budget.main() == 0
    out = capsys.readouterr().out
    assert "in the harness files" in out
    assert "Lower maxFindings" not in out


# --- the shipped budget ------------------------------------------------------


def test_shipped_budget_matches_reality():
    """Guards against the budget and the tree drifting apart -- a budget set
    well above the real count is a gate that can never fail."""
    actual, raw = budget.count_findings(ROOT)
    shipped = budget.load_budget()
    assert actual <= shipped, f"{actual} findings vs budget {shipped}:\n{raw}"
    assert actual == shipped, (
        f"budget is {shipped} but only {actual} findings remain -- "
        f"lower maxFindings to {actual}"
    )
