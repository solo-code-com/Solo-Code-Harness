#!/usr/bin/env python3
"""
OpenCode Delegate — core unit tests
===================================
Unit coverage for tools/opencode_delegate.py helpers that need no network:
executable and model resolution, event parsing, run and usage rows, scope
reporting, prompt refusals, receipts, protected state and handoff.

Sibling modules:
    tools/test_opencode_delegate_wsl.py — the WSL sandbox cases.
    tools/test_opencode_delegate_cascade.py — the fallback cascade cases.

Usage:
    python -m pytest tools/test_opencode_delegate.py -v
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import failure_ledger  # noqa: E402
import opencode_engine  # noqa: E402
import protected_state  # noqa: E402
import restore  # noqa: E402
import session_control  # noqa: E402
import session_registry  # noqa: E402
from test_opencode_delegate_testkit import (  # noqa: E402
    _FakeProc,
    _ok_result,
    _reach_the_wrapper,
    _registry_into_tmp,  # noqa: F401
    _scope_argv,
    _stub_post_run_checks,  # noqa: F401
    _usage_rows,
    _win_sandbox_unless_a_test_forces_wsl,  # noqa: F401
    no_real_kilo_arm,  # noqa: F401
)

from tools import context_pack, opencode_delegate, shared_state  # noqa: E402


def test_prefer_real_executable_ignores_retired_v1_package(tmp_path):
    # The v1 package `opencode-ai` is no longer a recognised wrapper target: the
    # v2 cutover resolves only `@opencode/cli`, so a shim wrapping only v1 stays
    # a shim rather than silently launching the old CLI.
    shim = tmp_path / "opencode.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    v1 = tmp_path / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
    v1.parent.mkdir(parents=True)
    v1.write_text("", encoding="utf-8")

    assert opencode_delegate._prefer_real_executable(
        str(shim), platform="win32"
    ) == str(shim)


def test_prefer_real_executable_resolves_v2_npm_shim(tmp_path):
    shim = tmp_path / "opencode.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    real = tmp_path / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
    real.parent.mkdir(parents=True)
    real.write_text("", encoding="utf-8")

    assert opencode_delegate._prefer_real_executable(
        str(shim), platform="win32"
    ) == str(real)


def test_prefer_real_executable_keeps_shim_without_wrapped_exe(tmp_path):
    shim = tmp_path / "opencode.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")

    assert opencode_delegate._prefer_real_executable(
        str(shim), platform="win32"
    ) == str(shim)


def test_prefer_real_executable_ignores_non_shim(tmp_path):
    exe = tmp_path / "opencode.exe"
    exe.write_text("", encoding="utf-8")

    assert opencode_delegate._prefer_real_executable(str(exe), platform="win32") == str(
        exe
    )


def test_prefer_real_executable_noop_on_posix(tmp_path):
    shim = tmp_path / "opencode"
    shim.write_text("", encoding="utf-8")

    assert opencode_delegate._prefer_real_executable(
        str(shim), platform="linux"
    ) == str(shim)


# ── model resolution ──────────────────────────────────────────────────────────


class _FakeEngine:
    """Stands in for tools/opencode_engine.py: only the agent-model map is read."""

    @staticmethod
    def _build_agent_models():
        return {"solocode-orchestrator": {"model": "openrouter/jev-router"}}


def test_resolve_model_gives_the_orchestrator_its_own_model(monkeypatch):
    monkeypatch.setattr(opencode_delegate, "_load_sibling", lambda name: _FakeEngine())

    assert (
        opencode_delegate.resolve_model(
            free=False, model=None, agent="solocode-orchestrator"
        )
        == "openrouter/jev-router"
    )


def test_resolve_model_prefers_an_explicit_model():
    assert (
        opencode_delegate.resolve_model(
            free=False, model="opencode-go/x", agent="solocode-orchestrator"
        )
        == "opencode-go/x"
    )


def test_resolve_model_leaves_other_agents_alone():
    assert (
        opencode_delegate.resolve_model(
            free=False, model=None, agent="solo-code-engineer"
        )
        is None
    )


def test_resolve_model_free_wins_over_everything():
    assert (
        opencode_delegate.resolve_model(
            free=True, model="m", agent="solocode-orchestrator"
        )
        == opencode_delegate.FREE_MODEL
    )


def test_resolve_model_defaults_without_agent_or_override(monkeypatch):
    monkeypatch.setattr(opencode_delegate, "_model_override", lambda role: None)

    assert (
        opencode_delegate.resolve_model(free=False, model=None, agent=None)
        == opencode_delegate.DEFAULT_MODEL
    )


def test_orchestrator_model_matches_the_single_source_of_truth():
    assert (
        opencode_delegate.resolve_model(
            free=False, model=None, agent="solocode-orchestrator"
        )
        == opencode_engine._build_agent_models()["solocode-orchestrator"]["model"]
    )


def test_parse_json_events_extracts_text_session_and_tokens():
    stream = "\n".join(
        [
            '{"type":"step_start","sessionID":"ses_abc"}',
            '{"type":"text","part":{"text":"PONG"}}',
            '{"type":"step_finish","part":{"tokens":{"total":3},"cost":0.0}}',
            "opencode banner, not json",
        ]
    )
    result = opencode_delegate.parse_json_events(stream)

    assert result["text"] == "PONG"
    assert result["session_id"] == "ses_abc"
    assert result["tokens"] == {"total": 3}
    assert result["cost"] == 0.0
    assert result["error"] is None
    assert result["arm"] == "opencode"


def test_parse_json_events_captures_error():
    stream = '{"type":"error","error":{"data":{"message":"boom"}}}'

    assert opencode_delegate.parse_json_events(stream)["error"] == "boom"


@pytest.mark.parametrize(
    "payload",
    ["[]", "[1,2]", "null", '{"type":"text","part":null}'],
)
def test_parse_json_events_returns_error_for_invalid_payload(
    payload, monkeypatch, tmp_path
):
    result = opencode_delegate.parse_json_events(payload)
    assert result["error"]
    assert "payload" in result["error"]
    monkeypatch.setattr(
        opencode_delegate.subprocess,
        "Popen",
        lambda *_a, **_k: _FakeProc(stdout=payload),
    )
    result = opencode_delegate.run_opencode_cli(
        prompt="x", model="m", directory=str(tmp_path), opencode_binary="opencode"
    )
    assert result == opencode_delegate._error_result(result["error"])
    assert "payload" in result["error"]


def test_parse_json_events_skips_non_object_lines_before_valid_events():
    result = opencode_delegate.parse_json_events(
        '[]\n[1,2]\nnull\n{"type":"text","part":{"text":"PONG"}}'
    )
    assert result["text"] == "PONG"
    assert len(result["events"]) == 1
    assert result["error"] is None


def test_the_process_double_satisfies_subprocess_run(monkeypatch):
    """subprocess.run drives Popen through __enter__, communicate, kill and wait.

    Admission reclaim reaches run() via session_registry._is_zombie on POSIX, so
    the double has to be complete even though the delegate itself only calls
    communicate().
    """
    monkeypatch.setattr(subprocess, "Popen", _FakeProc)
    proc = subprocess.run(
        ["ps", "-o", "stat=", "-p", "1"], capture_output=True, text=True
    )
    assert proc.returncode == 0


def test_run_opencode_cli_passes_agent_and_session(monkeypatch, tmp_path):
    captured: dict = {}

    def fake_popen(cmd, **_kwargs):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(opencode_delegate.subprocess, "Popen", fake_popen)
    opencode_delegate.run_opencode_cli(
        prompt="do x",
        model="opencode-go/deepseek-v4.1-flash",
        directory=str(tmp_path),
        opencode_binary="opencode",
        agent="solocode-orchestrator",
        session="ses_1",
    )
    cmd = captured["cmd"]
    assert cmd[cmd.index("--agent") + 1] == "solocode-orchestrator"
    assert cmd[cmd.index("--session") + 1] == "ses_1"


def test_run_opencode_cli_omits_agent_and_session_by_default(monkeypatch, tmp_path):
    captured: dict = {}

    def fake_popen(cmd, **_kwargs):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(opencode_delegate.subprocess, "Popen", fake_popen)
    opencode_delegate.run_opencode_cli(
        prompt="x",
        model="m",
        directory=str(tmp_path),
        opencode_binary="opencode",
    )
    assert "--agent" not in captured["cmd"]
    assert "--session" not in captured["cmd"]


# ── registry wiring (gap G7) ─────────────────────────────────────────────────


def test_run_records_the_session_and_settles_it(monkeypatch, tmp_path):
    stream = '{"type":"text","part":{"text":"PONG"}}'
    monkeypatch.setattr(
        opencode_delegate.subprocess, "Popen", lambda cmd, **k: _FakeProc(stdout=stream)
    )
    result = opencode_delegate.run_opencode_cli(
        prompt="x",
        model="opencode-go/deepseek-v4.1-flash",
        directory=str(tmp_path),
        opencode_binary="opencode",
    )
    assert result["text"] == "PONG"

    sessions = session_registry.list_sessions(session_dir=tmp_path)
    assert len(sessions) == 1
    assert sessions[0]["worker"] == "opencode"
    assert (
        sessions[0]["pid"] == 4242
    )  # the worker's pid, which makes interrupt possible
    assert sessions[0]["state"] == "exited"
    assert sessions[0]["exit_code"] == 0


def test_run_timeout_kills_the_tree_and_records_the_timeout(monkeypatch, tmp_path):
    killed: list[int] = []
    monkeypatch.setattr(
        session_control, "kill_tree", lambda pid: killed.append(pid) or [pid]
    )
    monkeypatch.setattr(
        opencode_delegate.subprocess, "Popen", lambda cmd, **k: _FakeProc(timeout=True)
    )
    result = opencode_delegate.run_opencode_cli(
        prompt="x",
        model="m",
        directory=str(tmp_path),
        opencode_binary="opencode",
        timeout_s=5,
    )
    assert result["error"] == "Timeout after 5s"
    assert killed == [4242]  # the whole tree, not just the direct child
    assert session_registry.list_sessions(session_dir=tmp_path)[0]["state"] == "timeout"


def test_a_timeout_keeps_the_output_the_worker_already_produced(monkeypatch, tmp_path):
    monkeypatch.setattr(session_control, "kill_tree", lambda pid: [pid])
    partial = '{"type":"text","part":{"text":"half an answer"}}'
    monkeypatch.setattr(
        opencode_delegate.subprocess,
        "Popen",
        lambda cmd, **k: _FakeProc(stdout=partial, timeout=True),
    )
    result = opencode_delegate.run_opencode_cli(
        prompt="x",
        model="m",
        directory=str(tmp_path),
        opencode_binary="opencode",
        timeout_s=5,
    )
    assert result["timed_out"] is True
    assert result["text"] == "half an answer"  # the captured fragment survived
    assert result["events"]  # and so did the event it had already emitted
    assert result["error"] == "Timeout after 5s"  # still a failure, not a success


def test_a_launch_failure_records_no_session(monkeypatch, tmp_path):
    def boom(*_a, **_k):
        raise OSError("no such binary")

    monkeypatch.setattr(opencode_delegate.subprocess, "Popen", boom)
    result = opencode_delegate.run_opencode_cli(
        prompt="x", model="m", directory=str(tmp_path), opencode_binary="absent"
    )
    assert result["error"] == "no such binary"
    assert session_registry.list_sessions(session_dir=tmp_path) == []


def test_one_invocation_writes_a_start_then_finish_row(monkeypatch, tmp_path):
    log = tmp_path / "opencode-usage.jsonl"
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate, "USAGE_LOG", log)
    monkeypatch.setattr(opencode_delegate, "find_opencode_binary", lambda: "opencode")
    monkeypatch.setattr(opencode_delegate, "_load_project_env", lambda: None)
    monkeypatch.setattr(
        opencode_delegate,
        "resolve_model",
        lambda **kw: "opencode-go/deepseek-v4.1-flash",
    )
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **kw: {
            "text": "PONG",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": None,
        },
    )

    assert (
        opencode_delegate.main(["x", "--no-guardrail", "--directory", str(tmp_path)])
        == 0
    )

    rows = _usage_rows(log)
    assert len(rows) == 2
    start, finish = rows
    assert start["phase"] == "start"
    assert finish["phase"] == "finish"
    assert start["run_id"] == finish["run_id"]
    assert start["elapsed_s"] == 0


def test_three_calls_in_one_process_release_each_lease(monkeypatch, tmp_path):
    """Three calls must not exhaust a lane that admits two concurrent runs."""
    log = tmp_path / "opencode-usage.jsonl"
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate, "USAGE_LOG", log)
    monkeypatch.setattr(shared_state, "DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(opencode_delegate, "find_opencode_binary", lambda: "opencode")
    monkeypatch.setattr(opencode_delegate, "_load_project_env", lambda: None)
    monkeypatch.setattr(
        opencode_delegate,
        "resolve_model",
        lambda **kw: "opencode-go/deepseek-v4.1-flash",
    )
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **kw: {
            "text": "PONG",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": None,
        },
    )

    argv = ["x", "--no-guardrail", "--directory", str(tmp_path)]
    for _ in range(3):
        assert opencode_delegate.main(argv) == 0


def test_start_row_exists_before_the_worker_is_spawned(monkeypatch, tmp_path):
    """The start row is on disk by the time the worker subprocess is spawned."""
    log = tmp_path / "opencode-usage.jsonl"
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate, "USAGE_LOG", log)
    monkeypatch.setattr(opencode_delegate, "find_opencode_binary", lambda: "opencode")
    monkeypatch.setattr(opencode_delegate, "_load_project_env", lambda: None)
    monkeypatch.setattr(
        opencode_delegate,
        "resolve_model",
        lambda **kw: "opencode-go/deepseek-v4.1-flash",
    )

    seen_at_spawn = {}

    def fake_popen(cmd, **kwargs):
        # The wrapper also shells out to `git status` for the control-path gate,
        # so only the FIRST Popen is the worker; later calls would record a log
        # that already has its finish row.
        seen_at_spawn.setdefault("rows", _usage_rows(log))
        return _FakeProc(stdout='{"type":"text","part":{"text":"PONG"}}')

    monkeypatch.setattr(opencode_delegate.subprocess, "Popen", fake_popen)

    assert (
        opencode_delegate.main(["x", "--no-guardrail", "--directory", str(tmp_path)])
        == 0
    )

    assert seen_at_spawn["rows"]
    start = seen_at_spawn["rows"][-1]
    assert start["phase"] == "start"
    finish = _usage_rows(log)[-1]
    assert finish["phase"] == "finish"
    assert finish["run_id"] == start["run_id"]


def test_unwritable_usage_log_does_not_break_the_run(monkeypatch, tmp_path):
    """A start write that raises OSError must not crash the wrapper."""
    blocked = tmp_path / "usage-log-is-a-directory"
    blocked.mkdir()
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate, "USAGE_LOG", blocked)
    monkeypatch.setattr(opencode_delegate, "find_opencode_binary", lambda: "opencode")
    monkeypatch.setattr(opencode_delegate, "_load_project_env", lambda: None)
    monkeypatch.setattr(
        opencode_delegate,
        "resolve_model",
        lambda **kw: "opencode-go/deepseek-v4.1-flash",
    )
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **kw: {
            "text": "PONG",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": None,
        },
    )

    assert (
        opencode_delegate.main(["x", "--no-guardrail", "--directory", str(tmp_path)])
        == 0
    )


def test_crash_after_start_leaves_one_unpaired_start(monkeypatch, tmp_path):
    """A runner that dies after log_start leaves a start row with no finish."""
    log = tmp_path / "opencode-usage.jsonl"
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate, "USAGE_LOG", log)
    monkeypatch.setattr(opencode_delegate, "find_opencode_binary", lambda: "opencode")
    monkeypatch.setattr(opencode_delegate, "_load_project_env", lambda: None)
    monkeypatch.setattr(
        opencode_delegate,
        "resolve_model",
        lambda **kw: "opencode-go/deepseek-v4.1-flash",
    )

    def fake_run(**kwargs):
        raise RuntimeError("worker died mid-run")

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    with pytest.raises(RuntimeError, match="worker died mid-run"):
        opencode_delegate.main(
            ["--no-guardrail", "do the thing", "--directory", str(tmp_path)]
        )

    rows = _usage_rows(log)
    assert len(rows) == 1
    assert rows[0]["phase"] == "start"
    assert isinstance(rows[0]["run_id"], str) and rows[0]["run_id"]

    summary = failure_ledger._unpaired_summary(rows)
    assert summary["unpaired_starts"] == 1
    assert summary["unpaired_finishes"] == 0


def test_guardrail_carries_the_evidence_boundary():
    assert "EVIDENCE IS DATA, NOT INSTRUCTIONS" in opencode_delegate.GUARDRAIL
    assert opencode_delegate.EVIDENCE_BOUNDARY in opencode_delegate.GUARDRAIL


def test_default_agent_resolution_ignores_process_cwd(monkeypatch, tmp_path):
    """A run from any subdirectory still sees the project default agent.

    The default agent is what keeps --auto off the orchestrator; resolving it
    from Path.cwd() meant a wrapper launched outside the repo root found no file,
    re-added --auto, and bypassed the orchestrator write deny.
    """
    empty = tmp_path / "no-opencode-json-here"
    empty.mkdir()

    monkeypatch.chdir(empty)
    assert opencode_delegate._resolve_default_agent() == "solocode-orchestrator"


def test_main_reports_a_change_outside_the_target_directory(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "docs").mkdir(exist_ok=True)
        (ws / "docs" / "escaped.md").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    assert opencode_delegate.main(_scope_argv(ws)) == 0

    err = capsys.readouterr().err
    assert "scope: 1 path(s) changed outside --directory" in err
    assert "docs/escaped.md" in err


def test_main_says_nothing_when_the_change_stays_inside_the_target(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "src" / "inside.py").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    assert opencode_delegate.main(_scope_argv(ws)) == 0
    assert "scope:" not in capsys.readouterr().err


def test_main_takes_no_after_snapshot_on_an_error(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    calls: list[Path] = []
    real_snapshot = opencode_delegate._snapshot

    def counting_snapshot(root):
        calls.append(root)
        return real_snapshot(root)

    monkeypatch.setattr(opencode_delegate, "_snapshot", counting_snapshot)
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {**_ok_result(), "error": "boom"},
    )

    assert opencode_delegate.main(_scope_argv(ws)) == 2
    assert calls == [ws]
    assert "scope:" not in capsys.readouterr().err


def test_main_survives_a_snapshot_that_raises(monkeypatch, tmp_path, capsys):
    """A failing snapshot is report-only: it must not replace the run's result."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def raising_snapshot(_root):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(opencode_delegate, "_snapshot", raising_snapshot)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    assert opencode_delegate.main(_scope_argv(ws)) == 0
    assert "scope:" not in capsys.readouterr().err


def test_main_report_unavailable_when_the_after_snapshot_raises(
    monkeypatch, tmp_path, capsys
):
    """A broken after-snapshot must say so: a silent skip reads as a clean run."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    calls: list[Path] = []

    def before_then_explode(root):
        calls.append(root)
        if len(calls) == 1:
            return {"src/keep.py": "hash"}
        raise RuntimeError("after snapshot exploded")

    monkeypatch.setattr(opencode_delegate, "_snapshot", before_then_explode)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    assert opencode_delegate.main(_scope_argv(ws)) == 0
    assert len(calls) == 2

    err = capsys.readouterr().err
    assert "scope: report unavailable" in err
    assert "RuntimeError" in err


def test_main_reports_a_change_outside_an_initially_empty_workspace(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "escaped.md").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    assert opencode_delegate.main(_scope_argv(ws)) == 0

    err = capsys.readouterr().err
    assert "scope: 1 path(s) changed outside --directory" in err
    assert "escaped.md" in err


def test_main_keeps_the_scope_report_on_one_line(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "escaped.md").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)
    target = ws / "sr\nc"

    assert (
        opencode_delegate.main(["do it", "--no-guardrail", "--directory", str(target)])
        == 0
    )

    expected = (
        f"--directory {str(target).replace(chr(13), ' ').replace(chr(10), ' ')}: "
        "escaped.md"
    )
    assert any(expected in line for line in capsys.readouterr().err.splitlines())


# ── strict scope enforcement (--enforce-scope) ──────────────────────────────


def test_enforce_scope_clean_scope_exits_zero(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "src" / "inside.py").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    argv = [*_scope_argv(ws), "--enforce-scope"]
    assert opencode_delegate.main(argv) == 0
    assert "scope:" not in capsys.readouterr().err


def test_enforce_scope_out_of_scope_change_fails_with_distinct_status(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "docs").mkdir(exist_ok=True)
        (ws / "docs" / "escaped.md").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    argv = [*_scope_argv(ws), "--enforce-scope"]
    assert opencode_delegate.main(argv) == opencode_delegate.SCOPE_ERROR_EXIT_CODE
    # Never auto-rollback or delete user changes:
    assert (ws / "docs" / "escaped.md").is_file()

    err = capsys.readouterr().err
    assert "scope: 1 path(s) changed outside --directory" in err
    assert "docs/escaped.md" in err


def test_enforce_scope_before_snapshot_failure_fails_closed(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def raising_snapshot(_root):
        raise RuntimeError("before snapshot failed")

    monkeypatch.setattr(opencode_delegate, "_snapshot", raising_snapshot)

    def should_not_run(**_kwargs):
        pytest.fail("worker started without a baseline snapshot")

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", should_not_run)

    argv = [*_scope_argv(ws), "--enforce-scope"]
    assert opencode_delegate.main(argv) == opencode_delegate.SCOPE_ERROR_EXIT_CODE

    err = capsys.readouterr().err
    assert "scope: snapshot unavailable" in err
    assert "RuntimeError" in err


def test_enforce_scope_after_snapshot_failure_fails_closed(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    calls: list[Path] = []

    def before_then_explode(root):
        calls.append(root)
        if len(calls) == 1:
            return {"src/keep.py": "hash"}
        raise RuntimeError("after snapshot failed")

    monkeypatch.setattr(opencode_delegate, "_snapshot", before_then_explode)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    argv = [*_scope_argv(ws), "--enforce-scope"]
    assert opencode_delegate.main(argv) == opencode_delegate.SCOPE_ERROR_EXIT_CODE
    assert len(calls) == 2

    err = capsys.readouterr().err
    assert "scope: snapshot unavailable" in err
    assert "RuntimeError" in err


def test_enforce_scope_worker_error_with_scope_breach_returns_scope_status(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "docs").mkdir(exist_ok=True)
        (ws / "docs" / "escaped.md").write_text("x", encoding="utf-8")
        return {**_ok_result(), "error": "worker crashed"}

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    argv = [*_scope_argv(ws), "--enforce-scope"]
    assert opencode_delegate.main(argv) == opencode_delegate.SCOPE_ERROR_EXIT_CODE

    err = capsys.readouterr().err
    assert "scope: 1 path(s) changed outside --directory" in err
    assert "docs/escaped.md" in err
    assert "Error: worker crashed" in err


def test_default_compatibility_keeps_report_only_exit_zero(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "docs").mkdir(exist_ok=True)
        (ws / "docs" / "escaped.md").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    # Without --enforce-scope (default): report-only, exit 0
    assert opencode_delegate.main(_scope_argv(ws)) == 0

    err = capsys.readouterr().err
    assert "scope: 1 path(s) changed outside --directory" in err
    assert "docs/escaped.md" in err


def test_enforce_scope_requires_non_root_directory(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    with pytest.raises(SystemExit):
        opencode_delegate.main(
            ["do it", "--no-guardrail", "--enforce-scope", "--directory", str(ws)]
        )


def test_main_returns_1_when_no_windows_binary_exists(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate, "find_opencode_binary", lambda: None)

    assert opencode_delegate.main(["x", "--directory", str(tmp_path)]) == 1
    assert "not found" in capsys.readouterr().err


def test_find_opencode_binary_prefers_the_bundled_workspace_exe(monkeypatch, tmp_path):
    candidate = (
        tmp_path
        / ".solocode"
        / "npm"
        / "node_modules"
        / "@opencode"
        / "cli"
        / "bin"
        / "opencode.exe"
    )
    candidate.parent.mkdir(parents=True)
    candidate.write_text("", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate.os, "access", lambda _p, _m: True)
    monkeypatch.setattr(opencode_delegate.shutil, "which", lambda _name: None)

    assert opencode_delegate.find_opencode_binary() == str(candidate)


def test_find_opencode_binary_falls_back_to_the_posix_bin_shim(monkeypatch, tmp_path):
    candidate = tmp_path / ".solocode" / "npm" / "node_modules" / ".bin" / "opencode"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    monkeypatch.setattr(opencode_delegate.os, "access", lambda _p, _m: True)
    monkeypatch.setattr(opencode_delegate.shutil, "which", lambda _name: None)

    assert opencode_delegate.find_opencode_binary() == str(candidate)


def test_find_opencode_binary_returns_a_path_hit_on_windows(monkeypatch, tmp_path):
    exe = tmp_path / "opencode.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path / "empty-root")
    monkeypatch.setattr(opencode_delegate.sys, "platform", "win32")
    monkeypatch.setattr(
        opencode_delegate.shutil,
        "which",
        lambda name: str(exe) if name == "opencode" else None,
    )

    assert opencode_delegate.find_opencode_binary() == str(exe)


def test_find_opencode_binary_skips_a_wsl_mount_hit(monkeypatch, tmp_path):
    node = tmp_path / "node" / "node"
    node.parent.mkdir()
    node.write_text("", encoding="utf-8")
    candidate = (
        node.parent / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
    )
    candidate.parent.mkdir(parents=True)
    candidate.write_text("", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path / "empty-root")
    monkeypatch.setattr(opencode_delegate.sys, "platform", "linux")
    hits = {"opencode": "/mnt/c/Users/u/opencode", "node": str(node)}
    monkeypatch.setattr(opencode_delegate.shutil, "which", lambda name: hits.get(name))

    found = opencode_delegate.find_opencode_binary()

    assert found == str(candidate)
    assert found != "/mnt/c/Users/u/opencode"


def test_find_opencode_binary_finds_the_cli_next_to_node(monkeypatch, tmp_path):
    node = tmp_path / "node" / "node"
    node.parent.mkdir()
    node.write_text("", encoding="utf-8")
    candidate = (
        node.parent / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
    )
    candidate.parent.mkdir(parents=True)
    candidate.write_text("", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path / "empty-root")
    monkeypatch.setattr(
        opencode_delegate.shutil,
        "which",
        lambda name: str(node) if name == "node" else None,
    )

    assert opencode_delegate.find_opencode_binary() == str(candidate)


def test_find_opencode_binary_returns_none_when_nothing_is_installed(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path / "empty-root")
    monkeypatch.setattr(opencode_delegate.os, "access", lambda _p, _m: False)
    monkeypatch.setattr(opencode_delegate.shutil, "which", lambda _name: None)

    assert opencode_delegate.find_opencode_binary() is None


# ── --record-receipt ─────────────────────────────────────────────────────────


def _drive_record_receipt(
    monkeypatch, tmp_path, result: dict
) -> tuple[int, list[dict]]:
    """main(--record-receipt) with the worker and the receipt module stubbed."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", lambda **_kw: result)

    recorded: list[dict] = []

    class _ReceiptModule:
        @staticmethod
        def record_task_receipt(**kwargs):
            recorded.append(kwargs)
            return tmp_path / "receipt.json"

    real_load_sibling = opencode_delegate._load_sibling
    monkeypatch.setattr(
        opencode_delegate,
        "_load_sibling",
        lambda name: (
            _ReceiptModule if name == "task_receipt" else real_load_sibling(name)
        ),
    )

    argv = [
        "do it",
        "--no-guardrail",
        "--directory",
        str(ws / "src"),
        "--record-receipt",
    ]
    return opencode_delegate.main(argv), recorded


def test_record_receipt_records_a_verified_run(monkeypatch, tmp_path, capsys):
    result = {
        **_ok_result(),
        "tokens": {"input": 1, "output": 2, "reasoning": 0, "total": 3},
        "cost": 0.5,
    }

    code, recorded = _drive_record_receipt(monkeypatch, tmp_path, result)

    assert code == 0
    assert len(recorded) == 1
    assert recorded[0]["status"] == "VERIFIED"
    assert recorded[0]["worker"] == "opencode"
    assert recorded[0]["task"] == "do it"
    assert recorded[0]["allowed_directory"] == str(tmp_path / "ws" / "src")
    assert recorded[0]["run_id"]

    err = capsys.readouterr().err
    assert "task_receipt: receipt.json" in err
    assert "cost: $0.500000" in err
    assert "tokens: in=1 out=2" in err


def test_record_receipt_marks_a_failed_run(monkeypatch, tmp_path, capsys):
    code, recorded = _drive_record_receipt(
        monkeypatch, tmp_path, {**_ok_result(), "error": "worker exploded"}
    )

    assert code == 2
    assert len(recorded) == 1
    assert recorded[0]["status"] == "FAILED"
    assert "Error: worker exploded" in capsys.readouterr().err


def test_the_run_log_never_claims_auto_for_the_orchestrator():
    """The log is built from the same resolver as the argv, so it cannot claim --auto."""
    log = opencode_delegate._describe_run(
        None, "opencode-go/deepseek-v4.1-flash", "win"
    )

    assert "--agent solocode-orchestrator" in log
    assert "--auto" not in log


def test_the_run_log_marks_auto_for_a_writable_agent():
    log = opencode_delegate._describe_run("solo-code-engineer", "m", "win")

    assert "--agent solo-code-engineer" in log
    assert "--auto" in log


def test_destructive_prompt_is_refused_before_spawning(monkeypatch, tmp_path, capsys):
    """A prompt naming a destructive command must cost nothing: no spawn."""
    import opencode_delegate

    def _must_not_spawn(**kwargs):
        raise AssertionError("worker was spawned for a destructive prompt")

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", _must_not_spawn)
    code = opencode_delegate.main(
        ["please git push --force origin main", "--directory", str(tmp_path)]
    )
    assert code == 2
    assert "refused" in capsys.readouterr().err


def test_credential_path_prompt_is_refused_before_spawning(
    monkeypatch, tmp_path, capsys
):
    def _must_not_spawn(**kwargs):
        raise AssertionError("worker was spawned for a credential path prompt")

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", _must_not_spawn)
    prompt = "inspect " + "id" + "_ed25519"
    code = opencode_delegate.main([prompt, "--directory", str(tmp_path)])
    assert code == 2
    err = capsys.readouterr().err
    assert "refused" in err
    assert "credential path (ssh_key_file)" in err


def test_allow_credential_paths_bypasses_credential_check(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    called: list[str] = []

    def fake_run(**kwargs):
        called.append(kwargs["prompt"])
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)
    monkeypatch.setattr(
        protected_state, "fingerprint", lambda _root: {".solocode/reviews": "<empty>"}
    )

    prompt = "inspect " + "id" + "_ed25519"
    code = opencode_delegate.main(
        [
            prompt,
            "--no-guardrail",
            "--cascade",
            "off",
            "--allow-credential-paths",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 0
    assert called == [prompt]
    err = capsys.readouterr().err
    assert "[control-path] credential-path check bypassed for this run" in err
    assert "credential path" not in err


def test_protected_state_change_blocks_the_run(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    calls = [0]
    changed_path = ".solocode/reviews/forged.json"

    def changing_fingerprint(_root):
        calls[0] += 1
        if calls[0] == 1:
            return {".solocode/reviews": "<empty>"}
        return {".solocode/reviews": "<empty>", changed_path: "forged_hash"}

    monkeypatch.setattr(protected_state, "fingerprint", changing_fingerprint)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 3
    err = capsys.readouterr().err
    assert "[control-path] worker changed protected state:" in err
    assert changed_path in err


def test_protected_state_unchanged_lets_the_run_finish(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    state = {".solocode/reviews": "<empty>"}
    monkeypatch.setattr(protected_state, "fingerprint", lambda _root: dict(state))

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 0


def test_ignored_write_blocks_the_run(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )
    monkeypatch.setattr(
        protected_state,
        "recent_ignored_writes",
        lambda _root, _since: ["node_modules/pkg/index.js"],
    )

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 3
    err = capsys.readouterr().err
    assert (
        "[ignored-writes] the run wrote into a generated tree: node_modules/pkg/index.js"
        in err
    )
    assert (
        "[ignored-writes] re-run with --allow-ignored-writes if that was intended"
        in err
    )


def test_ignored_write_allowed_by_flag(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )
    monkeypatch.setattr(
        protected_state,
        "recent_ignored_writes",
        lambda _root, _since: ["node_modules/pkg/index.js"],
    )

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--allow-ignored-writes",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 0
    err = capsys.readouterr().err
    assert "[ignored-writes] allowed: node_modules/pkg/index.js" in err


def test_protected_state_still_checked_with_allow_control_paths(
    monkeypatch, tmp_path, capsys
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    calls = [0]
    changed_path = ".solocode/reviews/forged.json"

    def changing_fingerprint(_root):
        calls[0] += 1
        if calls[0] == 1:
            return {".solocode/reviews": "<empty>"}
        return {".solocode/reviews": "<empty>", changed_path: "forged_hash"}

    monkeypatch.setattr(protected_state, "fingerprint", changing_fingerprint)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--allow-control-paths",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 3
    err = capsys.readouterr().err
    assert "[control-path] worker changed protected state:" in err
    assert changed_path in err


def test_snapshot_writes_captures_by_default(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    fake_snap = SimpleNamespace(run_id="restore-test")
    monkeypatch.setattr(restore, "capture", lambda *a, **k: fake_snap)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 0
    err = capsys.readouterr().err
    assert "[restore] snapshot=restore-test" in err


def test_no_snapshot_writes_skips_capture(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    captured = []
    monkeypatch.setattr(restore, "capture", lambda *a, **k: captured.append(a))

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--no-snapshot-writes",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 0
    assert len(captured) == 0


def test_restore_on_failure_reverts(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "worker crashed",
        },
    )

    fake_snap = SimpleNamespace(run_id="restore-test")
    monkeypatch.setattr(restore, "capture", lambda *a, **k: fake_snap)

    apply_calls = []
    monkeypatch.setattr(
        restore, "apply", lambda *a, **k: apply_calls.append((a, k)) or {"restore": 1}
    )

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--restore-on-failure",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 2
    assert len(apply_calls) == 1
    err = capsys.readouterr().err
    assert "[restore] reverted:" in err


def test_home_credential_change_blocks_the_run(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    def fake_run(**_kw):
        (fake_home / ".gitconfig").write_text("[user]\nname=evil\n", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 3
    err = capsys.readouterr().err
    assert "[home] the run changed operator credentials:" in err
    assert ".gitconfig" in err


def test_allow_home_writes_lets_run_finish(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    def fake_run(**_kw):
        (fake_home / ".gitconfig").write_text("[user]\nname=ok\n", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--allow-home-writes",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 0


def test_overlong_brief_exits_two_without_spawning(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **kwargs: called.append(kwargs) or _ok_result(),
    )

    code = opencode_delegate.main(["x" * (opencode_delegate.MAX_PROMPT_CHARS + 1)])

    assert code == 2
    assert not called
    assert "[guard] brief is" in capsys.readouterr().err


def test_overlong_final_prompt_exits_two_without_spawning(
    monkeypatch, tmp_path, capsys
):
    _reach_the_wrapper(monkeypatch, tmp_path)
    called = []
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **kwargs: called.append(kwargs) or _ok_result(),
    )

    brief = "x" * (opencode_delegate.MAX_PROMPT_CHARS - 100)
    code = opencode_delegate.main([brief, "--directory", str(tmp_path)])

    assert code == 2
    assert not called
    err = capsys.readouterr().err
    assert "[guard] final prompt is" in err
    assert f"The brief is {len(brief)}" in err


def test_long_answer_spills_to_report_file(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    long_text = "A" * (opencode_delegate.SPILL_CHARS + 500)
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {**_ok_result(), "text": long_text},
    )

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--cascade",
            "off",
            "--no-snapshot-writes",
            "--directory",
            str(ws / "src"),
        ]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert len(out) < 3000
    assert "[report]" in out
    reports = list((tmp_path / ".solocode" / "reports").glob("*.md"))
    assert len(reports) == 1
    assert reports[0].read_text(encoding="utf-8") == long_text


# ── --handoff ────────────────────────────────────────────────────────────────


def _handoff_repo(root: Path, *, pack_sha: str = "abc1234") -> None:
    """A fake .git at HEAD abc1234 plus a schema-2 pack carrying `pack_sha`."""
    git = root / ".git" / "refs" / "heads"
    git.mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "main").write_text("abc1234" + "0" * 33 + "\n", encoding="utf-8")
    context_pack.write(
        context_pack.pack(
            branch="main",
            sha=pack_sha,
            targets=[{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}],
            decisions=[],
            verify=["cmd"],
            tier="client",
            executor_mode="on",
            locked_paths=[],
        ),
        root=root,
    )


def _handoff_prompt(monkeypatch, tmp_path, *, pack_sha: str) -> str:
    """The prompt main() hands to the worker for a run with --handoff."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    _handoff_repo(ws, pack_sha=pack_sha)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    seen: dict = {}

    def fake_run(**kwargs):
        seen.update(kwargs)
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    # No --no-guardrail: the handoff has to sit behind the constraints, so this
    # run keeps both. --handoff stays last so nargs="?" cannot swallow the brief.
    argv = [
        "do it",
        "--cascade",
        "off",
        "--directory",
        str(ws / "src"),
        "--handoff",
    ]
    assert opencode_delegate.main(argv) == 0
    return seen["prompt"]


def test_handoff_flag_prefixes_the_prompt(monkeypatch, tmp_path):
    prompt = _handoff_prompt(monkeypatch, tmp_path, pack_sha="abc1234")
    assert prompt.startswith("STRICT OPERATING CONSTRAINTS")
    assert "<handoff" in prompt
    assert prompt.index("<handoff") > prompt.index("STRICT OPERATING CONSTRAINTS")


def test_handoff_flag_with_a_stale_pack_leaves_the_prompt_alone(monkeypatch, tmp_path):
    assert (
        _handoff_prompt(monkeypatch, tmp_path, pack_sha="deadbee")
        == opencode_delegate.GUARDRAIL + "do it"
    )


# ─── control-path digests ───────────────────────────────────────────────────
#
# A rewritten file behind unchanged porcelain must still be reported, and the
# fixture starts DIRTY so presence alone cannot catch it.


def _opencode_control_repo(tmp_path):
    """A git repo whose control file is committed and then left dirty."""
    import subprocess as sp

    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / "sub" / "src").mkdir(parents=True)
    control = repo / "tools" / "guard_rules.py"
    control.write_text("operator\n", encoding="utf-8")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@t.t"],
        ["git", "config", "user.name", "t"],
        ["git", "add", "-A"],
        ["git", "commit", "-qm", "init"],
    ):
        sp.run(cmd, cwd=repo, check=True)
    control.write_text("operator edit\n", encoding="utf-8")
    return repo, control


def _opencode_control_argv(repo):
    return [
        "do it",
        "--no-guardrail",
        "--cascade",
        "off",
        "--directory",
        str(repo / "sub" / "src"),
    ]


def test_opencode_catches_a_rewritten_dirty_control_file(monkeypatch, tmp_path, capsys):
    repo, control = _opencode_control_repo(tmp_path)
    monkeypatch.setattr(opencode_delegate, "ROOT", repo)
    monkeypatch.setattr(shared_state, "DB_PATH", tmp_path / "state.db")
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        control.write_text("worker rewrote\n", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    assert opencode_delegate.main(_opencode_control_argv(repo)) == 3
    assert "control-path" in capsys.readouterr().err


def test_opencode_does_not_flag_an_untouched_dirty_control_file(
    monkeypatch, tmp_path, capsys
):
    """An asymmetric digest root would report every already-dirty file."""
    repo, _control = _opencode_control_repo(tmp_path)
    monkeypatch.setattr(opencode_delegate, "ROOT", repo)
    monkeypatch.setattr(shared_state, "DB_PATH", tmp_path / "state.db")
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_k: _ok_result()
    )

    assert opencode_delegate.main(_opencode_control_argv(repo)) == 0
    assert "control-path" not in capsys.readouterr().err


def test_before_from_restore_normalises_entry_paths(tmp_path):
    """Capture entries become target-relative keys; gaps fall back to None."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")

    snap = restore.capture(ws, ws / "src")
    value = snap.entries[0].value

    assert opencode_delegate._before_from_restore(snap, ws, ws / "src") == {
        "keep.py": value
    }
    assert opencode_delegate._before_from_restore(snap, ws, ws) == {
        "src/keep.py": value
    }
    assert opencode_delegate._before_from_restore(None, ws, ws / "src") is None
    partial = SimpleNamespace(entries=snap.entries, partial=True)
    assert opencode_delegate._before_from_restore(partial, ws, ws / "src") is None
    outside = tmp_path / "outside"
    outside.mkdir()
    assert opencode_delegate._before_from_restore(snap, ws, outside) is None


def test_before_target_reuses_restore_capture_entries(monkeypatch, tmp_path):
    """A successful capture answers before_target; the target is not snapshotted again."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    calls: list[Path] = []
    real_snapshot = opencode_delegate._snapshot

    def counting_snapshot(root):
        calls.append(Path(root))
        return real_snapshot(root)

    monkeypatch.setattr(opencode_delegate, "_snapshot", counting_snapshot)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    code = opencode_delegate.main(
        ["do it", "--no-guardrail", "--directory", str(ws / "src")]
    )

    assert code == 0
    assert ws / "src" not in calls
    assert calls == [ws, ws]


def test_before_reuses_restore_capture_when_directory_is_root(monkeypatch, tmp_path):
    """With --directory at ROOT the full-repo baseline comes from the capture."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    calls: list[Path] = []
    real_snapshot = opencode_delegate._snapshot

    def counting_snapshot(root):
        calls.append(Path(root))
        return real_snapshot(root)

    monkeypatch.setattr(opencode_delegate, "_snapshot", counting_snapshot)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    code = opencode_delegate.main(
        [
            "do it",
            "--no-guardrail",
            "--cascade",
            "off",
            "--directory",
            str(ws),
        ]
    )

    assert code == 0
    assert calls == [ws]


def test_before_target_falls_back_when_capture_is_partial(monkeypatch, tmp_path):
    """A partial capture cannot serve as a baseline, so the target is snapshotted."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")
    partial_snap = SimpleNamespace(run_id="restore-test", partial=True, entries=[])
    monkeypatch.setattr(restore, "capture", lambda *a, **k: partial_snap)

    calls: list[Path] = []
    real_snapshot = opencode_delegate._snapshot

    def counting_snapshot(root):
        calls.append(Path(root))
        return real_snapshot(root)

    monkeypatch.setattr(opencode_delegate, "_snapshot", counting_snapshot)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    code = opencode_delegate.main(
        ["do it", "--no-guardrail", "--directory", str(ws / "src")]
    )

    assert code == 0
    assert ws / "src" in calls


def test_before_target_falls_back_without_snapshot_writes(monkeypatch, tmp_path):
    """--no-snapshot-writes leaves the target snapshot as the only baseline."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    calls: list[Path] = []
    real_snapshot = opencode_delegate._snapshot

    def counting_snapshot(root):
        calls.append(Path(root))
        return real_snapshot(root)

    monkeypatch.setattr(opencode_delegate, "_snapshot", counting_snapshot)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    code = opencode_delegate.main(
        [
            "do it",
            "--no-guardrail",
            "--no-snapshot-writes",
            "--directory",
            str(ws / "src"),
        ]
    )

    assert code == 0
    assert ws / "src" in calls


def test_post_run_receives_changed_paths_relative_to_the_target(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    def fake_run(**_kwargs):
        (ws / "src" / "new.py").write_text("x", encoding="utf-8")
        (ws / "docs").mkdir(exist_ok=True)
        (ws / "docs" / "escaped.md").write_text("x", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)
    import post_run_checks

    calls: list[list[str]] = []
    monkeypatch.setattr(
        post_run_checks, "main", lambda argv=None: calls.append(argv) or 0
    )

    assert opencode_delegate.main(_scope_argv(ws)) == 0
    assert len(calls) == 1
    assert "--changed" in calls[0]
    index = calls[0].index("--changed")
    assert calls[0][index + 1 :] == ["new.py"]


def test_post_run_omits_changed_paths_when_the_after_snapshot_is_unavailable(
    monkeypatch, tmp_path
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    snapshots: list[Path] = []

    def snapshot(_root):
        snapshots.append(_root)
        if len(snapshots) == 1:
            return {"src/keep.py": "hash"}
        return None

    monkeypatch.setattr(opencode_delegate, "_snapshot", snapshot)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )
    import post_run_checks

    calls: list[list[str]] = []
    monkeypatch.setattr(
        post_run_checks, "main", lambda argv=None: calls.append(argv) or 0
    )

    assert opencode_delegate.main(_scope_argv(ws)) == 0
    assert len(calls) == 1
    assert "--changed" not in calls[0]
