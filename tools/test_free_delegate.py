#!/usr/bin/env python3
"""
FreeModel arm wrapper - unit tests
==================================
Network-free coverage for the parts of tools/free_delegate.py that decide what
runs and whether a run is trustworthy: binary resolution past a Windows .cmd
shim, argv construction for both CLIs, output parsing (zero-width watermark,
Codex log noise), failure classification, the model chain, the scope fence, the
fail-closed refusal of a fence the snapshot cannot see, and the tier gate that
keeps a client-tier brief off FreeModel.

Usage:
    python -m pytest tools/test_free_delegate.py -v
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import free_delegate as fd  # noqa: E402


def test_strip_zw_removes_watermark():
    assert fd.strip_zw("a\u200bb\u200cc\u200d\u2060d\ufeff") == "abcd"


def test_parse_claude_output_reads_result_key():
    raw = '{"type":"result","result":"HELLO\\u200b"}'
    assert fd.parse_claude_output(raw) == "HELLO"


def test_parse_claude_output_falls_back_to_last_json_line():
    raw = 'warning: chatter\n{"result":"FINAL"}\n'
    assert fd.parse_claude_output(raw) == "FINAL"


def test_parse_claude_output_returns_raw_when_not_json():
    assert fd.parse_claude_output("plain text") == "plain text"


def test_parse_codex_output_drops_cli_noise():
    raw = "OpenAI Codex v0.1\ntokens used\n11,652\nANSWER\nReconnecting... 1/5"
    assert "11,652" not in fd.parse_codex_output(raw)
    assert "ANSWER" in fd.parse_codex_output(raw)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("rate limit exceeded", "overloaded"),
        ("HTTP 503", "overloaded"),
        ("Reconnecting... 1/5", "overloaded"),
        ("User not found", "denied"),
        ("invalid api key", "denied"),
        ("something odd", "error"),
    ],
)
def test_classify_failure(text, expected):
    assert fd.classify_failure(text) == expected


def test_model_chain_dedupes_and_keeps_order():
    assert fd.model_chain("a", "b,a,c") == ["a", "b", "c"]


def test_model_chain_without_fallback():
    assert fd.model_chain("a", None) == ["a"]


def test_build_claude_argv_has_no_bare_and_uses_print():
    argv = fd.build_claude_argv(["claude"], "brief", "m", "high", write=False)
    assert "--bare" not in argv
    assert "-p" in argv
    assert argv[argv.index("--effort") + 1] == "high"
    assert "--permission-mode" not in argv


def test_build_claude_argv_write_grants_edits():
    argv = fd.build_claude_argv(["claude"], "brief", "m", None, write=True)
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"


def test_build_codex_argv_uses_config_approval_not_a_flag():
    argv = fd.build_codex_argv(
        ["codex"], "brief", "m", "medium", Path("."), write=False, last_message=None
    )
    assert "-a" not in argv
    assert 'approval_policy="never"' in argv
    assert argv[argv.index("-s") + 1] == "read-only"
    assert 'model_reasoning_effort="medium"' in argv


def test_build_codex_argv_write_is_workspace_write_and_takes_output_file():
    out = Path("last.txt")
    argv = fd.build_codex_argv(
        ["codex"], "brief", "m", None, Path("."), write=True, last_message=out
    )
    assert argv[argv.index("-s") + 1] == "workspace-write"
    assert argv[argv.index("-o") + 1] == str(out)


def test_resolve_binary_prefers_real_entry_over_cmd_shim(tmp_path, monkeypatch):
    package = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin"
    package.mkdir(parents=True)
    real = package / "claude.exe"
    real.write_text("", encoding="utf-8")
    shim = tmp_path / "claude.cmd"
    shim.write_text("", encoding="utf-8")
    monkeypatch.setattr(fd.shutil, "which", lambda name: str(shim))
    assert fd.resolve_binary("claude") == [str(real)]


def test_resolve_binary_runs_js_entry_through_node(tmp_path, monkeypatch):
    package = tmp_path / "node_modules" / "@openai" / "codex" / "bin"
    package.mkdir(parents=True)
    entry = package / "codex.js"
    entry.write_text("", encoding="utf-8")
    shim = tmp_path / "codex.cmd"
    shim.write_text("", encoding="utf-8")

    def fake_which(name):
        return str(shim) if name == "codex" else "C:/node/node.exe"

    monkeypatch.setattr(fd.shutil, "which", fake_which)
    assert fd.resolve_binary("chatgpt") == ["C:/node/node.exe", str(entry)]


def test_resolve_binary_returns_none_when_absent(monkeypatch):
    monkeypatch.setattr(fd.shutil, "which", lambda name: None)
    assert fd.resolve_binary("claude") is None


def test_scope_violations_flags_path_outside_fence(monkeypatch, tmp_path):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    (tmp_path / "fence").mkdir()
    before = {"fence/a.txt": "1"}
    after = {"fence/a.txt": "1", "escaped.txt": "2"}
    assert fd.scope_violations(before, after, tmp_path / "fence") == ["escaped.txt"]


def test_scope_violations_clean_when_only_inside_changed(monkeypatch, tmp_path):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    (tmp_path / "fence").mkdir()
    before = {"fence/a.txt": "1"}
    after = {"fence/a.txt": "2", "fence/new.txt": "3"}
    assert fd.scope_violations(before, after, tmp_path / "fence") == []


def test_scope_violations_none_when_snapshot_missing():
    assert fd.scope_violations(None, {}, Path(".")) is None


def test_enforce_scope_fails_closed_without_snapshot(monkeypatch, tmp_path, capsys):
    """An unavailable snapshot must stop the run, not approve it.

    A review found this: the code logged "fails closed" and then returned 0, so
    --enforce-scope reported success while verifying nothing.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    monkeypatch.setattr(fd, "snapshot_root", lambda: None)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(
        fd,
        "run_argv",
        lambda *_a, **_k: pytest.fail("the gate must refuse before spawning"),
    )
    rc = fd.main(
        [
            "brief",
            "--platform",
            "claude",
            "--model",
            "m",
            "--directory",
            ".",
            "--enforce-scope",
            "--allow-client-data",
        ]
    )
    assert rc == 4
    assert "refusing to start" in capsys.readouterr().err


def test_lock_key_is_repo_relative(monkeypatch, tmp_path):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    monkeypatch.setattr(fd, "_lock_key", fd._lock_key)
    sub = tmp_path / "src"
    sub.mkdir()
    assert fd._lock_key(sub) == "src"
    assert fd._lock_key(tmp_path) == "."


def _isolated_state(monkeypatch, tmp_path):
    db = tmp_path / "state.db"
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    import shared_state

    monkeypatch.setattr(shared_state, "DB_PATH", db, raising=False)
    return db


def test_acquire_lock_refuses_a_second_writer(tmp_path, monkeypatch):
    """Two write arms must not hold the same directory."""
    _isolated_state(monkeypatch, tmp_path)
    (tmp_path / "work").mkdir()

    assert fd.acquire_lock(tmp_path / "work", "claude", "m", "s1") is True
    assert fd.acquire_lock(tmp_path / "work", "chatgpt", "m", "s2") is False
    fd.release_lock(tmp_path / "work", "claude", "s1")
    assert fd.acquire_lock(tmp_path / "work", "chatgpt", "m", "s2") is True


def test_admission_refusal_stops_write_before_spawn(tmp_path, monkeypatch, capsys):
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    monkeypatch.setattr(fd, "find_env_file", lambda _start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "acquire_admission", lambda: None)
    monkeypatch.setattr(
        fd,
        "run_argv",
        lambda *_a, **_k: pytest.fail("admission refusal must not spawn"),
    )

    args = _delegate_args(write=True, directory=str(tmp_path / "work"))
    assert fd.delegate(args) == fd.ADMISSION_EXIT_CODE
    assert (
        "free-claude: admission limit reached (2 concurrent freemodel runs); retry when one finishes"
        in capsys.readouterr().err
    )


def test_a_lock_refusal_returns_the_admission_slot(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    (tmp_path / "work").mkdir()
    released = []
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    monkeypatch.setattr(fd, "find_env_file", lambda _start: env_file)
    # resolve_binary runs before the lock is tried, so a machine without the
    # `claude` CLI would exit 2 here and never reach the path under test.
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "acquire_admission", lambda: 41)
    monkeypatch.setattr(fd, "acquire_lock", lambda *_a, **_k: False)
    monkeypatch.setattr(fd, "release_admission", released.append)

    args = _delegate_args(write=True, directory=str(tmp_path / "work"))
    assert fd.delegate(args) == fd.LOCK_EXIT_CODE
    assert released == [41]


def test_write_refusals_happen_before_snapshot_and_capture(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    (tmp_path / "work").mkdir()
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    monkeypatch.setattr(fd, "find_env_file", lambda _start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(
        fd,
        "snapshot_root",
        lambda: pytest.fail("a refusal must not pay for a snapshot"),
    )
    monkeypatch.setattr(
        fd,
        "capture",
        lambda *_a, **_k: pytest.fail("a refusal must not pay for a capture"),
    )

    monkeypatch.setattr(fd, "acquire_admission", lambda: None)
    args = _delegate_args(
        write=True, restore_on_failure=True, directory=str(tmp_path / "work")
    )
    assert fd.delegate(args) == fd.ADMISSION_EXIT_CODE

    released = []
    monkeypatch.setattr(fd, "acquire_admission", lambda: 41)
    monkeypatch.setattr(fd, "acquire_lock", lambda *_a, **_k: False)
    monkeypatch.setattr(fd, "release_admission", released.append)
    args = _delegate_args(
        write=True, restore_on_failure=True, directory=str(tmp_path / "work")
    )
    assert fd.delegate(args) == fd.LOCK_EXIT_CODE
    assert released == [41]


def test_same_arm_second_session_is_refused(tmp_path, monkeypatch):
    """Without a distinct session_id, one Claude run overwrote another's lock.

    The conflict test is (owner != engine or owner_session != session_id), so two
    runs of the same arm with the empty default matched each other as the holder.
    """
    _isolated_state(monkeypatch, tmp_path)
    (tmp_path / "work").mkdir()

    assert fd.acquire_lock(tmp_path / "work", "claude", "m", "run-a") is True
    assert fd.acquire_lock(tmp_path / "work", "claude", "m", "run-b") is False


def test_lock_service_failure_denies_the_write(tmp_path, monkeypatch):
    """A broken lock service must refuse, not approve, a writing run.

    Reverting this to fail-open let a run write unserialised whenever SQLite was
    locked or the database was corrupt.
    """
    import sqlite3

    class Boom:
        def __init__(self, *_a, **_k):
            raise sqlite3.OperationalError("database is locked")

    fake = type("M", (), {"SharedState": Boom})
    monkeypatch.setattr(fd, "_load_sibling", lambda name: fake)
    assert fd.acquire_lock(tmp_path, "claude", "m", "s1") is False


def test_missing_lock_module_allows_the_run(tmp_path, monkeypatch):
    """No shared-state module means no lock service, which is not a denial."""

    def missing(_name):
        raise ImportError("no shared_state")

    monkeypatch.setattr(fd, "_load_sibling", missing)
    assert fd.acquire_lock(tmp_path, "claude", "m", "s1") is True


def test_release_uses_the_same_session(tmp_path, monkeypatch):
    """A release that forgets the session_id leaves the row until it expires."""
    _isolated_state(monkeypatch, tmp_path)
    (tmp_path / "work").mkdir()
    fd.acquire_lock(tmp_path / "work", "claude", "m", "run-a")
    fd.release_lock(tmp_path / "work", "claude", "wrong-session")
    assert fd.acquire_lock(tmp_path / "work", "chatgpt", "m", "b") is False
    fd.release_lock(tmp_path / "work", "claude", "run-a")
    assert fd.acquire_lock(tmp_path / "work", "chatgpt", "m", "b") is True


def test_session_log_skips_a_clean_read(monkeypatch):
    """Logging every read would bury the writes a later session needs."""
    calls = []

    class State:
        def add_session_entry(self, **kwargs):
            calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    fake = type("M", (), {"SharedState": lambda: State()})
    monkeypatch.setattr(fd, "_load_sibling", lambda name: fake)
    fd.log_session("claude", "m", "s", 0, [], 1.0, "")
    assert calls == []


def test_session_log_records_a_write(monkeypatch):
    calls = []

    class State:
        def add_session_entry(self, **kwargs):
            calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    fake = type("M", (), {"SharedState": lambda: State()})
    monkeypatch.setattr(fd, "_load_sibling", lambda name: fake)
    fd.log_session("claude", "m", "s", 0, ["src/a.py"], 2.5, "")
    assert len(calls) == 1
    assert calls[0]["files_changed"] == ["src/a.py"]
    assert calls[0]["verification"] == {"scope_clean": True}


def test_session_log_records_a_failure(monkeypatch):
    calls = []

    class State:
        def add_session_entry(self, **kwargs):
            calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    fake = type("M", (), {"SharedState": lambda: State()})
    monkeypatch.setattr(fd, "_load_sibling", lambda name: fake)
    fd.log_session("chatgpt", "m", "s", 4, [], 2.0, "1 path changed outside")
    assert len(calls) == 1
    assert calls[0]["verification"] == {"scope_clean": False}


def test_session_log_failure_never_raises(monkeypatch):
    def boom(_name):
        raise RuntimeError("db on fire")

    monkeypatch.setattr(fd, "_load_sibling", boom)
    fd.log_session("claude", "m", "s", 3, ["a"], 1.0, "")


def test_ignored_fence_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    ignored = tmp_path / ".solocode" / "fence"
    ignored.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(
        fd,
        "run_argv",
        lambda *_a, **_k: pytest.fail("the gate must refuse before spawning"),
    )
    rc = fd.main(
        [
            "brief",
            "--platform",
            "claude",
            "--model",
            "m",
            "--directory",
            ".solocode/fence",
            "--write",
            "--enforce-scope",
            "--allow-client-data",
        ]
    )
    assert rc == 2
    assert "snapshot-ignored" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("timed out", "timeout"),
        ("deadline exceeded", "timeout"),
        ("timeout", "timeout"),
        ("HTTP 503", "overloaded"),
        ("Reconnecting... 1/5", "overloaded"),
    ],
)
def test_classify_failure_timeout_is_its_own_kind(text, expected):
    """A timeout must not be reported as an overload.

    Measured incident: a wrapper printed "overloaded, exit 124" for a run that
    had only exhausted its own timeout, so the retry policy went straight back to
    the same dead model. The timeout hints are checked before OVERLOAD_HINTS for
    that reason, which is why "HTTP 503" and "Reconnecting..." must still read as
    overloaded.
    """
    assert fd.classify_failure(text) == expected


def test_run_argv_keeps_partial_streams_on_timeout(monkeypatch):
    """A timed-out run keeps what the child printed, with the reason appended.

    TimeoutExpired exposes `.stdout`/`.stderr` and takes them as `output=`/
    `stderr=`; both halves of a timed-out attempt used to be discarded.
    """

    def timeout_run(*_args, **_kwargs):
        raise fd.subprocess.TimeoutExpired(
            cmd=["cli"], timeout=2, output="PART", stderr="ERRPART"
        )

    monkeypatch.setattr(fd.subprocess, "run", timeout_run)
    code, out, err = fd.run_argv(["cli"], Path("."), 2)
    assert (code, out, err) == (124, "PART", "ERRPART\ntimed out after 2s")
    assert fd.classify_failure(err) == "timeout"

    def timeout_run_no_stderr(*_args, **_kwargs):
        raise fd.subprocess.TimeoutExpired(cmd=["cli"], timeout=2, output="PART")

    # With no stderr, the note stands alone rather than after a blank line.
    monkeypatch.setattr(fd.subprocess, "run", timeout_run_no_stderr)
    code, out, err = fd.run_argv(["cli"], Path("."), 2)
    assert (code, out) == (124, "PART")
    assert err == "timed out after 2s"


def test_bounded_evidence_keeps_the_tail():
    """Evidence is a bounded tail: the verdict line is the last thing printed."""
    many = "\n".join(f"line-{index}" for index in range(200))
    block = fd._bounded_evidence(many)
    lines = block.splitlines()
    assert len(lines) <= fd.EVIDENCE_MAX_LINES
    assert lines[-1].endswith("line-199")
    assert all(line.startswith(fd.EVIDENCE_PREFIX) for line in lines)

    long_line = fd._bounded_evidence("A" * 5000)
    assert len(long_line) <= fd.EVIDENCE_MAX_CHARS
    assert long_line.endswith("A")

    assert fd._bounded_evidence("   \n\n ") == ""
    assert fd._bounded_evidence("") == ""


def _delegate_args(**overrides):
    argv = [
        "brief",
        "--platform",
        "claude",
        "--model",
        "m",
        "--directory",
        ".",
        "--allow-client-data",
    ]
    args = fd.build_parser().parse_args(argv)
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_failed_attempt_prints_bounded_evidence(tmp_path, monkeypatch, capsys):
    """A failed attempt dumps both streams; a passing one prints nothing extra."""
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "snapshot_root", lambda: {})
    monkeypatch.setattr(fd, "log_session", lambda *a, **k: None)
    monkeypatch.setattr(fd, "log_run", lambda *a, **k: None)
    monkeypatch.setattr(fd.time, "sleep", lambda *_a: None)

    def failing_run(*_args, **_kwargs):
        return 1, "OUT_MARK", "ERR_MARK"

    monkeypatch.setattr(fd, "run_argv", failing_run)
    assert fd.delegate(_delegate_args()) == fd.PROVIDER_EXIT_CODE
    err = capsys.readouterr().err
    assert "OUT_MARK" in err
    assert "ERR_MARK" in err
    assert "--- stdout (tail) ---" in err
    assert "--- stderr (tail) ---" in err

    def passing_run(*_args, **_kwargs):
        return 0, "fine", ""

    monkeypatch.setattr(fd, "run_argv", passing_run)
    assert fd.delegate(_delegate_args()) == 0
    err = capsys.readouterr().err
    assert "--- stdout (tail) ---" not in err
    assert "--- stderr (tail) ---" not in err


def test_timeout_is_not_retried_on_the_same_model(tmp_path, monkeypatch):
    """A timeout stops the per-model loop; an overload keeps spending attempts."""
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "snapshot_root", lambda: {})
    monkeypatch.setattr(fd, "log_session", lambda *a, **k: None)
    monkeypatch.setattr(fd, "log_run", lambda *a, **k: None)
    monkeypatch.setattr(fd.time, "sleep", lambda *_a: None)

    timeout_calls = []

    def timeout_run(*_args, **_kwargs):
        timeout_calls.append(1)
        return 124, "OUT_MARK", "timed out after 5s"

    monkeypatch.setattr(fd, "run_argv", timeout_run)
    fd.delegate(_delegate_args(retries=2))
    assert len(timeout_calls) == 1

    overload_calls = []

    def overloaded_run(*_args, **_kwargs):
        overload_calls.append(1)
        return 1, "HTTP 503", "rate limit"

    monkeypatch.setattr(fd, "run_argv", overloaded_run)
    fd.delegate(_delegate_args(retries=2))
    # retries=2 allows 3 attempts; "overloaded" is not in the break tuple, so it
    # spends all of them, unlike the timeout above which stops at the first.
    assert len(overload_calls) == 3


def test_exit_124_is_a_timeout_even_if_stdout_says_overloaded(tmp_path, monkeypatch):
    """Text alone mislabels the clock: a 503 that prints "timeout" on stdout.

    The runner's own timeout is exit 124, so the exit code decides before any
    hint scan, and the attempt is not retried on the same model.
    """
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "snapshot_root", lambda: {})
    monkeypatch.setattr(fd, "log_session", lambda *a, **k: None)
    monkeypatch.setattr(fd, "log_run", lambda *a, **k: None)
    monkeypatch.setattr(fd.time, "sleep", lambda *_a: None)

    calls = []

    def overloaded_text_run(*_args, **_kwargs):
        calls.append(1)
        return 124, "503 Service Unavailable", "overloaded"

    monkeypatch.setattr(fd, "run_argv", overloaded_text_run)
    fd.delegate(_delegate_args(retries=2))

    # Only one attempt: the exit code, not the "overloaded" text, chose the kind.
    assert len(calls) == 1


def test_scratch_file_is_written_under_dot_solocode(tmp_path, monkeypatch):
    """Codex -o lands in .solocode/, and the file is gone once the run returns."""
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "log_session", lambda *a, **k: None)
    monkeypatch.setattr(fd, "log_run", lambda *a, **k: None)

    captured = []
    parent_existed_before_write = []

    def recording_run(argv, *_args, **_kwargs):
        captured.append(argv)
        scratch = Path(argv[argv.index("-o") + 1])
        # Recorded before the fake touches anything: creating this parent is the
        # code under test's job, so a fake that makes it first proves nothing.
        parent_existed_before_write.append(scratch.parent.exists())
        # `codex exec -o <path>` writes the final answer there; mimic it so the
        # file really exists for the cleanup assertion below.
        scratch.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_text("answer", encoding="utf-8")
        return 0, "answer", ""

    monkeypatch.setattr(fd, "run_argv", recording_run)
    args = _delegate_args(
        platform="chatgpt", directory=str(tmp_path), timeout=1, retries=0
    )
    assert fd.delegate(args) == 0

    argv = captured[0]
    scratch = Path(argv[argv.index("-o") + 1])
    assert parent_existed_before_write == [True]
    assert scratch.parent.resolve() == (tmp_path / ".solocode").resolve()
    assert scratch.name.startswith("free-last-message-")
    assert scratch.name.endswith(".txt")
    assert not scratch.exists()
    assert not (tmp_path / ".solocode-free-last-message.txt").exists()


def test_two_runs_do_not_share_a_scratch_path(tmp_path, monkeypatch):
    """A read-only run takes no directory lock, so two concurrent runs would
    unlink each other's scratch file. The name carries the process id."""
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "log_session", lambda *a, **k: None)
    monkeypatch.setattr(fd, "log_run", lambda *a, **k: None)

    captured = []

    def recording_run(argv, *_args, **_kwargs):
        captured.append(argv[argv.index("-o") + 1])
        return 0, "answer", ""

    monkeypatch.setattr(fd, "run_argv", recording_run)
    args = _delegate_args(
        platform="chatgpt", directory=str(tmp_path), timeout=1, retries=0
    )

    # The pid is the only thing that can distinguish the two names in one
    # process, so it is the only thing patched.
    monkeypatch.setattr(fd.os, "getpid", lambda: 1111)
    assert fd.delegate(args) == 0
    monkeypatch.setattr(fd.os, "getpid", lambda: 2222)
    assert fd.delegate(args) == 0

    assert len(captured) == 2
    assert captured[0] != captured[1]


def _handoff_workspace(tmp_path, monkeypatch, sha):
    """A tmp workspace whose checkpoint names `sha`, wired into fd.delegate."""
    import context_pack

    workspace = tmp_path / "ws"
    refs = workspace / ".git" / "refs" / "heads"
    refs.mkdir(parents=True)
    (workspace / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (refs / "main").write_text("abc1234" + "0" * 33, encoding="utf-8")
    context_pack.write(
        context_pack.pack(
            branch="main",
            sha=sha,
            targets=[{"path": "tools/a.py", "lines": [1, 2], "intent": "do a"}],
            decisions=[],
            verify=["cmd"],
            tier="client",
            executor_mode="on",
            locked_paths=[],
        ),
        root=workspace,
    )
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(fd, "ROOT", workspace)
    monkeypatch.setattr(fd, "find_env_file", lambda start: env_file)
    monkeypatch.setattr(fd, "read_env", lambda path: {"FREEMODEL_API": "fe_test"})
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "snapshot_root", lambda: None)
    monkeypatch.setattr(fd, "log_session", lambda *a, **k: None)
    monkeypatch.setattr(fd, "log_run", lambda *a, **k: None)


def _captured_argv(monkeypatch):
    captured = []

    def recording_run(argv, _cwd, _timeout, _env):
        captured.append(argv)
        return 0, "ok", ""

    monkeypatch.setattr(fd, "run_argv", recording_run)
    return captured


def _handoff_args():
    return fd.build_parser().parse_args(
        [
            "brief",
            "--platform",
            "chatgpt",
            "--model",
            "m",
            "--allow-client-data",
            "--handoff",
        ]
    )


def test_handoff_fresh_pack_is_prepended(tmp_path, monkeypatch):
    """--handoff puts the rendered block in front of the brief Codex receives."""
    _handoff_workspace(tmp_path, monkeypatch, sha="abc1234")
    captured = _captured_argv(monkeypatch)

    assert fd.delegate(_handoff_args()) == 0
    assert any(a.startswith("<handoff") for a in captured[0]) is True


def test_handoff_stale_pack_keeps_the_bare_brief(tmp_path, monkeypatch):
    """A pack from another commit is dropped, not injected as current tree state."""
    _handoff_workspace(tmp_path, monkeypatch, sha="deadbee")
    captured = _captured_argv(monkeypatch)

    assert fd.delegate(_handoff_args()) == 0
    assert not any(a.startswith("<handoff") for a in captured[0])
    assert "brief" in captured[0]


def _fake_gate(tier, reason=""):
    return type(
        "M",
        (),
        {
            "resolve_tier": lambda _directory: tier,
            "refusal_for_project": lambda _directory: reason,
        },
    )


def test_tier_guard_refuses_client_tier_without_override(tmp_path):
    """A missing .harness-tier resolves to client, so the brief must not go out."""
    refusal = fd.tier_guard(tmp_path)
    assert refusal is not None
    assert "tier='client'" in refusal
    assert "--allow-client-data" in refusal


def test_tier_guard_allows_the_client_tier_with_the_override(tmp_path):
    assert fd.tier_guard(tmp_path, allow_client_data=True) is None


def test_tier_guard_allows_a_public_project(tmp_path):
    (tmp_path / ".harness-tier").write_text("public\n", encoding="utf-8")
    assert fd.tier_guard(tmp_path) is None


def test_tier_guard_blocks_an_unknown_tier(tmp_path, monkeypatch):
    """A whitelist refuses a tier this code has never heard of."""
    monkeypatch.setattr(fd, "_load_sibling", lambda name: _fake_gate("private"))
    refusal = fd.tier_guard(tmp_path)
    assert isinstance(refusal, str)
    assert "'private'" in refusal


def test_tier_guard_blocks_a_none_tier(tmp_path, monkeypatch):
    """A missing resolve_tier result is not a pass either."""
    monkeypatch.setattr(fd, "_load_sibling", lambda name: _fake_gate(None))
    refusal = fd.tier_guard(tmp_path)
    assert isinstance(refusal, str)
    assert "None" in refusal


def test_tier_guard_blocks_when_the_gate_cannot_be_imported(tmp_path, monkeypatch):
    """An unreadable gate must fail closed: the tier cannot be verified."""

    def missing(_name):
        raise ImportError("no tier_gate")

    monkeypatch.setattr(fd, "_load_sibling", missing)
    refusal = fd.tier_guard(tmp_path)
    assert isinstance(refusal, str)
    assert "unavailable" in refusal


def test_tier_guard_allows_when_the_gate_cannot_be_imported_and_the_flag_is_set(
    tmp_path, monkeypatch
):
    def missing(_name):
        raise ImportError("no tier_gate")

    monkeypatch.setattr(fd, "_load_sibling", missing)
    assert fd.tier_guard(tmp_path, allow_client_data=True) is None


def test_delegate_refuses_client_tier_before_reading_the_env(
    tmp_path, monkeypatch, capsys
):
    """The refusal costs nothing: no .env is read and nothing reaches stdout."""
    monkeypatch.setattr(fd, "find_env_file", lambda start: None)
    args = fd.build_parser().parse_args(
        ["brief", "--platform", "claude", "--model", "m", "--directory", str(tmp_path)]
    )
    # exit 6, not exit 2: the tier gate ran before the missing .env mattered.
    assert fd.delegate(args) == fd.TIER_EXIT_CODE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "tier='client'" in captured.err


def test_control_violations_defaults_porcelain(monkeypatch, tmp_path):
    monkeypatch.setattr(fd, "_git_porcelain", lambda directory: "")
    assert fd._control_violations(tmp_path) == []


def test_resolve_binary_explicit_and_unshimmed(tmp_path, monkeypatch):
    explicit = tmp_path / "custom-claude.exe"
    assert fd.resolve_binary("claude", str(explicit)) == [str(explicit)]

    plain = tmp_path / "claude"
    plain.write_text("", encoding="utf-8")
    monkeypatch.setattr(fd.shutil, "which", lambda name: str(plain))
    assert fd.resolve_binary("claude") == [str(plain)]


def test_resolve_binary_falls_back_to_shim_when_entries_missing(tmp_path, monkeypatch):
    shim = tmp_path / "claude.cmd"
    shim.write_text("", encoding="utf-8")
    monkeypatch.setattr(fd.shutil, "which", lambda name: str(shim))
    assert fd.resolve_binary("claude") == [str(shim)]


def test_find_env_file_returns_none_when_no_env_anywhere(monkeypatch, tmp_path):
    monkeypatch.setattr(fd.Path, "is_file", lambda self: False)
    assert fd.find_env_file(tmp_path) is None


def test_read_env_handles_errors_and_ignores_non_entries(tmp_path):
    assert fd.read_env(tmp_path) == {}

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n\nnot a pair\nKEY=\"value\"\nOTHER='two'\n",
        encoding="utf-8",
    )
    assert fd.read_env(env_file) == {"KEY": "value", "OTHER": "two"}


def test_run_argv_timeout_bytes_and_oserror_and_success(monkeypatch):
    def timeout_run(*_a, **_k):
        raise fd.subprocess.TimeoutExpired(
            cmd=["cli"], timeout=2, output=b"OUT", stderr=b"ERR"
        )

    monkeypatch.setattr(fd.subprocess, "run", timeout_run)
    assert fd.run_argv(["cli"], Path("."), 2) == (124, "OUT", "ERR\ntimed out after 2s")

    def oserror_run(*_a, **_k):
        raise OSError("cannot start")

    monkeypatch.setattr(fd.subprocess, "run", oserror_run)
    assert fd.run_argv(["cli"], Path("."), 2) == (127, "", "cannot start")

    monkeypatch.setattr(
        fd.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="OUT", stderr="ERR"),
    )
    assert fd.run_argv(["cli"], Path("."), 2) == (0, "OUT", "ERR")


def test_core_wrappers_delegate(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(
        fd._core,
        "snapshot_tree",
        lambda root, load_sibling=None: seen.append(("snapshot", root)) or {"ok": 1},
    )
    assert fd.snapshot_root() == {"ok": 1}

    monkeypatch.setattr(
        fd._core,
        "capture_run_id",
        lambda load_sibling, root, directory: seen.append(("capture", directory))
        or "run-1",
    )
    assert fd.capture(tmp_path) == "run-1"

    monkeypatch.setattr(
        fd._core,
        "restore_run_id",
        lambda load_sibling, root, run_id: seen.append(("restore", run_id)) or True,
    )
    assert fd.restore(tmp_path, "run-1") is True

    monkeypatch.setattr(
        fd._core,
        "acquire_admission_lease",
        lambda loader, lane, emit, label: seen.append(("admit", lane)) or 7,
    )
    assert fd.acquire_admission() == 7

    monkeypatch.setattr(
        fd._core,
        "release_admission_lease",
        lambda loader, lease_id, lane, emit, label: seen.append(("release", lease_id)),
    )
    fd.release_admission(7)

    monkeypatch.setattr(
        fd._core,
        "append_jsonl_row",
        lambda path, entry: seen.append(("log", entry)),
    )
    fd.log_run({"a": 1})

    assert ("snapshot", fd.ROOT) in seen
    assert ("capture", tmp_path) in seen
    assert ("restore", "run-1") in seen
    assert ("admit", "freemodel") in seen
    assert ("release", 7) in seen
    assert ("log", {"a": 1}) in seen


def test_delegate_fails_before_spawn_on_env_and_args(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fd, "ROOT", tmp_path)

    monkeypatch.setattr(fd, "find_env_file", lambda _start: None)
    assert fd.delegate(_delegate_args(directory=str(tmp_path))) == 2
    assert "no .env" in capsys.readouterr().err

    empty_env = tmp_path / "empty.env"
    empty_env.write_text("OTHER=1\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda _start: empty_env)
    assert fd.delegate(_delegate_args(directory=str(tmp_path))) == 2
    assert "FREEMODEL_API missing" in capsys.readouterr().err

    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda _start: env_file)
    assert fd.delegate(_delegate_args(directory=str(tmp_path / "missing"))) == 2
    assert "is not a directory" in capsys.readouterr().err

    args = _delegate_args(
        directory=str(tmp_path),
        prompt_file=str(tmp_path / "missing-prompt.txt"),
    )
    assert fd.delegate(args) == 2
    assert "cannot read --prompt-file" in capsys.readouterr().err

    args = _delegate_args(directory=str(tmp_path), prompt="   ")
    assert fd.delegate(args) == 2
    assert "empty prompt" in capsys.readouterr().err


def test_delegate_fails_when_binary_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda _start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: None)

    assert fd.delegate(_delegate_args(directory=str(tmp_path))) == 2
    assert "CLI not found on PATH" in capsys.readouterr().err


def _fast_delegate_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("FREEMODEL_API=fe_test\n", encoding="utf-8")
    monkeypatch.setattr(fd, "find_env_file", lambda _start: env_file)
    monkeypatch.setattr(fd, "resolve_binary", lambda *a, **k: [sys.executable])
    monkeypatch.setattr(fd, "log_session", lambda *a, **k: None)
    monkeypatch.setattr(fd, "log_run", lambda *a, **k: None)


def test_scope_failed_closes_after_run(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(fd, "ROOT", repo)
    _fast_delegate_env(tmp_path, monkeypatch)
    snaps = iter([{}, None])
    monkeypatch.setattr(fd, "snapshot_root", lambda: next(snaps))
    monkeypatch.setattr(fd, "scope_violations", lambda *a: None)
    monkeypatch.setattr(fd, "run_argv", lambda *a, **k: (0, "ok", ""))

    args = _delegate_args(directory=str(work), enforce_scope=True)
    assert fd.delegate(args) == fd.SCOPE_EXIT_CODE
    assert "snapshot unavailable" in capsys.readouterr().err


def test_outside_violation_without_enforce_scope_only_warns(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    _fast_delegate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(fd, "snapshot_root", lambda: {})
    monkeypatch.setattr(fd, "scope_violations", lambda *a: ["escaped.py"])
    monkeypatch.setattr(fd, "run_argv", lambda *a, **k: (0, "ok", ""))

    assert fd.delegate(_delegate_args(directory=str(tmp_path))) == 0
    assert "1 path(s) changed outside" in capsys.readouterr().err


def test_scope_violation_restores_and_exits_four(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    _fast_delegate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(fd, "snapshot_root", lambda: {})
    monkeypatch.setattr(fd, "scope_violations", lambda *a: ["escaped.py"])
    monkeypatch.setattr(fd, "run_argv", lambda *a, **k: (0, "ok", ""))
    monkeypatch.setattr(fd, "acquire_admission", lambda: 1)
    monkeypatch.setattr(fd, "acquire_lock", lambda *a, **k: True)
    monkeypatch.setattr(fd, "release_admission", lambda lease: None)
    monkeypatch.setattr(fd, "release_lock", lambda *a, **k: None)
    monkeypatch.setattr(fd, "capture", lambda *a: "rid")
    restored = []
    monkeypatch.setattr(
        fd, "restore", lambda directory, run_id: restored.append(run_id) or True
    )

    args = _delegate_args(
        directory=str(tmp_path),
        write=True,
        restore_on_failure=True,
        enforce_scope=True,
    )
    assert fd.delegate(args) == fd.SCOPE_EXIT_CODE
    assert restored == ["rid"]
    err = capsys.readouterr().err
    assert "out-of-fence paths above are NOT covered" in err


def test_failed_run_restores_snapshot(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    _fast_delegate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(fd, "snapshot_root", lambda: {})
    monkeypatch.setattr(fd, "scope_violations", lambda *a: [])
    monkeypatch.setattr(fd, "run_argv", lambda *a, **k: (3, "OUT", "ERR"))
    monkeypatch.setattr(fd, "acquire_admission", lambda: 1)
    monkeypatch.setattr(fd, "acquire_lock", lambda *a, **k: True)
    monkeypatch.setattr(fd, "release_admission", lambda lease: None)
    monkeypatch.setattr(fd, "release_lock", lambda *a, **k: None)
    monkeypatch.setattr(fd, "capture", lambda *a: "rid")
    restored = []
    monkeypatch.setattr(
        fd, "restore", lambda directory, run_id: restored.append(run_id) or True
    )
    monkeypatch.setattr(fd.time, "sleep", lambda *_a: None)

    args = _delegate_args(
        directory=str(tmp_path),
        write=True,
        restore_on_failure=True,
        retries=0,
    )
    assert fd.delegate(args) == fd.PROVIDER_EXIT_CODE
    assert restored == ["rid"]


def test_successful_write_with_no_changes_warns(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    _fast_delegate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(fd, "snapshot_root", lambda: {})
    monkeypatch.setattr(fd, "scope_violations", lambda *a: [])
    monkeypatch.setattr(fd, "run_argv", lambda *a, **k: (0, "ok", ""))
    monkeypatch.setattr(fd, "acquire_admission", lambda: 1)
    monkeypatch.setattr(fd, "acquire_lock", lambda *a, **k: True)
    monkeypatch.setattr(fd, "release_admission", lambda lease: None)
    monkeypatch.setattr(fd, "release_lock", lambda *a, **k: None)

    fake_ws = type(
        "M", (), {"changed_workspace_paths": staticmethod(lambda before, after: [])}
    )
    fake_ps = type("M", (), {"fingerprint": staticmethod(lambda root: None)})

    def loader(name):
        if name == "workspace_snapshot":
            return fake_ws
        if name == "protected_state":
            return fake_ps
        raise ImportError(name)

    monkeypatch.setattr(fd, "_load_sibling", loader)

    args = _delegate_args(
        directory=str(tmp_path),
        write=True,
        allow_control_paths=True,
    )
    assert fd.delegate(args) == 0
    err = capsys.readouterr().err
    assert "changed no file" in err


def test_control_and_protected_state_violations_block(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    _fast_delegate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(fd, "scope_violations", lambda *a: [])
    monkeypatch.setattr(fd, "run_argv", lambda *a, **k: (0, "ok", ""))

    monkeypatch.setattr(fd, "_new_control_violations", lambda *a: ["tools/x.py"])
    assert fd.delegate(_delegate_args(directory=str(tmp_path))) == 3

    monkeypatch.setattr(fd, "_new_control_violations", lambda *a: [])
    monkeypatch.setattr(fd._core, "protected_state_violation", lambda *a, **k: 6)
    assert fd.delegate(_delegate_args(directory=str(tmp_path))) == 6


def test_delegate_json_envelope(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fd, "ROOT", tmp_path)
    _fast_delegate_env(tmp_path, monkeypatch)
    monkeypatch.setattr(fd, "scope_violations", lambda *a: [])
    monkeypatch.setattr(fd, "run_argv", lambda *a, **k: (0, "hello", ""))

    assert fd.delegate(_delegate_args(directory=str(tmp_path), json=True)) == 0
    payload = __import__("json").loads(capsys.readouterr().out)
    assert payload == {"text": "hello", "model": "m", "platform": "claude", "scope": ""}
