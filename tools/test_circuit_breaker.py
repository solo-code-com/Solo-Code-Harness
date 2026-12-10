#!/usr/bin/env python3
"""test_circuit_breaker.py — unit tests for loop budget & circuit breaker tool."""

from __future__ import annotations

import os
from pathlib import Path

from tools import circuit_breaker


def test_circuit_breaker_trips_after_max_attempts(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "test-task-1"
    error = "SyntaxError: invalid syntax at line 42"

    # Attempt 1
    can_continue, count, msg = circuit_breaker.check_and_record_failure(
        task_id, error, max_attempts=3, state_file=state_file
    )
    assert can_continue is True
    assert count == 1
    assert "attempt 1 of 3" in msg

    # Attempt 2
    can_continue, count, msg = circuit_breaker.check_and_record_failure(
        task_id, error, max_attempts=3, state_file=state_file
    )
    assert can_continue is True
    assert count == 2
    assert "attempt 2 of 3" in msg

    # Attempt 3 — should trip!
    report_target = tmp_path / "TASK_FAILURE_REPORT.md"
    can_continue, count, msg = circuit_breaker.check_and_record_failure(
        task_id, error, max_attempts=3, state_file=state_file, report_path=report_target
    )
    assert can_continue is False
    assert count == 3
    assert "CIRCUIT BREAKER TRIPPED" in msg
    assert circuit_breaker.is_tripped(task_id, state_file=state_file) is True
    assert report_target.is_file()


def test_circuit_breaker_resets_on_success(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "test-task-2"
    error = "Connection timeout"

    circuit_breaker.check_and_record_failure(
        task_id, error, max_attempts=3, state_file=state_file
    )
    circuit_breaker.record_success(task_id, state_file=state_file)

    assert circuit_breaker.is_tripped(task_id, state_file=state_file) is False


def test_circuit_breaker_cli(tmp_path: Path, monkeypatch, capsys):
    state_file = tmp_path / "cb-state.json"
    monkeypatch.setattr(circuit_breaker, "DEFAULT_STATE_FILE", state_file)

    task_id = "cli-task"
    error = "TypeError: NoneType has no attribute"

    # Check 1
    code = circuit_breaker.main(
        ["check", "--task", task_id, "--error", error, "--max-attempts", "2"]
    )
    assert code == 0
    assert "[OK]" in capsys.readouterr().out

    # Check 2 (trips with max-attempts=2)
    report_file = tmp_path / "CLI_REPORT.md"
    code = circuit_breaker.main(
        [
            "check",
            "--task",
            task_id,
            "--error",
            error,
            "--max-attempts",
            "2",
            "--report-path",
            str(report_file),
        ]
    )
    assert code == circuit_breaker.CIRCUIT_BREAKER_EXIT_CODE
    assert "[STOP]" in capsys.readouterr().out
    assert report_file.is_file()

    # Reset
    code = circuit_breaker.main(["reset", "--task", task_id])
    assert code == 0
    assert "reset" in capsys.readouterr().out.lower()

    # Status after reset
    code = circuit_breaker.main(["status", "--task", task_id])
    assert code == 0
    assert "CLOSED" in capsys.readouterr().out


def test_default_report_lands_under_solocode(tmp_path: Path, monkeypatch):
    """A tripped breaker must not write project content into the repo root."""
    target = tmp_path / ".solocode" / "TASK_FAILURE_REPORT.md"
    monkeypatch.setattr(circuit_breaker, "DEFAULT_REPORT_FILE", target)
    written = circuit_breaker.emit_failure_report("cli-task", 2, "boom")
    assert written == target
    assert target.is_file()
    assert "cli-task" in target.read_text(encoding="utf-8")


def test_default_report_path_is_under_solocode():
    """The default must not point at the repo root, where it dirties the tree."""
    assert circuit_breaker.DEFAULT_REPORT_FILE.parent == (
        circuit_breaker.ROOT / ".solocode"
    )


def test_task_key_is_stable_for_the_same_prompt_and_directory(tmp_path: Path):
    first = circuit_breaker.task_key("fix the failing test", tmp_path)
    second = circuit_breaker.task_key("fix the failing test", tmp_path)

    assert first == second


def test_task_key_collapses_the_directory_spelling(tmp_path: Path):
    """The same tree spelled differently is the same job, so it must collide."""
    key = circuit_breaker.task_key("fix the failing test", tmp_path)

    trailing = str(tmp_path) + os.sep
    assert circuit_breaker.task_key("fix the failing test", trailing) == key
    if os.name == "nt":
        # normcase folds the drive and letter case; posix paths stay case-sensitive.
        upper = str(tmp_path).upper()
        assert circuit_breaker.task_key("fix the failing test", upper) == key


def test_task_key_changes_with_the_prompt(tmp_path: Path):
    first = circuit_breaker.task_key("fix the failing test", tmp_path)
    second = circuit_breaker.task_key("write the missing test", tmp_path)

    assert first != second
