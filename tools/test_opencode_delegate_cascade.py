#!/usr/bin/env python3
"""
OpenCode Delegate — cascade fallback tests
==========================================
Fallback chain rotation, Kilo arm, worktree handling, circuit breaker wiring,
strict scope failures and cascade budgets.

Core cases live in tools/test_opencode_delegate.py; WSL cases live in
tools/test_opencode_delegate_wsl.py.

Usage:
    python -m pytest tools/test_opencode_delegate_cascade.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import tier_gate  # noqa: E402
import worktree  # noqa: E402
from test_opencode_delegate_testkit import (  # noqa: E402
    _REAL_RUN_KILO_FALLBACK,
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

from tools import opencode_delegate  # noqa: E402


def test_looks_like_model_exhausted():
    """Tightened quota markers match only actual exhaustion/routing failures."""
    assert opencode_delegate._looks_like_model_exhausted("429 Too Many Requests")
    assert opencode_delegate._looks_like_model_exhausted(
        "Resource exhausted: quota exceeded"
    )
    assert opencode_delegate._looks_like_model_exhausted(
        "You have insufficient credits"
    )
    assert opencode_delegate._looks_like_model_exhausted(
        "provider.no-route: Model unavailable"
    )
    assert opencode_delegate._looks_like_model_exhausted("Rate limit reached for model")

    # Regular runtime errors must NOT be mistaken for quota exhaustion
    assert not opencode_delegate._looks_like_model_exhausted(
        "syntax error: unexpected token"
    )
    assert not opencode_delegate._looks_like_model_exhausted(
        "insufficient arguments supplied to command"
    )
    assert not opencode_delegate._looks_like_model_exhausted(
        "FileNotFoundError: no such file"
    )
    assert not opencode_delegate._looks_like_model_exhausted("unknown error: disk full")


def test_fallback_chain_rotates_on_quota_error(monkeypatch, tmp_path):
    """When a model in the DeepSeek chain hits quota error, it rotates to next."""
    attempted_models: list[str] = []
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)

    def fake_run_opencode_cli(*args, **kwargs):
        m = kwargs.get("model")
        attempted_models.append(m)
        if len(attempted_models) == 1:
            return {"text": "", "error": "HTTP 429: insufficient credits"}
        return {"text": "Success from fallback model", "error": None}

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run_opencode_cli)
    monkeypatch.setattr(
        opencode_delegate, "find_opencode_binary", lambda: "/bin/opencode"
    )

    code = opencode_delegate.main(
        [
            "--model",
            "opencode/deepseek-v4.1-flash-free",
            "--directory",
            str(tmp_path),
            "test prompt",
        ]
    )
    assert code == 0
    assert len(attempted_models) == 2
    assert attempted_models[0] == "opencode/deepseek-v4.1-flash-free"
    assert attempted_models[1] == "opencode/deepseek-v4.1-flash"


def test_fallback_chain_rotates_on_a_retryable_error(monkeypatch, tmp_path):
    """A retryable failure moves to the next model, not straight to Kilo.

    The chain only rotated on quota markers before the arm cascade existed; the
    operator asked for the two providers that serve this model to be tried in
    turn, so any retryable failure rotates now.
    """
    attempted: list[str] = []
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)

    def fake_run(**kwargs):
        attempted.append(kwargs.get("model"))
        return {"text": "", "error": "TypeError: null pointer in task execution"}

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)
    monkeypatch.setattr(
        opencode_delegate, "find_opencode_binary", lambda: "/bin/opencode"
    )

    code = opencode_delegate.main(
        [
            "--model",
            "opencode/deepseek-v4.1-flash-free",
            "--cascade",
            "off",
            "--directory",
            str(tmp_path),
            "test prompt",
        ]
    )
    assert code == 2
    assert len(attempted) > 1
    assert attempted[0] == "opencode/deepseek-v4.1-flash-free"


# ── _check_scope strict mode fails closed ────────────────────────────────────


def test_strict_scope_without_a_before_snapshot_fails_closed(tmp_path, capsys):
    code = opencode_delegate._check_scope(
        None,
        str(tmp_path),
        {},
        enforce=True,
        before_exc=RuntimeError("before snapshot failed"),
    )

    assert code == opencode_delegate.SCOPE_ERROR_EXIT_CODE
    assert "scope: snapshot unavailable (RuntimeError)" in capsys.readouterr().err


def test_strict_scope_raising_after_snapshot_fails_closed(
    monkeypatch, tmp_path, capsys
):
    def raising_snapshot(_root):
        raise RuntimeError("after snapshot failed")

    monkeypatch.setattr(opencode_delegate, "_snapshot", raising_snapshot)

    code = opencode_delegate._check_scope(
        {"src/keep.py": "hash"}, str(tmp_path), {}, enforce=True
    )

    assert code == opencode_delegate.SCOPE_ERROR_EXIT_CODE
    assert "scope: snapshot unavailable (RuntimeError)" in capsys.readouterr().err


def test_strict_scope_missing_after_snapshot_fails_closed(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: None)

    code = opencode_delegate._check_scope(
        {"src/keep.py": "hash"}, str(tmp_path), {}, enforce=True
    )

    assert code == opencode_delegate.SCOPE_ERROR_EXIT_CODE
    assert "after snapshot missing" in capsys.readouterr().err


def test_strict_scope_raising_diff_fails_closed(monkeypatch, tmp_path, capsys):
    class _RaisingSnapshot:
        @staticmethod
        def changed_workspace_paths(_before, _after):
            raise RuntimeError("diff failed")

    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(
        opencode_delegate, "_load_sibling", lambda _name: _RaisingSnapshot
    )

    code = opencode_delegate._check_scope(
        {"src/keep.py": "hash"}, str(tmp_path), {}, enforce=True
    )

    assert code == opencode_delegate.SCOPE_ERROR_EXIT_CODE
    assert "scope: snapshot unavailable (RuntimeError)" in capsys.readouterr().err


# ── cascade fallback tests ───────────────────────────────────────────────────


def test_cascade_consults_the_retryable_check(monkeypatch, tmp_path, capsys):
    """The cascade asks the classifier before it retries.

    The classification itself is covered by test_retryable_failure_classification;
    this test proves the wiring, so stubbing the classifier here is the point.
    """
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_retryable_failure", lambda _res: False)

    kilo_called = []
    monkeypatch.setattr(
        opencode_delegate,
        "_run_kilo_fallback",
        lambda *args, **kwargs: kilo_called.append(True),
    )
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "policy refusal",
        },
    )

    code = opencode_delegate.main(
        ["do task", "--no-guardrail", "--directory", str(ws / "src")]
    )
    assert code != 0
    assert not kilo_called
    err = capsys.readouterr().err
    assert "[cascade] skipped: policy refusal, not an arm failure" in err


def test_cascade_skips_when_tree_changed(monkeypatch, tmp_path, capsys):
    """A failed arm that already wrote must not be followed by a second writer.

    The comparison is by content hash, because porcelain cannot see a file that
    was already dirty before the run and is then modified again.
    """
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    calls: list[int] = []

    def changing_snapshot(_root):
        calls.append(1)
        # The first two calls are the baselines, the rest are the after-look.
        return {"src/keep.py": "hash"} if len(calls) <= 2 else {"src/keep.py": "new"}

    monkeypatch.setattr(opencode_delegate, "_snapshot", changing_snapshot)
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")

    kilo_called = []
    monkeypatch.setattr(
        opencode_delegate,
        "_run_kilo_fallback",
        lambda *args, **kwargs: kilo_called.append(True),
    )
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "arm failure",
        },
    )

    code = opencode_delegate.main(
        ["do task", "--no-guardrail", "--directory", str(ws / "src")]
    )
    assert code != 0
    assert not kilo_called
    err = capsys.readouterr().err
    assert "already changed the tree" in err


def test_cascade_uses_kilo_when_tree_clean(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate, "_snapshot", lambda _root: {"file.txt": "hash1"}
    )
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    kilo_called = []

    def fake_kilo(*_args, **_kwargs):
        kilo_called.append(True)
        return {
            "text": "KILO SUCCESS OUTPUT",
            "events": [],
            "session_id": "kilo-1",
            "tokens": None,
            "cost": None,
            "error": None,
        }

    monkeypatch.setattr(opencode_delegate, "_run_kilo_fallback", fake_kilo)
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "opencode crashed",
        },
    )

    code = opencode_delegate.main(
        ["do task", "--no-guardrail", "--directory", str(ws / "src")]
    )
    assert code == 0
    assert kilo_called
    out, err = capsys.readouterr()
    assert "KILO SUCCESS OUTPUT" in out
    assert "[cascade] opencode arm failed (opencode crashed)" in err


def test_cascade_kilo_empty_stdout_keeps_primary_error(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate, "_snapshot", lambda _root: {"file.txt": "hash1"}
    )
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")
    monkeypatch.setattr(
        opencode_delegate, "_run_kilo_fallback", _REAL_RUN_KILO_FALLBACK
    )

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    recorded: list[dict] = []

    class _ReceiptModule:
        @staticmethod
        def record_task_receipt(**kwargs):
            recorded.append(kwargs)
            return tmp_path / "receipt.json"

    class _EmptySessionControl:
        @staticmethod
        def run_with_tree_kill(argv, **_kwargs):
            return opencode_delegate.subprocess.CompletedProcess(argv, 0, "   \n", "")

    real_load_sibling = opencode_delegate._load_sibling
    monkeypatch.setattr(
        opencode_delegate,
        "_load_sibling",
        lambda name: (
            _ReceiptModule
            if name == "task_receipt"
            else _EmptySessionControl
            if name == "session_control"
            else real_load_sibling(name)
        ),
    )

    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "opencode crashed",
            "arm": "opencode",
        },
    )

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--no-snapshot-writes",
            "--record-receipt",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "[cascade] kilo arm exited 0 with no answer" in err
    assert "Error: opencode crashed" in err
    assert len(recorded) == 1
    assert recorded[0]["status"] == "FAILED"
    finish = _usage_rows(tmp_path / "opencode-usage.jsonl")[-1]
    assert finish["error"] == "opencode crashed"
    assert finish["arm"] == "opencode"


def test_cascade_off_never_calls_kilo(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    kilo_called = []
    monkeypatch.setattr(
        opencode_delegate,
        "_run_kilo_fallback",
        lambda *args, **kwargs: kilo_called.append(True),
    )
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "arm crashed",
        },
    )

    code = opencode_delegate.main(
        [
            "do task",
            "--cascade",
            "off",
            "--no-guardrail",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code != 0
    assert not kilo_called
    err = capsys.readouterr().err
    assert "already changed the tree" not in err
    assert "kilo arm" not in err


def test_retryable_failure_classification():
    assert (
        opencode_delegate._retryable_failure({"error": "CLI process exited 1"}) is True
    )
    assert opencode_delegate._retryable_failure({"error": "connection timeout"}) is True
    assert (
        opencode_delegate._retryable_failure(
            {"error": "scope: paths changed outside directory"}
        )
        is False
    )
    assert (
        opencode_delegate._retryable_failure(
            {"error": "control-path violation detected"}
        )
        is False
    )
    assert (
        opencode_delegate._retryable_failure({"error": "control path violation"})
        is False
    )
    assert (
        opencode_delegate._retryable_failure({"error": "tier refusal for provider"})
        is False
    )
    assert opencode_delegate._retryable_failure({"error": None}) is False
    assert opencode_delegate._retryable_failure({"error": ""}) is False
    assert opencode_delegate._retryable_failure({}) is False


def test_kilo_arm_never_adds_a_second_guardrail(monkeypatch):
    """The prompt already carries one guardrail; the arm must not add another.

    Measured 2026-11-24: with two preambles the Kilo worker spent its budget
    reading files and timed out on a one-line prompt.
    """
    seen: dict = {}
    monkeypatch.setattr(
        opencode_delegate, "_run_kilo_fallback", _REAL_RUN_KILO_FALLBACK
    )

    class _FakeSessionControl:
        @staticmethod
        def run_with_tree_kill(argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs
            return opencode_delegate.subprocess.CompletedProcess(argv, 0, "OK\n", "")

    monkeypatch.setattr(
        opencode_delegate, "_load_sibling", lambda _name: _FakeSessionControl
    )
    ns = SimpleNamespace(directory="src", timeout=42, no_guardrail=False)
    result = opencode_delegate._run_kilo_fallback("brief", ns)

    assert result is not None and result["text"] == "OK\n"
    assert result["arm"] == "kilo"
    argv = seen["argv"]
    assert "--no-guardrail" in argv
    assert argv[argv.index("--model") + 1] == opencode_delegate.KILO_FALLBACK_MODEL
    assert argv[argv.index("--timeout") + 1] == "42"
    assert argv[argv.index("--directory") + 1] == "src"
    assert "--ensure-server" in argv
    assert seen["kwargs"]["timeout"] == 52


def test_kilo_arm_timeout_returns_none(monkeypatch):
    """The arm is optional: a timeout must degrade to None, not escape."""
    monkeypatch.setattr(
        opencode_delegate, "_run_kilo_fallback", _REAL_RUN_KILO_FALLBACK
    )

    class _TimeoutSessionControl:
        @staticmethod
        def run_with_tree_kill(argv, **kwargs):
            raise opencode_delegate.subprocess.TimeoutExpired(
                argv, kwargs.get("timeout")
            )

    monkeypatch.setattr(
        opencode_delegate, "_load_sibling", lambda _name: _TimeoutSessionControl
    )
    ns = SimpleNamespace(directory="src", timeout=42, no_guardrail=False)

    assert opencode_delegate._run_kilo_fallback("brief", ns) is None


def test_cascade_reuses_the_worktree_and_never_nests(monkeypatch, tmp_path):
    """The kilo arm inherits the outer tree; --worktree there would fork it twice."""
    monkeypatch.setattr(
        opencode_delegate, "_run_kilo_fallback", _REAL_RUN_KILO_FALLBACK
    )
    wt_path = tmp_path / "wt"
    wt_path.mkdir()

    seen: dict = {}

    class _FakeSessionControl:
        @staticmethod
        def run_with_tree_kill(argv, **kwargs):
            seen["argv"] = argv
            return opencode_delegate.subprocess.CompletedProcess(argv, 0, "OK\n", "")

    real_loader = opencode_delegate._load_sibling

    def loader(name):
        if name == "session_control":
            return _FakeSessionControl
        return real_loader(name)

    monkeypatch.setattr(opencode_delegate, "_load_sibling", loader)

    ns = SimpleNamespace(directory=str(wt_path), timeout=42, no_guardrail=False)
    result = opencode_delegate._run_kilo_fallback("brief", ns)

    assert result is not None and result["text"] == "OK\n"
    argv = seen["argv"]
    assert "--worktree" not in argv
    assert argv[argv.index("--directory") + 1] == str(wt_path)


def test_worktree_refuses_a_dirty_tree(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    monkeypatch.setattr(worktree, "dirty_paths", lambda _root: ["src/x.py"])
    created: list[tuple] = []
    monkeypatch.setattr(worktree, "create", lambda *a, **k: created.append(a))

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--worktree",
            "--cascade",
            "off",
            "--directory",
            str(ws),
        ]
    )
    assert code == 7
    assert len(created) == 0
    err = capsys.readouterr().err
    assert (
        "[worktree] refused: uncommitted changes would not exist in the worktree" in err
    )


def test_worktree_swaps_the_directory(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    seen_dir: list[str | None] = []

    def fake_run(**kwargs):
        seen_dir.append(kwargs.get("directory"))
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    wt_path = ws / ".solocode" / "worktrees" / "task-1"
    fake_wt = SimpleNamespace(path=wt_path, branch="jev/task-1")
    monkeypatch.setattr(worktree, "dirty_paths", lambda _root: [])
    monkeypatch.setattr(worktree, "create", lambda *a, **k: fake_wt)
    monkeypatch.setattr(worktree, "summary", lambda _path: "")

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--worktree",
            "--cascade",
            "off",
            "--directory",
            str(ws),
        ]
    )
    assert code == 0
    assert seen_dir == [str(wt_path)]


def test_main_worktree_cascade_uses_the_created_worktree(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    wt_path = ws / ".solocode" / "worktrees" / "task-1"
    (wt_path / "src").mkdir(parents=True)
    fake_wt = SimpleNamespace(path=wt_path, branch="jev/x")
    monkeypatch.setattr(worktree, "dirty_paths", lambda _root: [])
    monkeypatch.setattr(worktree, "create", lambda *a, **k: fake_wt)
    monkeypatch.setattr(worktree, "summary", lambda _path: "")

    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "provider exploded",
        },
    )

    handed: list[str] = []

    def spy_kilo(_prompt, args, **_kwargs):
        handed.append(args.directory)
        return {
            "text": "ok",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": None,
            "arm": "kilo",
        }

    monkeypatch.setattr(opencode_delegate, "_run_kilo_fallback", spy_kilo)

    code = opencode_delegate.main(
        ["do it", "--no-guardrail", "--worktree", "--directory", str(ws / "src")]
    )

    assert code == 0
    assert handed == [str(wt_path.resolve())]
    assert handed[0].count(".solocode") == 1 and "worktrees" in handed[0]


def test_worktree_allow_dirty_proceeds(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    try:
        import post_run_checks

        monkeypatch.setattr(post_run_checks, "main", lambda _argv: 0)
    except ImportError:
        pass

    run_called: list[bool] = []

    def fake_run(**_kwargs):
        run_called.append(True)
        return _ok_result()

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    wt_path = ws / ".solocode" / "worktrees" / "task-1"
    fake_wt = SimpleNamespace(path=wt_path, branch="jev/task-1")
    monkeypatch.setattr(worktree, "dirty_paths", lambda _root: ["src/x.py"])
    monkeypatch.setattr(worktree, "create", lambda *a, **k: fake_wt)
    monkeypatch.setattr(worktree, "summary", lambda _path: "")

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--worktree",
            "--worktree-allow-dirty",
            "--cascade",
            "off",
            "--directory",
            str(ws),
        ]
    )
    assert code == 0
    assert run_called
    err = capsys.readouterr().err
    assert "[worktree] warning: 1 uncommitted path(s) are not in the worktree" in err


def test_nonzero_exit_with_events_is_an_error(monkeypatch, tmp_path):
    stream = '{"type":"step_start","sessionID":"ses_abc"}'
    monkeypatch.setattr(
        opencode_delegate.subprocess,
        "Popen",
        lambda cmd, **k: _FakeProc(stdout=stream, returncode=3),
    )
    result = opencode_delegate.run_opencode_cli(
        prompt="x",
        model="m",
        directory=str(tmp_path),
        opencode_binary="opencode",
    )
    assert result.get("error") is not None
    assert "exit code 3" in result["error"]


def test_cascade_skips_when_a_snapshot_is_unavailable(monkeypatch, tmp_path, capsys):
    """Could not read is not the same as unchanged: skip the cascade."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: None)

    kilo_called = []
    monkeypatch.setattr(
        opencode_delegate,
        "_run_kilo_fallback",
        lambda *args, **kwargs: kilo_called.append(True),
    )
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "arm failure",
        },
    )

    code = opencode_delegate.main(
        ["do task", "--no-guardrail", "--directory", str(ws / "src")]
    )
    assert code != 0
    assert not kilo_called
    assert "tree state could not be read" in capsys.readouterr().err


def test_cascade_budget_stops_the_chain(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    step = [0]

    def fake_time():
        step[0] += 1
        if step[0] == 1:
            return 100.0
        if step[0] == 2:
            return 50.0
        return 200.0

    run_called = []

    def fake_run(**_kw):
        run_called.append(True)
        return {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "rate limit quota exceeded",
        }

    monkeypatch.setattr(opencode_delegate.time, "monotonic", fake_time)
    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--model",
            "opencode/deepseek-v4.1-flash",
            "--cascade-budget",
            "1",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code != 0
    assert run_called
    err = capsys.readouterr().err
    assert "[cascade] budget exhausted before the next attempt" in err


def test_rotation_stops_when_the_tree_changed(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    calls: list[int] = []

    def changing_snapshot(_root):
        calls.append(1)
        return {"src/keep.py": "hash"} if len(calls) <= 2 else {"src/keep.py": "new"}

    monkeypatch.setattr(opencode_delegate, "_snapshot", changing_snapshot)

    attempted_models: list[str] = []

    def fake_run(**kwargs):
        attempted_models.append(kwargs.get("model"))
        return {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "rate limit: 429",
        }

    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--model",
            "opencode-go/deepseek-v4.1-flash",
            "--cascade",
            "off",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code != 0
    assert len(attempted_models) == 1
    err = capsys.readouterr().err
    assert "[model] the tree changed; not rotating to another model" in err


def test_kilo_arm_refuses_the_orchestrator_agent(monkeypatch, capsys):
    monkeypatch.setattr(
        opencode_delegate, "_run_kilo_fallback", _REAL_RUN_KILO_FALLBACK
    )
    args = SimpleNamespace(agent="solocode-orchestrator", directory=".", timeout=900)
    result = opencode_delegate._run_kilo_fallback("prompt", args)
    assert result is None
    err = capsys.readouterr().err
    assert "orchestrator" in err


def test_permission_denial_is_not_retryable():
    assert opencode_delegate._retryable_failure({"error": "permission denied"}) is False


def test_worktree_create_failure_exits_seven(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)

    monkeypatch.setattr(worktree, "dirty_paths", lambda _root: [])

    def fail_create(*_a, **_k):
        raise worktree.WorktreeError("git worktree add failed")

    monkeypatch.setattr(worktree, "create", fail_create)

    run_called: list[dict] = []
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **kwargs: run_called.append(kwargs) or _ok_result(),
    )

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--worktree",
            "--cascade",
            "off",
            "--directory",
            str(ws),
        ]
    )
    assert code == 7
    assert len(run_called) == 0
    err = capsys.readouterr().err
    assert "[worktree] git worktree add failed" in err


def test_tier_gate_refusal_exits_two(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(opencode_delegate, "ROOT", tmp_path)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        tier_gate,
        "refusal_for_project",
        lambda _dir: "tier=client refuses banned provider",
    )
    run_called: list[dict] = []
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **kwargs: run_called.append(kwargs) or _ok_result(),
    )

    code = opencode_delegate.main(
        ["do task", "--no-guardrail", "--directory", str(tmp_path)]
    )
    assert code == 2
    assert len(run_called) == 0
    err = capsys.readouterr().err
    assert "[tier-gate] refused: tier=client refuses banned provider" in err


def test_cascade_budget_exhausted_skips_the_next_attempt(monkeypatch, tmp_path, capsys):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(opencode_delegate, "_snapshot", lambda _root: {})
    monkeypatch.setattr(opencode_delegate, "_git_porcelain", lambda _root: "")
    monkeypatch.setattr(opencode_delegate, "_porcelain_or_none", lambda _root: "")

    step = [0]

    def fake_time():
        step[0] += 1
        if step[0] <= 2:
            return 100.0
        return 200.0

    run_called: list[str] = []

    def fake_run(**kwargs):
        run_called.append(kwargs.get("model"))
        return {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "rate limit quota exceeded",
        }

    monkeypatch.setattr(opencode_delegate.time, "monotonic", fake_time)
    monkeypatch.setattr(opencode_delegate, "run_opencode_cli", fake_run)

    code = opencode_delegate.main(
        [
            "do task",
            "--no-guardrail",
            "--model",
            "opencode/deepseek-v4.1-flash",
            "--cascade-budget",
            "60",
            "--directory",
            str(ws / "src"),
        ]
    )
    assert code != 0
    assert len(run_called) == 1
    err = capsys.readouterr().err
    assert "[cascade] budget exhausted before the next attempt" in err


# ── circuit breaker wiring ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error",
    [
        "Timeout after 30s",
        "429 Too Many Requests",
        "503 Service Unavailable",
        "Unknown error",
        "authentication failed",
        "could not start",
    ],
)
def test_is_task_failure_ignores_infra_errors(error):
    """The breaker counts the brief's failures, never the transport's."""
    result = {**_ok_result(), "events": [{}], "error": error}

    assert opencode_delegate._is_task_failure(result) is False


def test_is_task_failure_ignores_a_timed_out_result():
    result = {
        **_ok_result(),
        "events": [{}],
        "error": "ruff check failed",
        "timed_out": True,
    }

    assert opencode_delegate._is_task_failure(result) is False


def test_is_task_failure_ignores_a_failure_without_events():
    """No event at all means the launch path failed, not the task."""
    result = {
        "text": "",
        "session_id": None,
        "tokens": None,
        "cost": None,
        "error": "ruff check failed",
    }

    assert opencode_delegate._is_task_failure(result) is False


def test_is_task_failure_sees_a_failure_after_the_arm_ran():
    result = {**_ok_result(), "events": [{}], "error": "ruff check failed"}

    assert opencode_delegate._is_task_failure(result) is True


def test_clean_pass_resets_the_circuit_counter(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    successes: list[str] = []
    monkeypatch.setattr(opencode_delegate, "_record_circuit_success", successes.append)

    assert opencode_delegate.main(_scope_argv(ws)) == 0
    assert len(successes) == 1


def test_scope_violation_does_not_reset_the_circuit_counter(monkeypatch, tmp_path):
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

    successes: list[str] = []
    monkeypatch.setattr(opencode_delegate, "_record_circuit_success", successes.append)

    argv = [*_scope_argv(ws), "--enforce-scope"]
    assert opencode_delegate.main(argv) == opencode_delegate.SCOPE_ERROR_EXIT_CODE
    assert successes == []


def test_a_task_failure_counts_once_and_never_resets(monkeypatch, tmp_path):
    """The Kilo arm reports no structured failure, so one run counts at most once."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [{}],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "ruff check failed",
        },
    )
    monkeypatch.setattr(opencode_delegate, "_run_kilo_fallback", lambda *_a, **_k: None)

    failures: list[str] = []
    successes: list[str] = []

    def fake_failure(task_key, error_text):
        failures.append(error_text)
        return False, 1

    monkeypatch.setattr(opencode_delegate, "_record_circuit_failure", fake_failure)
    monkeypatch.setattr(opencode_delegate, "_record_circuit_success", successes.append)

    code = opencode_delegate.main(
        ["do it", "--no-guardrail", "--directory", str(ws / "src")]
    )

    assert code == 2
    assert len(failures) == 1
    assert successes == []


def test_a_kilo_success_after_an_infra_failure_resets_without_counting(
    monkeypatch, tmp_path
):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "Timeout after 30s",
        },
    )
    monkeypatch.setattr(
        opencode_delegate,
        "_run_kilo_fallback",
        lambda *_a, **_k: {
            "text": "ok",
            "events": [],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": None,
            "arm": "kilo",
        },
    )

    failures: list[str] = []
    successes: list[str] = []

    def fake_failure(task_key, error_text):
        failures.append(error_text)
        return False, 1

    monkeypatch.setattr(opencode_delegate, "_record_circuit_failure", fake_failure)
    monkeypatch.setattr(opencode_delegate, "_record_circuit_success", successes.append)

    code = opencode_delegate.main(
        ["do it", "--no-guardrail", "--directory", str(ws / "src")]
    )

    assert code == 0
    assert failures == []
    assert len(successes) == 1


def test_record_circuit_failure_delegates_to_the_breaker(monkeypatch, tmp_path):
    expected_state_file = tmp_path / "cb-state.json"
    calls: list[tuple[str, str, Path]] = []

    def check_and_record_failure(task_key, error_text, state_file=None):
        calls.append((task_key, error_text, state_file))
        return False, 3, "CIRCUIT BREAKER TRIPPED"

    breaker = SimpleNamespace(
        DEFAULT_STATE_FILE=expected_state_file,
        check_and_record_failure=check_and_record_failure,
    )
    monkeypatch.setattr(opencode_delegate, "_load_sibling", lambda _name: breaker)

    assert opencode_delegate._record_circuit_failure("key-1", "ruff check failed") == (
        True,
        3,
    )
    assert calls == [("key-1", "ruff check failed", expected_state_file)]


def test_record_circuit_failure_swallows_a_broken_breaker(monkeypatch, tmp_path):
    def check_and_record_failure(*_args, **_kwargs):
        raise RuntimeError("boom")

    breaker = SimpleNamespace(
        DEFAULT_STATE_FILE=tmp_path / "cb-state.json",
        check_and_record_failure=check_and_record_failure,
    )
    monkeypatch.setattr(opencode_delegate, "_load_sibling", lambda _name: breaker)

    assert opencode_delegate._record_circuit_failure("key-1", "ruff check failed") == (
        False,
        0,
    )


def test_record_circuit_success_delegates_and_swallows_errors(monkeypatch, tmp_path):
    expected_state_file = tmp_path / "cb-state.json"
    recorded: list[tuple[str, Path]] = []

    def record_success(task_key, state_file=None):
        recorded.append((task_key, state_file))

    breaker = SimpleNamespace(
        DEFAULT_STATE_FILE=expected_state_file, record_success=record_success
    )
    monkeypatch.setattr(opencode_delegate, "_load_sibling", lambda _name: breaker)

    opencode_delegate._record_circuit_success("key-1")
    assert recorded == [("key-1", expected_state_file)]

    def broken_record_success(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        opencode_delegate,
        "_load_sibling",
        lambda _name: SimpleNamespace(
            DEFAULT_STATE_FILE=expected_state_file,
            record_success=broken_record_success,
        ),
    )

    opencode_delegate._record_circuit_success("key-1")


def test_a_trip_stops_the_loop_and_skips_the_cascade(monkeypatch, tmp_path, capsys):
    """A trip ends the run: no second model, no Kilo arm, no counter reset."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate,
        "run_opencode_cli",
        lambda **_kw: {
            "text": "",
            "events": [{}],
            "session_id": None,
            "tokens": None,
            "cost": None,
            "error": "ruff check failed",
        },
    )
    kilo_calls: list[str] = []

    def spy_kilo(prompt, *_args, **_kwargs):
        kilo_calls.append(prompt)
        return None

    monkeypatch.setattr(opencode_delegate, "_run_kilo_fallback", spy_kilo)
    monkeypatch.setattr(
        opencode_delegate, "_record_circuit_failure", lambda *_a, **_k: (True, 3)
    )
    successes: list[str] = []
    monkeypatch.setattr(opencode_delegate, "_record_circuit_success", successes.append)

    code = opencode_delegate.main(
        ["do it", "--no-guardrail", "--directory", str(ws / "src")]
    )

    assert code == 2
    assert kilo_calls == []
    assert successes == []
    assert "[circuit] tripped" in capsys.readouterr().err


def test_task_key_override_is_used_for_the_reset(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "keep.py").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(opencode_delegate, "ROOT", ws)
    _reach_the_wrapper(monkeypatch, tmp_path)
    monkeypatch.setattr(
        opencode_delegate, "run_opencode_cli", lambda **_kw: _ok_result()
    )

    successes: list[str] = []
    monkeypatch.setattr(opencode_delegate, "_record_circuit_success", successes.append)

    argv = [*_scope_argv(ws), "--task-key", "my-fixed-key"]
    assert opencode_delegate.main(argv) == 0
    assert successes == ["my-fixed-key"]
