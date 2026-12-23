"""Tests for tools/coverage_gate.py — per-file coverage ratchet."""

from __future__ import annotations

import json
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import coverage_gate  # noqa: E402


def _p(module: str) -> str:
    """A tools path assembled at runtime.

    `_literal_paths()` records every "tools/*.py" string literal in a test file as a
    dependency edge, so a literal change-set path here would make this file an
    importer of a module it only names. Joining the parts keeps the literal out of
    the AST.
    """
    return "tools" + "/" + module


def test_main_help_flag(monkeypatch, capsys):
    """--help should print docstring usage and exit 0 without running coverage."""
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--help"])
    assert coverage_gate.main() == 0
    out = capsys.readouterr().out
    assert "Coverage Gate" in out
    assert "--update" in out


def test_main_short_help_flag(monkeypatch, capsys):
    """-h should print docstring usage and exit 0 without running coverage."""
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "-h"])
    assert coverage_gate.main() == 0
    out = capsys.readouterr().out
    assert "Coverage Gate" in out


def test_load_budget_missing_file(tmp_path):
    """Missing budget file returns an empty dict -- not None.

    The old bare `return` made this None despite the docstring promising an
    empty dict. The test pinned that: it asserted `is None`, so `--report`'s
    `set(budget.keys())` raised AttributeError on a first run and nothing
    caught it.
    """
    result = coverage_gate.load_budget(tmp_path / "nonexistent.json")
    assert result == {}
    assert list(result.keys()) == []


def test_load_budget_valid(tmp_path):
    """Valid budget JSON loads as one section per platform."""
    bfile = tmp_path / "budget.json"
    bfile.write_text(
        json.dumps({"platforms": {"win32": {"tools/deploy.py": 85.5}}}),
        encoding="utf-8",
    )
    loaded = coverage_gate.load_budget(bfile)
    assert loaded == {"win32": {"tools/deploy.py": 85.5}}


def test_load_budget_malformed(tmp_path):
    """Malformed budget JSON raises ValueError."""
    bfile = tmp_path / "budget.json"
    bfile.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed budget file"):
        coverage_gate.load_budget(bfile)


def test_check_ratchet_maintained():
    """Ratchet passes when all files maintain coverage."""
    budget = {sys.platform: {"a.py": 80.0, "b.py": 90.0}}
    current = {"a.py": 80.0, "b.py": 95.0}
    passed, violations = coverage_gate.check_ratchet(budget, current)
    assert passed is True
    assert violations == []


def test_check_ratchet_decreased():
    """Ratchet fails when coverage drops below budget."""
    budget = {sys.platform: {"a.py": 80.0, "b.py": 90.0}}
    current = {"a.py": 75.0, "b.py": 90.0}
    passed, violations = coverage_gate.check_ratchet(budget, current)
    assert passed is False
    assert len(violations) == 1
    assert "a.py: 80.0% -> 75.0%" in violations[0]


def test_runtime_copy_without_tests_is_skipped(tmp_path, monkeypatch, capsys):
    """A deployed target has no harness tests, so the baselines cannot apply: skip, do not fail.

    Measured on a real target: 40-odd files reported 0.0% because deploy.py excludes test_*.py by
    policy, and the gate failed while the project was fine.
    """
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "agent_scope.py").write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py"])

    assert coverage_gate.main() == 0
    out = capsys.readouterr().out
    assert "[SKIP]" in out
    assert "deployed runtime copy" in out


def test_harness_tests_present_detects_both_checkouts(tmp_path):
    """The guard itself must not fire in this repo, which does ship the tests."""
    assert coverage_gate.harness_tests_present(ROOT) is True
    (tmp_path / "tools").mkdir()
    assert coverage_gate.harness_tests_present(tmp_path) is False


def test_run_coverage_normalises_native_separators(tmp_path, monkeypatch):
    """coverage.py keys arrive with the OS separator; they must come back POSIX.

    coverage.py writes relative paths when run from ROOT, so the fallback in
    run_coverage() is what CI exercises. On Windows that produced
    `tools\\coverage_gate.py`, which matched none of the committed budget keys and
    read every file as 0.0% (CI run 39726010702). On POSIX the native form is
    already POSIX, so the assertion holds there too.
    """
    coverage_json = tmp_path / "coverage.json"
    native_key = str(Path("tools", "coverage_gate.py"))

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            return _Proc()
        coverage_json.write_text(
            json.dumps({"files": {native_key: {"summary": {"percent_covered": 87.5}}}}),
            encoding="utf-8",
        )
        return _Proc()

    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    result = coverage_gate.run_coverage()

    assert result == {"tools/coverage_gate.py": 87.5}
    assert all("\\" not in key for key in result)


def test_check_ratchet_reports_path_mismatch_not_mass_regressions():
    """Most of the budget missing at once is a separator mismatch, not a regression.

    The old code reported every missing key as 0.0%, so a POSIX run against the
    Windows-separated budget emitted 120 violations instead of one diagnostic.
    """
    budget = {
        sys.platform: {
            "tools/a.py": 90.0,
            "tools/b.py": 90.0,
            "tools/c.py": 90.0,
            "tools/d.py": 90.0,
        },
    }
    current = {"tools/a.py": 95.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert "path mismatch: 3 of 4 budget entries are missing" in violations[0]
    assert "Windows vs POSIX separators" in violations[0]
    assert "--update" in violations[0]


def test_check_ratchet_single_regression_still_reported():
    """The mismatch guard must not swallow a genuine one-file drop."""
    budget = {
        sys.platform: {
            "tools/a.py": 80.0,
            "tools/b.py": 90.0,
            "tools/c.py": 70.0,
            "tools/d.py": 60.0,
            "tools/e.py": 50.0,
            "tools/f.py": 40.0,
        },
    }
    current = dict(budget[sys.platform])
    current["tools/a.py"] = 75.0

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert "tools/a.py: 80.0% -> 75.0%" in violations[0]


def test_check_ratchet_ignores_drop_in_exempt_live_api_file():
    """An exempt live-API file can drop without failing the ratchet.

    tools/test_e2e.py runs live API calls that skip on a provider timeout, so its
    coverage measures the network. Measured: 89.5% -> 87.2% with no test removed.
    """
    budget = {sys.platform: {"tools/test_e2e.py": 89.53}}
    current = {"tools/test_e2e.py": 87.2}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is True
    assert violations == []


def test_check_ratchet_still_reports_drop_in_non_exempt_file():
    """The exemption is one file wide: a normal file still fails on a drop."""
    budget = {
        sys.platform: {"tools/test_e2e.py": 89.53, "tools/coverage_gate.py": 50.0}
    }
    current = {"tools/test_e2e.py": 80.0, "tools/coverage_gate.py": 45.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert "tools/coverage_gate.py: 50.0% -> 45.0%" in violations[0]
    assert "tools/test_e2e.py" not in violations[0]


def test_update_does_not_write_exempt_file_into_budget(monkeypatch, capsys):
    """--update must not turn a live-API file's oscillation into a baseline.

    An entry already in the budget is preserved rather than deleted, but the run's
    new number never replaces it.
    """
    saved: dict[str, float] = {}
    monkeypatch.setattr(
        coverage_gate, "save_budget", lambda data, *a, **k: saved.update(data)
    )
    monkeypatch.setattr(
        coverage_gate, "collect_test_counts", lambda: {"tools/test_a.py": 2}
    )
    monkeypatch.setattr(coverage_gate, "load_budget", lambda: {})
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: {"tools/test_e2e.py": 87.2, "tools/coverage_gate.py": 50.0},
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--update"])

    assert coverage_gate.main() == 0
    assert saved == {"tools/coverage_gate.py": 50.0}
    out = capsys.readouterr().out
    assert "1 live-API file(s) not written to the budget" in out

    # An existing entry stays untouched: kept, not refreshed, not deleted.
    saved.clear()
    monkeypatch.setattr(
        coverage_gate,
        "load_budget",
        lambda: {sys.platform: {"tools/test_e2e.py": 89.53}},
    )

    assert coverage_gate.main() == 0
    assert saved == {"tools/coverage_gate.py": 50.0, "tools/test_e2e.py": 89.53}


def test_check_ratchet_flags_exempt_file_that_did_not_run():
    """An absent exempt file means deleted tests or a collection error, not a quiet pass."""
    budget = {
        sys.platform: {"tools/test_e2e.py": 89.53, "tools/coverage_gate.py": 50.0}
    }
    current = {"tools/coverage_gate.py": 50.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert (
        "tools/test_e2e.py is exempt from coverage, but it did not run at all"
        in violations[0]
    )
    assert "deleted tests, or a collection error?" in violations[0]


def test_update_drops_exempt_entry_when_file_did_not_run(monkeypatch):
    """--update must not carry an exempt baseline for a file missing from the run."""
    saved: dict[str, float] = {}
    monkeypatch.setattr(
        coverage_gate, "save_budget", lambda data, *a, **k: saved.update(data)
    )
    monkeypatch.setattr(
        coverage_gate, "collect_test_counts", lambda: {"tools/test_a.py": 2}
    )
    monkeypatch.setattr(
        coverage_gate,
        "load_budget",
        lambda: {sys.platform: {"tools/test_e2e.py": 89.53}},
    )
    monkeypatch.setattr(
        coverage_gate, "run_coverage", lambda: {"tools/coverage_gate.py": 50.0}
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--update"])

    assert coverage_gate.main() == 0
    assert saved == {"tools/coverage_gate.py": 50.0}


def test_update_keeps_exempt_entry_when_file_ran(monkeypatch):
    """A pre-existing exempt entry survives only while its file is present."""
    saved: dict[str, float] = {}
    monkeypatch.setattr(
        coverage_gate, "save_budget", lambda data, *a, **k: saved.update(data)
    )
    monkeypatch.setattr(
        coverage_gate, "collect_test_counts", lambda: {"tools/test_a.py": 2}
    )
    monkeypatch.setattr(
        coverage_gate,
        "load_budget",
        lambda: {sys.platform: {"tools/test_e2e.py": 89.53}},
    )
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: {"tools/test_e2e.py": 87.2, "tools/coverage_gate.py": 50.0},
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--update"])

    assert coverage_gate.main() == 0
    # The saved number is preserved, not refreshed from the live run.
    assert saved == {"tools/test_e2e.py": 89.53, "tools/coverage_gate.py": 50.0}


def test_check_ratchet_path_mismatch_still_reports_present_file_drop():
    """The diagnostic explains the missing majority; a present file's drop is still real."""
    budget = {
        sys.platform: {
            "tools/a.py": 90.0,
            "tools/b.py": 90.0,
            "tools/c.py": 90.0,
            "tools/d.py": 90.0,
        },
    }
    current = {"tools/a.py": 85.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 2
    assert "path mismatch: 3 of 4 budget entries are missing" in violations[0]
    assert "tools/a.py: 90.0% -> 85.0%" in violations[1]


def test_load_budget_old_shape_is_read_as_win32(tmp_path):
    """A budget written before platform scoping holds Windows numbers.

    Those entries were measured on Windows, so reading them as win32 keeps an old
    checkout working instead of enforcing them on a platform that cannot match.
    """
    bfile = tmp_path / "budget.json"
    bfile.write_text(json.dumps({"files": {"tools/deploy.py": 85.5}}), encoding="utf-8")

    assert coverage_gate.load_budget(bfile) == {"win32": {"tools/deploy.py": 85.5}}


def test_check_ratchet_enforces_the_current_platform_section():
    """This platform's section is the one compared, and a drop in it fails."""
    budget = {sys.platform: {"tools/a.py": 80.0}}

    passed, violations = coverage_gate.check_ratchet(budget, {"tools/a.py": 75.0})

    assert passed is False
    assert len(violations) == 1
    assert "tools/a.py: 80.0% -> 75.0%" in violations[0]


def test_missing_platform_baseline_skips_with_documented_message(
    tmp_path, monkeypatch, capsys
):
    """No section for this platform is a documented skip naming the enforced ones.

    The gate must skip before paying for a coverage run, and it must say which
    baselines do exist so the log tells a reader where the numbers came from.
    """
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "test_gate.py").write_text("x = 1\n", encoding="utf-8")
    other = "linux" if sys.platform != "linux" else "win32"
    bfile = tmp_path / "budget.json"
    bfile.write_text(
        json.dumps({"platforms": {other: {"tools/a.py": 90.0}}}), encoding="utf-8"
    )
    real_load = coverage_gate.load_budget

    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: pytest.fail("a missing baseline must skip before running coverage"),
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py"])

    assert coverage_gate.main() == 0
    out = capsys.readouterr().out
    assert f"[SKIP] no coverage baseline for {sys.platform}" in out
    assert f"baselines are: {other}." in out
    assert "Run --update on this platform to add one." in out


def test_update_writes_only_the_current_platform_section(tmp_path, monkeypatch):
    """--update replaces this platform's section and leaves every other one intact.

    Another platform's baselines were measured there; refreshing them from this
    run would replace numbers this platform cannot reproduce.
    """
    bfile = tmp_path / "budget.json"
    other = "linux" if sys.platform != "linux" else "win32"
    before = {"platforms": {other: {"tools/a.py": 71.0, "tools/b.py": 62.5}}}
    bfile.write_text(
        json.dumps(before, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    real_load = coverage_gate.load_budget
    real_save = coverage_gate.save_budget

    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate,
        "save_budget",
        lambda data, *a, **k: real_save(data, bfile, **k),
    )
    monkeypatch.setattr(coverage_gate, "run_coverage", lambda: {"tools/a.py": 88.0})
    monkeypatch.setattr(
        coverage_gate, "collect_test_counts", lambda: {"tools/test_a.py": 3}
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--update"])

    assert coverage_gate.main() == 0

    expected = {
        "platforms": {
            other: before["platforms"][other],
            sys.platform: {"tools/a.py": 88.0},
        },
        "test_counts": {sys.platform: {"tools/test_a.py": 3}},
    }
    assert bfile.read_text(encoding="utf-8") == (
        json.dumps(expected, indent=2, sort_keys=True) + "\n"
    )


def test_capture_emits_one_baseline_chunk_when_platform_is_missing(
    tmp_path, monkeypatch, capsys
):
    """A small section still carries the index/count header, so one parser reads both.

    The header is always `1/1`, never omitted for the single-chunk case: a consumer
    that splits on the index would otherwise have to special-case it.
    """
    bfile = tmp_path / "budget.json"
    other = "linux" if sys.platform != "linux" else "win32"
    bfile.write_text(
        json.dumps({"platforms": {other: {"tools/a.py": 90.0}}}), encoding="utf-8"
    )
    real_load = coverage_gate.load_budget

    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: {"tools/a.py": 61.0, "tools/test_e2e.py": 88.0},
    )
    # No counts on the fake platform: keep the emitted lines coverage-only.
    monkeypatch.setattr(coverage_gate, "collect_test_counts", lambda: {})
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--capture"])

    assert coverage_gate.main() == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines == [f'COVERAGE_BASELINE {sys.platform} 1/1 {{"tools/a.py":61.0}}']
    assert json.loads(lines[0].split(" ", 3)[3]) == {"tools/a.py": 61.0}


def _run_capture(tmp_path, monkeypatch, capsys, measured):
    """Run --capture against a budget that only knows another platform."""
    bfile = tmp_path / "budget.json"
    other = "linux" if sys.platform != "linux" else "win32"
    bfile.write_text(
        json.dumps({"platforms": {other: {"tools/a.py": 90.0}}}), encoding="utf-8"
    )
    real_load = coverage_gate.load_budget

    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(coverage_gate, "run_coverage", lambda: dict(measured))
    monkeypatch.setattr(coverage_gate, "collect_test_counts", lambda: {})
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--capture"])

    assert coverage_gate.main() == 0
    return capsys.readouterr().out.splitlines()


def test_capture_splits_a_large_section_into_contiguous_chunks(
    tmp_path, monkeypatch, capsys
):
    """The Linux baseline is 121 entries and did not fit one 4096-char annotation.

    Every emitted line must carry an index that runs 1..n with no gap, and joining
    the chunks in that order must parse back to the measured dict exactly.
    """
    measured = {f"tools/module_{index:03d}.py": 90.0 for index in range(200)}

    lines = _run_capture(tmp_path, monkeypatch, capsys, measured)

    pattern = re.compile(
        rf"^COVERAGE_BASELINE {re.escape(sys.platform)} (\d+)/(\d+) (.*)$"
    )
    assert len(lines) > 1
    parsed = [pattern.match(line) for line in lines]
    assert all(parsed), lines
    indexes = [int(match.group(1)) for match in parsed]
    counts = {int(match.group(2)) for match in parsed}
    assert indexes == list(range(1, len(lines) + 1))
    assert counts == {len(lines)}
    assert json.loads("".join(match.group(3) for match in parsed)) == measured


def test_capture_chunks_never_exceed_the_annotation_budget():
    """No chunk may reach the 4096-character annotation limit, prefix included."""
    measured = {f"tools/module_{index:03d}.py": 100.0 for index in range(200)}

    chunks = coverage_gate.chunk_baseline(measured)

    assert len(chunks) > 1
    assert max(len(chunk) for chunk in chunks) <= 3000
    assert json.loads("".join(chunks)) == measured


def test_capture_prints_nothing_when_platform_has_a_baseline(
    tmp_path, monkeypatch, capsys
):
    """Nothing to hand back: the platform already has a section, so stay quiet."""
    bfile = tmp_path / "budget.json"
    bfile.write_text(
        json.dumps(
            {
                "platforms": {sys.platform: {"tools/a.py": 90.0}},
                "test_counts": {sys.platform: {"tools/test_a.py": 4}},
            }
        ),
        encoding="utf-8",
    )
    real_load = coverage_gate.load_budget
    real_load_counts = coverage_gate.load_test_counts

    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate, "load_test_counts", lambda *a, **k: real_load_counts(bfile)
    )
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: pytest.fail("a platform with a baseline must not run coverage"),
    )
    monkeypatch.setattr(
        coverage_gate,
        "collect_test_counts",
        lambda: pytest.fail("a platform with counts must not collect tests"),
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--capture"])

    assert coverage_gate.main() == 0
    assert capsys.readouterr().out == ""


def test_force_capture_emits_baseline_even_when_platform_has_one(
    tmp_path, monkeypatch, capsys
):
    """A stale committed baseline must be re-measurable without deleting it.

    The linux baseline was captured before the code changed, so the ratchet failed
    and the plain --capture stayed silent because a baseline was present. Both
    spellings of the force flag re-emit the measured section.
    """
    bfile = tmp_path / "budget.json"
    bfile.write_text(
        json.dumps(
            {
                "platforms": {sys.platform: {"tools/a.py": 90.0}},
                "test_counts": {sys.platform: {"tools/test_a.py": 4}},
            }
        ),
        encoding="utf-8",
    )
    real_load = coverage_gate.load_budget
    real_load_counts = coverage_gate.load_test_counts

    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate, "load_test_counts", lambda *a, **k: real_load_counts(bfile)
    )
    monkeypatch.setattr(coverage_gate, "run_coverage", lambda: {"tools/a.py": 55.0})
    # Counts are already recorded, so a force re-capture must not collect again.
    monkeypatch.setattr(
        coverage_gate,
        "collect_test_counts",
        lambda: pytest.fail("a recorded test-count section must not be collected"),
    )

    expected = [f'COVERAGE_BASELINE {sys.platform} 1/1 {{"tools/a.py":55.0}}']
    for argv in (
        ["coverage_gate.py", "--force-capture"],
        ["coverage_gate.py", "--capture", "--force"],
    ):
        monkeypatch.setattr(sys, "argv", argv)

        assert coverage_gate.main() == 0
        assert capsys.readouterr().out.splitlines() == expected


def test_check_ratchet_ignores_drop_in_test_file():
    """A test file's coverage measures which tests ran here, not production code.

    Measured: tools/test_session_registry.py is 100% on a platform where all its
    tests run and 62.3% where a POSIX-only test skips, with nothing deleted.
    """
    budget = {sys.platform: {"tools/test_session_registry.py": 100.0}}
    current = {"tools/test_session_registry.py": 50.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is True
    assert violations == []


def test_check_ratchet_flags_test_file_that_did_not_run():
    """Not comparing a test file numerically must not make a deleted test file silent."""
    budget = {sys.platform: {"tools/test_session_registry.py": 100.0}}
    current: dict[str, float] = {}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert (
        "tools/test_session_registry.py is a test file, so its coverage is not compared"
        in violations[0]
    )
    assert "did not run at all" in violations[0]


def test_check_ratchet_still_reports_drop_in_production_module():
    """The test-file exclusion is one file kind wide: a production module still fails."""
    budget = {
        sys.platform: {
            "tools/test_session_registry.py": 100.0,
            "tools/session_registry.py": 92.1,
        },
    }
    current = {
        "tools/test_session_registry.py": 50.0,
        "tools/session_registry.py": 80.0,
    }

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert "tools/session_registry.py: 92.1% -> 80.0%" in violations[0]
    assert "tools/test_session_registry.py" not in violations[0]


def test_test_file_rule_uses_basename_not_directory():
    """A `test_` basename under `.github/scripts/` is still a test file for the ratchet.

    The rule is the basename, not the path: the gate must not treat a script under
    .github/scripts/ as production just because it lives outside tools/.
    """
    path = ".github/scripts/test_like_production.py"
    budget = {sys.platform: {path: 100.0}}

    passed, violations = coverage_gate.check_ratchet(budget, {path: 40.0})

    assert passed is True
    assert violations == []

    passed, violations = coverage_gate.check_ratchet(budget, {})

    assert passed is False
    assert len(violations) == 1
    assert f"{path} is a test file" in violations[0]


def test_check_ratchet_tolerates_a_sub_tolerance_drop_with_a_note():
    """A 0.9 point drop is measured noise, not a regression - but it stays visible.

    Measured on CI: .github/scripts/boundary_audit.py was 65.1% on the recorded
    linux baseline and 64.2% on the next enforcing run of the same commit.
    """
    budget = {sys.platform: {".github/scripts/boundary_audit.py": 65.1}}
    current = {".github/scripts/boundary_audit.py": 64.2}

    notes: list[str] = []
    passed, violations = coverage_gate.check_ratchet(budget, current, notes)

    assert passed is True
    assert violations == []
    assert len(notes) == 1
    assert (
        ".github/scripts/boundary_audit.py: 65.1% -> 64.2% (-0.9%, within tolerance)"
        in notes[0]
    )
    assert "[NOTE]" in notes[0]


def test_check_ratchet_fails_above_the_tolerance():
    """A 1.1 point drop is still a violation: the tolerance is not a free pass."""
    budget = {sys.platform: {"tools/garden.py": 85.1}}
    current = {"tools/garden.py": 84.0}

    notes: list[str] = []
    passed, violations = coverage_gate.check_ratchet(budget, current, notes)

    assert passed is False
    assert len(violations) == 1
    assert "tools/garden.py: 85.1% -> 84.0% (-1.1%)" in violations[0]
    assert notes == []


def test_save_budget_refuses_to_overwrite_a_malformed_file(tmp_path):
    """A malformed budget may still hold the other platforms: do not rewrite it.

    The old code swallowed the parse error and wrote this platform alone, silently
    destroying every sibling section.
    """
    bfile = tmp_path / "coverage-budget.json"
    original = '{"platforms": {"linux": {"tools/a.py": 90.0}'
    bfile.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="refusing to overwrite"):
        coverage_gate.save_budget({"tools/a.py": 88.0}, bfile)

    assert bfile.read_text(encoding="utf-8") == original


def test_update_fails_on_a_malformed_budget_without_writing(
    tmp_path, monkeypatch, capsys
):
    """--update must name the file and the parse error, and leave it alone."""
    bfile = tmp_path / "coverage-budget.json"
    original = '{"platforms": {"linux": {"tools/a.py": 90.0}'
    bfile.write_text(original, encoding="utf-8")
    real_load = coverage_gate.load_budget
    real_save = coverage_gate.save_budget

    monkeypatch.setattr(coverage_gate, "BUDGET_FILE", bfile)
    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate, "save_budget", lambda data, *a, **k: real_save(data, bfile)
    )
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: pytest.fail("a malformed budget must fail before the coverage run"),
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--update"])

    assert coverage_gate.main() == 1

    out = capsys.readouterr().out
    assert str(bfile) in out
    assert "Malformed budget file" in out
    assert bfile.read_text(encoding="utf-8") == original


def test_empty_platform_section_fails_instead_of_enforcing_nothing(
    tmp_path, monkeypatch, capsys
):
    """An empty section measures nothing, so [OK] would be a false guarantee."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "test_gate.py").write_text("x = 1\n", encoding="utf-8")
    bfile = tmp_path / "budget.json"
    bfile.write_text(json.dumps({"platforms": {sys.platform: {}}}), encoding="utf-8")
    real_load = coverage_gate.load_budget

    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: pytest.fail("an empty baseline must fail before running coverage"),
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py"])

    assert coverage_gate.main() == 1

    out = capsys.readouterr().out
    assert f"[FAIL] the baseline for {sys.platform} is empty" in out
    assert "run --update on this platform" in out


def test_collect_test_counts_parses_pytest_collect_only_output(monkeypatch):
    """One `path::test_name` line per collected test, keyed by the part before `::`.

    The trailing "N tests collected" summary has no `::`, so it must not appear as a
    file key - that was the only subtlety in parsing the -q output.
    """
    sample = (
        "tools/test_alpha.py::test_one\n"
        "tools/test_alpha.py::test_two\n"
        "tools/test_beta.py::test_three\n"
        "\n"
        "3 tests collected in 0.04s\n"
    )

    class _Proc:
        returncode = 0
        stdout = sample
        stderr = ""

    monkeypatch.setattr(coverage_gate.subprocess, "run", lambda *a, **k: _Proc())

    assert coverage_gate.collect_test_counts() == {
        "tools/test_alpha.py": 2,
        "tools/test_beta.py": 1,
    }


def test_check_test_counts_flags_deleted_tests_naming_both_numbers():
    """12 recorded, 9 collected: the count ratchet fails and names both numbers."""
    passed, violations = coverage_gate.check_test_counts(
        {"tools/test_x.py": 12}, {"tools/test_x.py": 9}
    )

    assert passed is False
    assert len(violations) == 1
    assert (
        "tools/test_x.py: 12 collected tests -> 9 (-3) - tests were deleted"
        in violations[0]
    )


def test_check_test_counts_accepts_the_same_count():
    """12 with 12 is the normal, unchanged case."""
    passed, violations = coverage_gate.check_test_counts(
        {"tools/test_x.py": 12}, {"tools/test_x.py": 12}
    )

    assert passed is True
    assert violations == []


def test_check_test_counts_accepts_more_tests():
    """12 with 15 is adding tests, which is never a regression."""
    passed, violations = coverage_gate.check_test_counts(
        {"tools/test_x.py": 12}, {"tools/test_x.py": 15}
    )

    assert passed is True
    assert violations == []


def test_check_test_counts_flags_a_recorded_file_that_collects_nothing():
    """A budgeted test file that now collects zero tests had its bodies deleted."""
    passed, violations = coverage_gate.check_test_counts({"tools/test_x.py": 12}, {})

    assert passed is False
    assert len(violations) == 1
    assert (
        "tools/test_x.py: 12 collected tests -> 0 (-12) - tests were deleted"
        in violations[0]
    )


def test_check_test_counts_notes_an_unconfigured_platform_without_failing():
    """No test_counts section is a documented note; coverage stays enforced."""
    notes: list[str] = []

    passed, violations = coverage_gate.check_test_counts(
        None, {"tools/test_x.py": 12}, notes
    )

    assert passed is True
    assert violations == []
    assert len(notes) == 1
    assert "[NOTE] test-count enforcement is not configured" in notes[0]
    assert "--update" in notes[0]


def test_check_ratchet_flags_test_file_collapsed_to_zero():
    """A test file whose bodies were deleted still runs but collapses to 0%.

    The count check catches a deleted test function; this catches a file whose
    bodies were emptied, which still collects and still appears in the run.
    """
    budget = {sys.platform: {"tools/test_session_registry.py": 100.0}}
    current = {"tools/test_session_registry.py": 0.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert "tools/test_session_registry.py: 100.0% -> 0.0%" in violations[0]
    assert "below the 20% test-file floor" in violations[0]


def test_check_ratchet_flags_test_file_below_the_floor():
    """15% is under the floor even though it is not zero: the bodies are gone."""
    budget = {sys.platform: {"tools/test_session_registry.py": 91.19}}
    current = {"tools/test_session_registry.py": 15.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert "tools/test_session_registry.py: 91.2% -> 15.0%" in violations[0]
    assert "test bodies were deleted, not skipped" in violations[0]


def test_check_ratchet_accepts_test_file_above_the_floor():
    """50% is the platform-skip swing the test-file exclusion still forgives."""
    budget = {sys.platform: {"tools/test_session_registry.py": 100.0}}
    current = {"tools/test_session_registry.py": 50.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is True
    assert violations == []


def test_check_ratchet_still_flags_production_collapse_to_zero():
    """The floor is test-file only: a production module keeps the 1.0 rule."""
    budget = {sys.platform: {"tools/session_registry.py": 90.0}}
    current = {"tools/session_registry.py": 0.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is False
    assert len(violations) == 1
    assert "tools/session_registry.py: 90.0% -> 0.0%" in violations[0]
    assert "test-file floor" not in violations[0]


def test_test_file_floor_does_not_touch_exempt_files():
    """RATCHET_EXEMPT is wider than the floor: an exempt file is never floored."""
    budget = {sys.platform: {"tools/test_e2e.py": 89.53}}
    current = {"tools/test_e2e.py": 0.0}

    passed, violations = coverage_gate.check_ratchet(budget, current)

    assert passed is True
    assert violations == []


def test_check_budget_paths_reports_single_missing_path(tmp_path):
    """A budget naming one nonexistent path reports exactly that path."""
    existing = tmp_path / "tools" / "present.py"
    existing.parent.mkdir(parents=True)
    existing.write_text("x = 1\n", encoding="utf-8")

    budget = {
        sys.platform: {
            "tools/present.py": 90.0,
            "tools/missing.py": 85.0,
        }
    }

    passed, violations = coverage_gate.check_budget_paths(budget, tmp_path)

    assert passed is False
    assert len(violations) == 1
    assert "tools/missing.py" in violations[0]
    assert "tools/present.py" not in violations[0]
    assert "remove the key or restore the file" in violations[0]


def test_check_budget_paths_passes_when_all_paths_exist(tmp_path):
    """A budget whose paths all exist on disk reports no violations."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "alpha.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "tools" / "beta.py").write_text("b = 2\n", encoding="utf-8")

    budget = {
        "linux": {"tools/alpha.py": 80.0},
        "win32": {"tools/alpha.py": 85.0, "tools/beta.py": 90.0},
    }

    passed, violations = coverage_gate.check_budget_paths(budget, tmp_path)

    assert passed is True
    assert violations == []


def test_check_budget_paths_reports_linux_stale_key_on_win32(tmp_path, monkeypatch):
    """A stale key in linux is reported on win32: existence is repo-wide."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "real.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")

    budget = {
        "win32": {"tools/real.py": 90.0},
        "linux": {"tools/real.py": 88.0, "tools/claude_guard_compat.py": 90.0},
    }

    passed, violations = coverage_gate.check_budget_paths(budget, tmp_path)

    assert passed is False
    assert len(violations) == 1
    assert "linux" in violations[0]
    assert "tools/claude_guard_compat.py" in violations[0]


def test_main_fails_before_coverage_when_budget_has_stale_key(
    tmp_path, monkeypatch, capsys
):
    """Enforce mode prints stale keys + summary and exits 1 without running coverage."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "test_gate.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tools" / "real.py").write_text("y = 2\n", encoding="utf-8")
    bfile = tmp_path / "budget.json"
    bfile.write_text(
        json.dumps(
            {
                "platforms": {
                    "win32": {"tools/real.py": 90.0},
                    "linux": {"tools/gone.py": 75.0},
                }
            }
        ),
        encoding="utf-8",
    )
    real_load = coverage_gate.load_budget

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda: pytest.fail("stale budget keys must fail before running coverage"),
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py"])

    assert coverage_gate.main() == 1

    out = capsys.readouterr().out
    assert "tools/gone.py" in out
    assert "remove the key or restore the file" in out
    assert "[FAIL] 1 stale budget key(s)" in out


def test_capture_and_force_capture_ignore_stale_keys_in_other_sections(
    tmp_path, monkeypatch, capsys
):
    """--capture and --force-capture do not fail on stale keys when emitting baselines."""
    bfile = tmp_path / "budget.json"
    other = "linux" if sys.platform != "linux" else "win32"
    bfile.write_text(
        json.dumps(
            {
                "platforms": {other: {"tools/nonexistent_other.py": 90.0}},
                "test_counts": {sys.platform: {"tools/test_a.py": 1}},
            }
        ),
        encoding="utf-8",
    )
    real_load = coverage_gate.load_budget
    real_counts = coverage_gate.load_test_counts

    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "load_budget", lambda *a, **k: real_load(bfile))
    monkeypatch.setattr(
        coverage_gate, "load_test_counts", lambda *a, **k: real_counts(bfile)
    )
    monkeypatch.setattr(coverage_gate, "run_coverage", lambda: {"tools/a.py": 70.0})

    for flag in ("--capture", "--force-capture"):
        monkeypatch.setattr(sys, "argv", ["coverage_gate.py", flag])
        assert coverage_gate.main() == 0
        assert f"COVERAGE_BASELINE {sys.platform}" in capsys.readouterr().out


def test_a_failing_suite_is_not_reported_as_maintained(tmp_path, monkeypatch):
    """A red suite writes coverage.json; measuring it would report a green ratchet."""
    coverage_json = tmp_path / "coverage.json"

    class _Proc:
        returncode = 1
        stdout = (
            "FAILED tools/test_x.py::test_broken - assert 1 == 2\n"
            "1 failed, 4 passed in 2.10s\n"
        )
        stderr = ""

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            version = _Proc()
            version.returncode = 0
            return version
        coverage_json.write_text(json.dumps({"files": {}}), encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    with pytest.raises(coverage_gate.TestRunFailed) as excinfo:
        coverage_gate.run_coverage()

    assert "1" in str(excinfo.value.count)


def test_no_tests_collected_is_its_own_failure(tmp_path, monkeypatch):
    """Exit 5 means collection found nothing; a vanished suite is not 'maintained'."""

    class _Proc:
        returncode = 5
        stdout = "no tests ran in 0.01s\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            proc = _Proc()
            proc.returncode = 0
            return proc
        return _Proc()

    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    with pytest.raises(coverage_gate.TestRunFailed) as excinfo:
        coverage_gate.run_coverage()

    assert "no tests collected" in excinfo.value.summary


def test_the_cli_says_tests_failed_not_coverage_failed(tmp_path, monkeypatch, capsys):
    """The failure must name the real cause: the reader otherwise edits the budget."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate, "load_budget", lambda: {sys.platform: {"tools/a.py": 90.0}}
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})
    monkeypatch.setattr(coverage_gate, "check_budget_paths", lambda *a, **k: (True, []))

    def boom():
        raise coverage_gate.TestRunFailed("1 failed, 0 passed", 1)

    monkeypatch.setattr(coverage_gate, "run_coverage", boom)
    monkeypatch.setattr(coverage_gate, "harness_tests_present", lambda root: True)
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py"])

    code = coverage_gate.main()

    out = capsys.readouterr().out
    assert code == 1
    assert "tests failed" in out
    assert "not the problem" in out


def test_a_red_subset_fails_as_a_test_failure_not_a_coverage_number(
    tmp_path, monkeypatch, capsys
):
    """A failing subset must fail as a TEST failure, not as a coverage number."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate, "load_budget", lambda: {sys.platform: {"tools/a.py": 90.0}}
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})
    monkeypatch.setitem(
        sys.modules,
        "affected_tests",
        types.SimpleNamespace(select=lambda changed: (["tools/test_a.py"], "1 file")),
    )

    def boom(test_paths=None, cov_targets=None):
        raise coverage_gate.TestRunFailed(
            "FAILED tools/test_a.py::x - assert 1 == 2", 1
        )

    monkeypatch.setattr(coverage_gate, "run_coverage", boom)

    code = coverage_gate.affected_coverage([_p("a.py")])

    out = capsys.readouterr().out
    assert code == 1
    assert "tests failed" in out
    assert "not the problem" in out


def test_affected_mode_refuses_an_unnarrowable_change(monkeypatch, capsys):
    """Exit 2 is how the caller learns to fall back to the full ratchet."""
    monkeypatch.setitem(
        sys.modules,
        "affected_tests",
        types.SimpleNamespace(
            select=lambda changed: ([], "AGENTS.md is a cross-cutting input")
        ),
    )

    assert coverage_gate.affected_coverage(["AGENTS.md"]) == 2
    assert "cannot narrow" in capsys.readouterr().out


def test_run_coverage_default_keeps_the_whole_suite(monkeypatch, tmp_path):
    """The default argv must not drift: every existing caller relies on it."""
    seen = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            return _Proc()
        seen["argv"] = cmd
        (tmp_path / "coverage.json").write_text('{"files": {}}', encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage()

    assert "tools/" in seen["argv"]
    assert "--cov=tools" in seen["argv"]
    assert "--ignore=deepseek-harness-master" in seen["argv"]


def test_run_coverage_subset_uses_dotted_cov_targets(tmp_path, monkeypatch):
    """`--cov=tools/x.py` reports "No data to report"; only the dotted form works."""
    seen = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            return _Proc()
        seen["argv"] = cmd
        (tmp_path / "coverage.json").write_text('{"files": {}}', encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage(["tools/test_a.py"], ["tools.a"])

    assert "tools/test_a.py" in seen["argv"]
    assert "--cov=tools.a" in seen["argv"]
    assert "--cov=tools" not in seen["argv"]


def _stub_affected_tests(monkeypatch, selection=("tools/test_a.py",)):
    """Replace the sibling selector so these tests never build the real graph."""
    monkeypatch.setitem(
        sys.modules,
        "affected_tests",
        types.SimpleNamespace(select=lambda changed: (list(selection), "1 file")),
    )


def test_affected_coverage_passes_when_the_module_kept_its_baseline(
    tmp_path, monkeypatch, capsys
):
    """The green path: one touched module, measured once, and the audit lines printed."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate,
        "load_budget",
        lambda: {sys.platform: {"tools/a.py": 90.0, "tools/b.py": 80.0}},
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda test_paths=None, cov_targets=None: {"tools/a.py": 92.0},
    )
    _stub_affected_tests(monkeypatch)

    assert coverage_gate.affected_coverage([_p("a.py")]) == 0

    out = capsys.readouterr().out
    assert "[AFFECTED] coverage checked on 1 module(s); 1 test file(s)" in out
    assert "[AFFECTED] 1 budgeted file(s) not run" in out
    assert "[OK] Affected coverage maintained." in out


def test_affected_coverage_fails_on_a_drop_below_baseline(
    tmp_path, monkeypatch, capsys
):
    """Only the touched module is compared: a drop there is the whole verdict."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate, "load_budget", lambda: {sys.platform: {"tools/a.py": 90.0}}
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda test_paths=None, cov_targets=None: {"tools/a.py": 85.0},
    )
    _stub_affected_tests(monkeypatch)

    assert coverage_gate.affected_coverage([_p("a.py")]) == 1

    out = capsys.readouterr().out
    assert "[FAIL] 1 affected coverage violation(s):" in out
    assert "tools/a.py: 90.00% -> 85.00% (-5.00%)" in out


def test_affected_coverage_flags_a_module_the_subset_did_not_import(
    tmp_path, monkeypatch, capsys
):
    """A budgeted module that never appears in the run is unmeasured, not zero."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate, "load_budget", lambda: {sys.platform: {"tools/a.py": 90.0}}
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda test_paths=None, cov_targets=None: {},
    )
    _stub_affected_tests(monkeypatch)

    assert coverage_gate.affected_coverage([_p("a.py")]) == 1

    out = capsys.readouterr().out
    assert "tools/a.py: budgeted at 90.00% but did not run" in out
    assert "the selected tests no longer import it" in out
    assert "coverage checked on 0 module(s)" in out


def test_affected_coverage_reports_a_failed_coverage_run(tmp_path, monkeypatch, capsys):
    """An OSError from pytest is a run failure, and must fail the gate."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate, "load_budget", lambda: {sys.platform: {"tools/a.py": 90.0}}
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})

    def boom(test_paths=None, cov_targets=None):
        raise OSError("pytest vanished")

    monkeypatch.setattr(coverage_gate, "run_coverage", boom)
    _stub_affected_tests(monkeypatch)

    assert coverage_gate.affected_coverage([_p("a.py")]) == 1
    assert "[FAIL] affected coverage run: pytest vanished" in capsys.readouterr().out


def test_affected_coverage_checks_counts_on_a_touched_test_file(
    tmp_path, monkeypatch, capsys
):
    """A touched test file is count-checked against its baseline, from the same subset."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate,
        "load_budget",
        lambda: {sys.platform: {"tools/a.py": 90.0, "tools/test_a.py": 100.0}},
    )
    monkeypatch.setattr(
        coverage_gate,
        "load_test_counts",
        lambda: {sys.platform: {"tools/test_a.py": 3}},
    )
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda test_paths=None, cov_targets=None: {
            "tools/a.py": 95.0,
            "tools/test_a.py": 100.0,
        },
    )
    monkeypatch.setattr(
        coverage_gate, "collect_test_counts", lambda paths=None: {"tools/test_a.py": 2}
    )
    _stub_affected_tests(monkeypatch)

    assert coverage_gate.affected_coverage([_p("a.py"), _p("test_a.py")]) == 1

    out = capsys.readouterr().out
    assert "tools/test_a.py: 3 collected tests -> 2 (-1) - tests were deleted" in out


def test_affected_coverage_accepts_a_smaller_budget_when_nothing_is_budgeted(
    tmp_path, monkeypatch, capsys
):
    """A change with no budgeted production module still reports and passes."""
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(
        coverage_gate, "load_budget", lambda: {sys.platform: {"tools/other.py": 90.0}}
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})
    monkeypatch.setattr(
        coverage_gate, "run_coverage", lambda test_paths=None, cov_targets=None: {}
    )
    _stub_affected_tests(monkeypatch)

    assert coverage_gate.affected_coverage([_p("unbudgeted.py")]) == 0

    out = capsys.readouterr().out
    assert "coverage checked on 0 module(s)" in out
    assert "[OK] Affected coverage maintained." in out


def test_collect_test_counts_narrows_to_the_given_subset(monkeypatch):
    """A subset run must collect from that subset, not from all of tools/."""
    seen = {}

    class _Proc:
        returncode = 0
        stdout = "tools/test_a.py::test_one\ntools/test_a.py::test_two\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["argv"] = cmd
        return _Proc()

    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)

    assert coverage_gate.collect_test_counts(["tools/test_a.py"]) == {
        "tools/test_a.py": 2
    }
    assert "tools/test_a.py" in seen["argv"]
    assert "tools/" not in seen["argv"]


def test_collect_test_counts_returns_empty_when_pytest_cannot_start(
    monkeypatch, capsys
):
    """A missing interpreter is a warning and an empty count, never a silent pass."""

    def boom(*args, **kwargs):
        raise OSError("no interpreter")

    monkeypatch.setattr(coverage_gate.subprocess, "run", boom)

    assert coverage_gate.collect_test_counts(["tools/test_a.py"]) == {}
    out = capsys.readouterr().out
    assert "[WARN] test collection failed: no interpreter" in out
    assert "test counts were not verified" in out


def test_collect_test_counts_returns_empty_when_collection_fails(monkeypatch, capsys):
    """A non-zero collection reports the exit code and yields no counts."""

    class _Proc:
        returncode = 2
        stdout = ""
        stderr = "ImportError: no module named garden"

    monkeypatch.setattr(coverage_gate.subprocess, "run", lambda *a, **k: _Proc())

    assert coverage_gate.collect_test_counts(["tools/test_a.py"]) == {}
    out = capsys.readouterr().out
    assert "[WARN] test collection failed (exit 2)" in out
    assert "test counts were not verified" in out


def test_staged_change_set_reads_the_staged_paths(monkeypatch):
    """The gate finds the change set itself when checklist passes no paths."""

    class _Proc:
        returncode = 0
        stdout = "tools/garden.py\n\n tools/test_garden.py \n"

    monkeypatch.setattr(coverage_gate.subprocess, "run", lambda *a, **k: _Proc())

    assert coverage_gate.staged_change_set() == [
        "tools/garden.py",
        "tools/test_garden.py",
    ]


def test_staged_change_set_is_empty_when_git_fails(monkeypatch):
    """Outside a repository the gate must say "nothing staged", not crash."""

    class _Proc:
        returncode = 128
        stdout = ""

    monkeypatch.setattr(coverage_gate.subprocess, "run", lambda *a, **k: _Proc())

    assert coverage_gate.staged_change_set() == []


def test_staged_change_set_is_empty_when_git_is_missing(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(coverage_gate.subprocess, "run", boom)

    assert coverage_gate.staged_change_set() == []


def test_main_affected_uses_the_paths_it_was_given(monkeypatch, capsys):
    """Explicit paths win: the change set is audited in the log, then enforced."""
    seen = {}

    def fake_affected(changed):
        seen["changed"] = changed
        return 0

    monkeypatch.setattr(coverage_gate, "affected_coverage", fake_affected)
    monkeypatch.setattr(
        coverage_gate,
        "staged_change_set",
        lambda: pytest.fail("explicit paths must not fall back to git"),
    )
    monkeypatch.setattr(
        sys, "argv", ["coverage_gate.py", "--affected", "tools/garden.py"]
    )

    assert coverage_gate.main() == 0

    assert seen["changed"] == ["tools/garden.py"]
    assert "[AFFECTED] change set: tools/garden.py" in capsys.readouterr().out


def test_main_affected_reads_the_staged_set_when_given_no_paths(monkeypatch, capsys):
    """checklist.py passes no paths, so the gate must read git instead of narrowing
    to nothing and always falling back."""
    seen = {}

    def fake_affected(changed):
        seen["changed"] = changed
        return 0

    monkeypatch.setattr(coverage_gate, "affected_coverage", fake_affected)
    monkeypatch.setattr(coverage_gate, "staged_change_set", lambda: ["tools/garden.py"])
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--affected"])

    assert coverage_gate.main() == 0

    assert seen["changed"] == ["tools/garden.py"]
    assert "[AFFECTED] change set: tools/garden.py" in capsys.readouterr().out


def test_main_affected_falls_back_to_the_full_ratchet(monkeypatch, capsys):
    """Exit 2 means "cannot narrow": the full ratchet must run, never a green skip."""
    monkeypatch.setattr(coverage_gate, "affected_coverage", lambda changed: 2)
    monkeypatch.setattr(coverage_gate, "_full_ratchet", lambda: 1)
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--affected", "AGENTS.md"])

    assert coverage_gate.main() == 1
    assert "[FALLBACK] running the full ratchet instead" in capsys.readouterr().out


def _full_ratchet_with(monkeypatch, budget, current, counts=None, collected=None):
    """Run recon on a fake budget and measurement, with the real checks in place."""
    monkeypatch.setattr(coverage_gate, "load_budget", lambda: {sys.platform: budget})
    monkeypatch.setattr(
        coverage_gate, "load_test_counts", lambda: counts if counts else {}
    )
    monkeypatch.setattr(coverage_gate, "check_budget_paths", lambda *a, **k: (True, []))
    monkeypatch.setattr(coverage_gate, "run_coverage", lambda *a, **k: dict(current))
    monkeypatch.setattr(
        coverage_gate, "collect_test_counts", lambda *a, **k: dict(collected or {})
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py"])


def test_full_ratchet_reports_a_failed_coverage_run(monkeypatch, capsys):
    """A run that could not start is a gate failure, not a maintained budget."""
    monkeypatch.setattr(
        coverage_gate, "load_budget", lambda: {sys.platform: {"tools/a.py": 90.0}}
    )
    monkeypatch.setattr(coverage_gate, "load_test_counts", lambda: {})
    monkeypatch.setattr(coverage_gate, "check_budget_paths", lambda *a, **k: (True, []))
    monkeypatch.setattr(
        coverage_gate,
        "run_coverage",
        lambda *a, **k: (_ for _ in ()).throw(OSError("pytest vanished")),
    )
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py"])

    assert coverage_gate.main() == 1
    assert "[FAIL] coverage run: pytest vanished" in capsys.readouterr().out


def test_full_ratchet_prints_the_notes_and_fails(monkeypatch, capsys):
    """The tolerant sub-point drop stays visible, and the drop itself still fails."""
    _full_ratchet_with(
        monkeypatch,
        {"tools/a.py": 85.0, "tools/b.py": 90.0, "tools/test_a.py": 100.0},
        {"tools/a.py": 84.2, "tools/b.py": 80.0, "tools/test_a.py": 100.0},
        counts={sys.platform: {"tools/test_a.py": 1}},
        collected={"tools/test_a.py": 1},
    )

    assert coverage_gate.main() == 1

    out = capsys.readouterr().out
    assert "Files tracked       : 3" in out
    assert "Test files tracked  : 1" in out
    assert "[NOTE] tools/a.py: 85.0% -> 84.2% (-0.8%, within tolerance)" in out
    assert "[FAIL] 1 coverage/test-count violation(s):" in out
    assert "run with --update to accept" in out


def test_full_ratchet_reports_a_maintained_budget(monkeypatch, capsys):
    """Nothing changed, nothing improved: the plain maintained verdict."""
    _full_ratchet_with(monkeypatch, {"tools/a.py": 90.0}, {"tools/a.py": 90.0})

    assert coverage_gate.main() == 0
    assert "[OK] Coverage maintained." in capsys.readouterr().out


def test_full_ratchet_reports_improvements_and_the_overflow(monkeypatch, capsys):
    """--update is the only way to lock in a gain, so the run has to name it."""
    budget = {f"tools/module_{index}.py": 90.0 for index in range(6)}
    current = dict.fromkeys(budget, 95.0)
    _full_ratchet_with(monkeypatch, budget, current)

    assert coverage_gate.main() == 0

    out = capsys.readouterr().out
    assert "[OK] Coverage improved for 6 file(s):" in out
    assert "... and 1 more" in out
    assert "Run with --update to lock in these gains." in out


def test_load_min_total_reads_the_floor_per_platform(tmp_path):
    bfile = tmp_path / "budget.json"
    bfile.write_text(
        json.dumps(
            {
                "platforms": {"linux": {}},
                "min_total": {"linux": 55, "win32": 61.5},
            }
        ),
        encoding="utf-8",
    )
    assert coverage_gate.load_min_total(bfile) == {"linux": 55.0, "win32": 61.5}


def test_load_min_total_is_empty_when_absent(tmp_path):
    bfile = tmp_path / "budget.json"
    bfile.write_text(json.dumps({"platforms": {"linux": {}}}), encoding="utf-8")
    assert coverage_gate.load_min_total(bfile) == {}
    assert coverage_gate.load_min_total(tmp_path / "missing.json") == {}


def test_load_min_total_rejects_an_out_of_range_floor(tmp_path):
    bfile = tmp_path / "budget.json"
    bfile.write_text(json.dumps({"min_total": {"win32": 140}}), encoding="utf-8")
    with pytest.raises(ValueError, match="min_total"):
        coverage_gate.load_min_total(bfile)


def test_check_floor_fails_below_the_floor():
    notes: list[str] = []
    passed, violations = coverage_gate.check_floor(70.0, 69.99, notes)
    assert not passed
    assert violations == ["overall coverage 69.99% is below the 70.0% floor"]
    assert notes == []


def test_check_floor_passes_at_or_above_the_floor():
    notes: list[str] = []
    assert coverage_gate.check_floor(70.0, 70.0, notes) == (True, [])
    assert notes == []
    assert coverage_gate.check_floor(70.0, 71.5, notes) == (True, [])


def test_check_floor_without_a_floor_or_a_total_announces_the_skip():
    notes: list[str] = []
    assert coverage_gate.check_floor(None, 50.0, notes) == (True, [])
    assert notes == []
    passed, violations = coverage_gate.check_floor(70.0, None, notes)
    assert (passed, violations) == (True, [])
    assert any("global floor" in note for note in notes)


def test_a_total_below_the_floor_fails_the_gate(monkeypatch, capsys):
    _full_ratchet_with(
        monkeypatch,
        {_p("a.py"): 50.0},
        {_p("a.py"): 50.0},
        counts={sys.platform: {}},
        collected={},
    )
    monkeypatch.setattr(
        coverage_gate, "load_min_total", lambda *a, **k: {sys.platform: 70.0}
    )
    monkeypatch.setattr(coverage_gate, "LAST_TOTAL_COVERAGE", 60.0)

    assert coverage_gate.main() == 1
    out = capsys.readouterr().out
    assert "60.00%" in out
    assert "below the 70.0% floor" in out


def test_coverage_env_enables_sysmon_on_python_3_12(monkeypatch):
    """sysmon is the lower-overhead coverage core and is opt-in only on 3.12+."""
    monkeypatch.setattr(coverage_gate.sys, "version_info", (3, 12, 0))
    monkeypatch.delenv("COVERAGE_CORE", raising=False)
    monkeypatch.setenv("HARNESS_TEST_ENV_PROBE", "1")

    env = coverage_gate._coverage_env()

    assert env["COVERAGE_CORE"] == "sysmon"
    assert env["HARNESS_TEST_ENV_PROBE"] == "1"


def test_coverage_env_respects_an_explicit_coverage_core(monkeypatch):
    monkeypatch.setattr(coverage_gate.sys, "version_info", (3, 12, 0))
    monkeypatch.setenv("COVERAGE_CORE", "ctrace")

    assert coverage_gate._coverage_env()["COVERAGE_CORE"] == "ctrace"


def test_coverage_env_leaves_pre_312_alone(monkeypatch):
    monkeypatch.setattr(coverage_gate.sys, "version_info", (3, 11, 0))
    monkeypatch.delenv("COVERAGE_CORE", raising=False)

    assert "COVERAGE_CORE" not in coverage_gate._coverage_env()


def test_run_coverage_reports_a_missing_pytest_module(tmp_path, monkeypatch):
    """The main run's stderr identifies a missing pytest, not a test failure."""

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "No module named pytest\n"

    monkeypatch.setattr(coverage_gate.subprocess, "run", lambda *a, **k: _Proc())
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")
    monkeypatch.setattr(coverage_gate, "_COLLECTED_COUNTS_CACHE", None)

    with pytest.raises(RuntimeError, match="pytest not installed"):
        coverage_gate.run_coverage()


def test_collect_test_counts_reuses_the_last_coverage_run(monkeypatch, tmp_path):
    """The hook's JSON is cached so no second collect-only process is started."""
    coverage_json = tmp_path / "coverage.json"
    seen: dict[str, object] = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["calls"] = int(seen.get("calls", 0)) + 1
        out = kwargs["env"]["HARNESS_TEST_COUNTS_OUT"]
        seen["out"] = out
        Path(out).write_text(
            json.dumps({"tools/test_a.py": 2, "tools/test_b.py": 1}),
            encoding="utf-8",
        )
        coverage_json.write_text(json.dumps({"files": {}}), encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate, "_COLLECTED_COUNTS_CACHE", None)
    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage()

    assert seen["calls"] == 1
    assert not Path(str(seen["out"])).exists()
    assert coverage_gate.collect_test_counts() == {
        "tools/test_a.py": 2,
        "tools/test_b.py": 1,
    }
    assert seen["calls"] == 1


def test_collect_test_counts_filters_a_cached_subset_request(monkeypatch, tmp_path):
    """A subset cache is only trusted when the run selected those same paths."""
    coverage_json = tmp_path / "coverage.json"

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        env = kwargs.get("env")
        if env is None:
            pytest.fail("same-subset request must be served from cache")
        out = env["HARNESS_TEST_COUNTS_OUT"]
        Path(out).write_text(
            json.dumps({"tools/test_a.py": 2, "tools/test_other.py": 9}),
            encoding="utf-8",
        )
        coverage_json.write_text(json.dumps({"files": {}}), encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate, "_COLLECTED_COUNTS_CACHE", None)
    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage(["tools/test_a.py"], ["tools.a"])

    assert coverage_gate.collect_test_counts(["tools/test_a.py"]) == {
        "tools/test_a.py": 2
    }


def test_collect_test_counts_falls_back_when_the_cache_does_not_cover_the_request(
    monkeypatch, tmp_path
):
    """A whole-suite cache does not answer a subset request; collect-only still does."""
    coverage_json = tmp_path / "coverage.json"
    collect_calls: list[list[str]] = []

    class _Proc:
        returncode = 0
        stdout = "tools/test_x.py::test_one\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        env = kwargs.get("env")
        if env is None:
            collect_calls.append(list(cmd))
            return _Proc()
        out = env["HARNESS_TEST_COUNTS_OUT"]
        Path(out).write_text(json.dumps({"tools/test_a.py": 2}), encoding="utf-8")
        coverage_json.write_text(json.dumps({"files": {}}), encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate, "_COLLECTED_COUNTS_CACHE", None)
    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage()

    assert coverage_gate.collect_test_counts(["tools/test_a.py"]) == {
        "tools/test_x.py": 1
    }
    assert len(collect_calls) == 1
    assert "tools/test_a.py" in collect_calls[0]


def test_pytest_parallel_args_uses_xdist_when_available(monkeypatch):
    """With xdist installed, pytest runs one loadfile group per file."""
    monkeypatch.setattr(
        coverage_gate.importlib.util,
        "find_spec",
        lambda name: object() if name == "xdist" else None,
    )

    assert coverage_gate._pytest_parallel_args() == ["-n", "auto", "--dist", "loadfile"]


def test_pytest_parallel_args_is_empty_without_xdist(monkeypatch):
    """Without xdist the pytest command stays sequential."""
    monkeypatch.setattr(coverage_gate.importlib.util, "find_spec", lambda name: None)

    assert coverage_gate._pytest_parallel_args() == []


def test_run_coverage_argv_includes_parallel_flags_when_xdist_is_available(
    tmp_path, monkeypatch
):
    seen = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["argv"] = cmd
        (tmp_path / "coverage.json").write_text('{"files": {}}', encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(
        coverage_gate.importlib.util,
        "find_spec",
        lambda name: object() if name == "xdist" else None,
    )
    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage()

    assert "-n" in seen["argv"]
    assert "auto" in seen["argv"]
    assert "--dist" in seen["argv"]
    assert "loadfile" in seen["argv"]


def test_run_coverage_argv_omits_parallel_flags_without_xdist(tmp_path, monkeypatch):
    seen = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["argv"] = cmd
        (tmp_path / "coverage.json").write_text('{"files": {}}', encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage()

    assert "-n" not in seen["argv"]
    assert "--dist" not in seen["argv"]


def test_run_coverage_cleanup_removes_xdist_shards(tmp_path, monkeypatch):
    """xdist leaves one `.coverage.*` shard per worker; the finally block clears them."""

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        (tmp_path / "coverage.json").write_text('{"files": {}}', encoding="utf-8")
        return _Proc()

    shard_one = tmp_path / ".coverage.host.1001"
    shard_two = tmp_path / ".coverage.host.1002"
    shard_one.write_text("", encoding="utf-8")
    shard_two.write_text("", encoding="utf-8")
    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    coverage_gate.run_coverage()

    assert not shard_one.exists()
    assert not shard_two.exists()
    assert not (tmp_path / "coverage.json").exists()
