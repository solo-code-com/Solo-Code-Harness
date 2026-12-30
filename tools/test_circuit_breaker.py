#!/usr/bin/env python3
"""test_circuit_breaker.py — unit tests for loop budget & circuit breaker tool."""

from __future__ import annotations

import json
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


def test_oscillation_trips_even_when_the_fingerprint_changes(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "oscillating-task"
    errors = ["error A: lint failed", "error B: test failed"] * 2

    results = [
        circuit_breaker.check_and_record_failure(
            task_id, error, max_attempts=3, state_file=state_file
        )
        for error in errors
    ]

    assert [can_continue for can_continue, _count, _msg in results[:3]] == [
        True,
        True,
        True,
    ]
    can_continue, _count, msg = results[3]
    assert can_continue is False
    assert "oscillation" in msg

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state[task_id]["trip_reason"] == "oscillation"


def test_stalled_loop_trips_when_the_error_count_does_not_fall(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "stalled-equal-task"
    errors = ["first failure text", "second failure text", "third failure text"]
    counts = [5, 5, 5]

    results = [
        circuit_breaker.check_and_record_failure(
            task_id,
            error,
            max_attempts=3,
            state_file=state_file,
            failure_count=count,
        )
        for error, count in zip(errors, counts, strict=True)
    ]

    assert [can_continue for can_continue, _count, _msg in results] == [
        True,
        True,
        False,
    ]
    assert "stalled" in results[-1][2]


def test_stalled_loop_trips_when_the_error_count_rises(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "stalled-rising-task"
    errors = ["failure one", "failure two", "failure three"]
    counts = [4, 5, 6]

    results = [
        circuit_breaker.check_and_record_failure(
            task_id,
            error,
            max_attempts=3,
            state_file=state_file,
            failure_count=count,
        )
        for error, count in zip(errors, counts, strict=True)
    ]

    assert [can_continue for can_continue, _count, _msg in results] == [
        True,
        True,
        False,
    ]
    assert "stalled" in results[-1][2]


def test_falling_error_count_does_not_trip(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "recovering-task"
    errors = ["failure one", "failure two", "failure three"]
    counts = [5, 3, 2]

    results = [
        circuit_breaker.check_and_record_failure(
            task_id,
            error,
            max_attempts=3,
            state_file=state_file,
            failure_count=count,
        )
        for error, count in zip(errors, counts, strict=True)
    ]

    assert [can_continue for can_continue, _count, _msg in results] == [
        True,
        True,
        True,
    ]
    assert circuit_breaker.is_tripped(task_id, state_file=state_file) is False


def test_max_total_attempts_trips_on_unrelated_errors(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "max-total-task"
    errors = [f"distinct failure {index}" for index in range(6)]

    results = [
        circuit_breaker.check_and_record_failure(
            task_id, error, max_attempts=3, state_file=state_file
        )
        for error in errors
    ]

    assert [can_continue for can_continue, _count, _msg in results[:5]] == [True] * 5
    can_continue, _count, msg = results[-1]
    assert can_continue is False
    assert "max_total_attempts" in msg


def test_old_state_schema_is_upgraded_in_place(tmp_path: Path):
    state_file = tmp_path / "cb-state.json"
    task_id = "legacy-task"
    state_file.write_text(
        json.dumps(
            {
                task_id: {
                    "consecutive_count": 1,
                    "last_fingerprint": "abcdef123456",
                    "last_error": "legacy error",
                    "tripped": False,
                }
            }
        ),
        encoding="utf-8",
    )

    can_continue, _count, _msg = circuit_breaker.check_and_record_failure(
        task_id, "brand new error", max_attempts=3, state_file=state_file
    )
    assert can_continue is True

    task_data = json.loads(state_file.read_text(encoding="utf-8"))[task_id]
    assert task_data["total_attempts"] == 1
    assert task_data["recent_fingerprints"]
    assert task_data["failure_counts"] == []
    assert task_data["trip_reason"] is None


def test_cli_forwards_failure_count_and_max_total_attempts(tmp_path: Path, monkeypatch):
    """The flags reach the breaker, and a trip still exits with the block code."""
    monkeypatch.setattr(
        circuit_breaker, "DEFAULT_STATE_FILE", tmp_path / "cb-state.json"
    )
    task_id = "cli-max-total-task"
    report_file = tmp_path / "CLI_MAX_TOTAL_REPORT.md"

    code = circuit_breaker.main(
        [
            "check",
            "--task",
            task_id,
            "--error",
            "first distinct error",
            "--failure-count",
            "5",
            "--max-total-attempts",
            "2",
            "--report-path",
            str(report_file),
        ]
    )
    assert code == 0

    code = circuit_breaker.main(
        [
            "check",
            "--task",
            task_id,
            "--error",
            "second distinct error",
            "--failure-count",
            "5",
            "--max-total-attempts",
            "2",
            "--report-path",
            str(report_file),
        ]
    )
    assert code == circuit_breaker.CIRCUIT_BREAKER_EXIT_CODE

    report_text = report_file.read_text(encoding="utf-8")
    assert "Trip Reason" in report_text
    assert "max_total_attempts" in report_text

    circuit_breaker.main(["reset", "--task", task_id])


def test_circuit_breaker_posts_mailbox_item_without_duplicates(tmp_path, monkeypatch):
    from tools import mailbox

    state_file = tmp_path / ".solocode" / "cb.json"
    report_file = tmp_path / ".solocode" / "TASK_FAILURE_REPORT.md"
    task_id = "task-mb-1"
    monkeypatch.setattr(circuit_breaker, "DEFAULT_STATE_FILE", state_file)

    for _ in range(3):
        code = circuit_breaker.main(
            [
                "check",
                "--task",
                task_id,
                "--error",
                "same error",
                "--max-attempts",
                "3",
                "--report-path",
                str(report_file),
            ]
        )
    assert code == circuit_breaker.CIRCUIT_BREAKER_EXIT_CODE
    items = mailbox.list_items(tmp_path, status="pending")
    assert len(items) == 1
    assert items[0]["task_key"] == task_id
    assert items[0]["options"] == ["retry-other-worker", "manual-fix", "cancel-task"]

    # Another failure for the same task_key must not create a duplicate pending item
    circuit_breaker.main(
        [
            "check",
            "--task",
            task_id,
            "--error",
            "same error",
            "--max-attempts",
            "3",
            "--report-path",
            str(report_file),
        ]
    )
    assert len(mailbox.list_items(tmp_path, status="pending")) == 1
