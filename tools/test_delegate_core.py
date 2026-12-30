#!/usr/bin/env python3
"""Unit tests for the shared helpers in tools/_delegate_core.py.

The wrapper test modules cover the shared helpers through each wrapper; these
cases pin the pure/shared contract directly, with no subprocess and no network.
"""

from __future__ import annotations

import json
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

from tools import _delegate_core as core  # noqa: E402

# ── output / errors ──────────────────────────────────────────────────────────


def test_error_result_shape_without_and_with_arm():
    plain = core.error_result("boom")
    assert plain == {
        "text": "",
        "events": [],
        "session_id": None,
        "tokens": None,
        "cost": None,
        "error": "boom",
    }
    armed = core.error_result("boom", arm="opencode")
    assert armed["arm"] == "opencode"
    assert armed["error"] == "boom"


def test_stderr_helpers(capsys):
    core.prefixed_stderr("demo", "hello")
    core.newline_stderr("plain")
    core.stderr_print("raw")
    err = capsys.readouterr().err
    assert "[demo] hello" in err
    assert "plain" in err
    assert "raw" in err


def test_make_streams_encoding_safe_relaxes_both_streams(monkeypatch):
    calls: list[dict] = []

    class _Stream:
        def reconfigure(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(core.sys, "stdout", _Stream())
    monkeypatch.setattr(core.sys, "stderr", _Stream())

    core.make_streams_encoding_safe()

    assert calls == [{"encoding": "utf-8", "errors": "replace"}] * 2


def test_emit_result_passes_spill_options_and_prints_preview(
    monkeypatch, capsys, tmp_path
):
    seen: dict = {}

    class _Compaction:
        @staticmethod
        def spill_output(text, run_id, root, **kwargs):
            seen.update(text=text, run_id=run_id, root=root, **kwargs)
            return "PREVIEW\n", tmp_path / "report.md"

    messages: list[str] = []

    def load_sibling(name):
        messages.append(name)
        return _Compaction

    core.emit_result(
        "LONG", "run-1", tmp_path, load_sibling=load_sibling, spill_chars=10
    )

    assert messages == ["compaction"]
    assert seen["spill_chars"] == 10
    assert seen["head_chars"] == core.PREVIEW_CHARS
    assert seen["tail_chars"] == 500
    assert seen["report_dir"] == core.REPORT_DIR
    assert capsys.readouterr().out == "PREVIEW\n\n"


# ── sibling imports / env helpers ────────────────────────────────────────────


def test_import_sibling_loads_a_module_from_the_tools_dir(monkeypatch, tmp_path):
    name = "_delegate_core_test_sibling"
    (tmp_path / f"{name}.py").write_text("VALUE = 42\n", encoding="utf-8")
    monkeypatch.setattr(core.sys, "path", list(sys.path))

    try:
        module = core.import_sibling(name, tmp_path)
        assert module.VALUE == 42
    finally:
        sys.modules.pop(name, None)


def test_dunder_import_sibling_loads_a_module_from_the_tools_dir(monkeypatch, tmp_path):
    name = "_delegate_core_test_dunder_sibling"
    (tmp_path / f"{name}.py").write_text("VALUE = 7\n", encoding="utf-8")
    monkeypatch.setattr(core.sys, "path", list(sys.path))

    try:
        module = core.dunder_import_sibling(name, tmp_path)
        assert module.VALUE == 7
    finally:
        sys.modules.pop(name, None)


def test_package_sibling_prefers_the_tools_package(monkeypatch, tmp_path):
    calls: list[str] = []

    def fake_import(name):
        calls.append(name)
        return f"module:{name}"

    monkeypatch.setattr(core.sys, "path", list(sys.path))
    monkeypatch.setattr(core.importlib, "import_module", fake_import)

    assert core.package_sibling("thing", tmp_path, tmp_path / "tools") == (
        "module:tools.thing"
    )
    assert calls == ["tools.thing"]


def test_package_sibling_falls_back_to_the_bare_module(monkeypatch, tmp_path):
    calls: list[str] = []

    def fake_import(name):
        calls.append(name)
        if name.startswith("tools."):
            raise ImportError("no package form")
        return f"module:{name}"

    monkeypatch.setattr(core.sys, "path", list(sys.path))
    monkeypatch.setattr(core.importlib, "import_module", fake_import)

    assert core.package_sibling("thing", tmp_path, tmp_path / "tools") == (
        "module:thing"
    )
    assert calls == ["tools.thing", "thing"]


def test_env_helpers_forward_the_loader():
    names: list[str] = []

    class _Env:
        @staticmethod
        def load_project_env():
            names.append("load_project_env")

        @staticmethod
        def model_override(role):
            names.append(f"model_override:{role}")
            return "model-x"

    loader = lambda name: _Env  # noqa: E731 - one-line test double

    core.load_project_env(loader)
    assert core.model_override("opencode", loader) == "model-x"
    assert names == ["load_project_env", "model_override:opencode"]


# ── workspace state ──────────────────────────────────────────────────────────


class _FakeSnapshot:
    """Minimal workspace_snapshot stand-in: changed = differing after paths."""

    @staticmethod
    def changed_workspace_paths(before, after):
        return sorted(path for path in after if before.get(path) != after[path])

    @staticmethod
    def paths_outside_directory(paths, prefix):
        if prefix in ("", "."):
            return []
        return [path for path in paths if not path.startswith(prefix + "/")]


def test_snapshot_tree_returns_none_for_a_missing_root(tmp_path):
    loader = lambda name: _FakeSnapshot  # noqa: E731 - one-line test double
    assert core.snapshot_tree(tmp_path / "absent", load_sibling=loader) is None


def test_git_porcelain_returns_empty_on_failure_and_nonzero(monkeypatch):
    def failing(*_args, **_kwargs):
        raise OSError("git missing")

    monkeypatch.setattr(core.subprocess, "run", failing)
    assert core.git_porcelain(".") == ""
    assert core.porcelain_or_none(".") is None

    def nonzero(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=["git"], returncode=1, stdout="x")

    monkeypatch.setattr(core.subprocess, "run", nonzero)
    assert core.git_porcelain(".") == ""
    assert core.porcelain_or_none(".") is None

    def clean(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=["git"], returncode=0, stdout=" M a\n")

    monkeypatch.setattr(core.subprocess, "run", clean)
    assert core.git_porcelain(".") == " M a\n"
    assert core.porcelain_or_none(".") == " M a\n"


def test_directory_is_root_compares_resolved_paths(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    assert core.directory_is_root(tmp_path, tmp_path) is True
    assert core.directory_is_root(tmp_path, sub) is False


def test_scope_violations_reports_paths_outside_allowed(tmp_path):
    allowed = tmp_path / "fence"
    allowed.mkdir()
    before = {"fence/a.txt": "1"}
    after = {"fence/a.txt": "2", "escaped.txt": "3"}
    loader = lambda name: _FakeSnapshot  # noqa: E731 - one-line test double

    assert core.scope_violations(
        before, after, allowed, root=tmp_path, load_sibling=loader
    ) == ["escaped.txt"]
    assert (
        core.scope_violations(None, after, allowed, root=tmp_path, load_sibling=loader)
        is None
    )


def test_before_from_restore_normalises_entries_and_rejects_gaps(tmp_path):
    entry_file = SimpleNamespace(path="src/keep.py", kind="file", value="hash")
    entry_link = SimpleNamespace(path="src/link", kind="link", value="target")
    snap = SimpleNamespace(entries=[entry_file, entry_link], partial=False)
    (tmp_path / "src").mkdir()
    outside = tmp_path.parent / "delegate-core-outside"

    assert core.before_from_restore(snap, tmp_path, tmp_path) == {
        "src/keep.py": "hash",
        "src/link": "link:target",
    }
    assert core.before_from_restore(snap, tmp_path, tmp_path / "src") == {
        "keep.py": "hash",
        "link": "link:target",
    }
    assert core.before_from_restore(None, tmp_path, tmp_path) is None
    assert core.before_from_restore(snap, tmp_path, outside) is None
    partial = SimpleNamespace(entries=[entry_file], partial=True)
    assert core.before_from_restore(partial, tmp_path, tmp_path) is None


# ── scope report / enforcement ───────────────────────────────────────────────


def _snapshot_loader(name):
    assert name == "workspace_snapshot"
    return _FakeSnapshot


def test_report_scope_fills_out_and_reports_outside_paths(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    before = {"src/keep.py": "a"}
    after = {"src/keep.py": "a", "docs/escaped.md": "b"}
    messages: list[str] = []
    out: list[str] = []

    core.report_scope(
        before,
        str(ws / "src"),
        {},
        root=ws,
        snapshot=lambda _root: after,
        load_sibling=_snapshot_loader,
        emit=messages.append,
        out=out,
    )

    assert out == ["docs/escaped.md"]
    assert "scope: 1 path(s) changed outside --directory" in messages[0]
    assert "docs/escaped.md" in messages[0]


def test_report_scope_swallows_a_failing_snapshot(tmp_path):
    messages: list[str] = []

    def exploding(_root):
        raise RuntimeError("after snapshot exploded")

    core.report_scope(
        {"a.py": "h"},
        str(tmp_path),
        {},
        root=tmp_path,
        snapshot=exploding,
        load_sibling=_snapshot_loader,
        emit=messages.append,
    )

    assert messages == ["scope: report unavailable (RuntimeError)"]


def test_report_scope_skips_when_the_run_reported_an_error(tmp_path):
    messages: list[str] = []
    core.report_scope(
        {"a.py": "h"},
        str(tmp_path),
        {"error": "boom"},
        root=tmp_path,
        snapshot=lambda _root: {"a.py": "x"},
        load_sibling=_snapshot_loader,
        emit=messages.append,
    )
    assert messages == []


def test_check_scope_strict_without_baseline_fails_closed(tmp_path):
    messages: list[str] = []
    code = core.check_scope(
        None,
        str(tmp_path),
        {},
        root=tmp_path,
        snapshot=lambda _root: {},
        load_sibling=_snapshot_loader,
        emit=messages.append,
        scope_error_code=4,
        enforce=True,
        before_exc=RuntimeError("before failed"),
    )
    assert code == 4
    assert messages == ["scope: snapshot unavailable (RuntimeError)"]


def test_check_scope_strict_missing_after_snapshot_fails_closed(tmp_path):
    messages: list[str] = []
    code = core.check_scope(
        {"src/keep.py": "h"},
        str(tmp_path),
        {},
        root=tmp_path,
        snapshot=lambda _root: None,
        load_sibling=_snapshot_loader,
        emit=messages.append,
        scope_error_code=4,
        enforce=True,
    )
    assert code == 4
    assert messages == ["scope: snapshot unavailable (after snapshot missing)"]


def test_check_scope_strict_raising_diff_fails_closed(tmp_path):
    class _RaisingSnapshot:
        @staticmethod
        def changed_workspace_paths(_before, _after):
            raise RuntimeError("diff failed")

    messages: list[str] = []
    code = core.check_scope(
        {"src/keep.py": "h"},
        str(tmp_path),
        {},
        root=tmp_path,
        snapshot=lambda _root: {},
        load_sibling=lambda _name: _RaisingSnapshot,
        emit=messages.append,
        scope_error_code=4,
        enforce=True,
    )
    assert code == 4
    assert messages == ["scope: snapshot unavailable (RuntimeError)"]


def test_check_scope_strict_clean_and_violation(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    messages: list[str] = []
    out: list[str] = []

    clean = core.check_scope(
        {"src/keep.py": "a"},
        str(ws / "src"),
        {},
        root=ws,
        snapshot=lambda _root: {"src/keep.py": "a"},
        load_sibling=_snapshot_loader,
        emit=messages.append,
        scope_error_code=4,
        enforce=True,
        out=out,
    )
    assert clean == 0
    assert out == []
    assert messages == []

    violation = core.check_scope(
        {"src/keep.py": "a"},
        str(ws / "src"),
        {},
        root=ws,
        snapshot=lambda _root: {"docs/escaped.md": "b"},
        load_sibling=_snapshot_loader,
        emit=messages.append,
        scope_error_code=4,
        enforce=True,
    )
    assert violation == 4
    assert "docs/escaped.md" in messages[0]


def test_changed_paths_from_scope_normalises_relative_to_target(tmp_path):
    marker = object()
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)

    assert core.changed_paths_from_scope([marker], marker, str(ws / "src"), ws) is None
    assert core.changed_paths_from_scope([], marker, str(ws / "src"), ws) is None
    scope_out = ["src/new.py", "docs/escaped.md"]
    assert core.changed_paths_from_scope(scope_out, marker, str(ws / "src"), ws) == [
        "new.py"
    ]
    assert core.changed_paths_from_scope(scope_out, marker, str(ws), ws) == scope_out
    outside = tmp_path / "outside"
    outside.mkdir()
    assert core.changed_paths_from_scope(scope_out, marker, str(outside), ws) == []


# ── prompt preparation / guards ──────────────────────────────────────────────


class _Guard:
    def __init__(self, *, matched=None, credential=None):
        self.matched = matched
        self.credential = credential

    def match_prompt(self, _text):
        return self.matched

    def credential_path_in(self, _text):
        return self.credential


def test_blocked_prompt_destructive_then_credential_then_bypass():
    assert (
        core.blocked_prompt(
            "x",
            guard_rules=_Guard(matched="git push --force", credential="ssh_key_file"),
        )
        == "git push --force"
    )
    assert (
        core.blocked_prompt("x", guard_rules=_Guard(credential="ssh_key_file"))
        == "credential path (ssh_key_file)"
    )
    assert (
        core.blocked_prompt(
            "x",
            allow_credential_paths=True,
            guard_rules=_Guard(credential="ssh_key_file"),
        )
        is None
    )


def test_tier_refusal_forwards_the_directory():
    seen: list[str] = []

    def refusal(directory):
        seen.append(directory)
        return "tier=client refuses provider"

    gate = SimpleNamespace(refusal_for_project=refusal)
    assert (
        core.tier_refusal("some/dir", tier_gate=gate) == "tier=client refuses provider"
    )
    assert seen == ["some/dir"]


def test_brief_too_long_emits_the_guard_line_only_when_over():
    messages: list[str] = []
    assert core.brief_too_long("ok", max_prompt_chars=2, emit=messages.append) is False
    assert messages == []

    assert core.brief_too_long("too long", max_prompt_chars=2, emit=messages.append)
    assert "[guard] brief is 8 characters" in messages[0]
    assert "accepts 32767" in messages[0]


def test_prepend_handoff_prefixes_fresh_and_reports_stale():
    messages: list[str] = []
    prompt = core.prepend_handoff(
        "brief",
        "",
        load_prefix=lambda _path: "<handoff/>\n",
        emit=messages.append,
    )
    assert prompt == "<handoff/>\nbrief"
    assert messages == []
    assert (
        core.prepend_handoff(
            "brief", None, load_prefix=lambda _p: "x", emit=lambda _m: None
        )
        == "brief"
    )

    stale = core.prepend_handoff(
        "brief", "pack", load_prefix=lambda _path: "", emit=messages.append
    )
    assert stale == "brief"
    assert messages == ["[handoff] no fresh checkpoint; using the prompt as given"]


def test_build_final_prompt_orders_guardrail_before_handoff():
    prompt = core.build_final_prompt(
        "do it",
        handoff=None,
        load_prefix=lambda _path: "<handoff/>\n",
        apply_guardrail=lambda task: "GUARD\n" + task,
        max_prompt_chars=1_000,
        emit=lambda _m: None,
    )
    assert prompt == "GUARD\ndo it"

    with_handoff = core.build_final_prompt(
        "do it",
        handoff="",
        load_prefix=lambda _path: "<handoff/>\n",
        apply_guardrail=lambda task: "GUARD\n" + task,
        max_prompt_chars=1_000,
        emit=lambda _m: None,
    )
    assert with_handoff == "GUARD\n<handoff/>\ndo it"


def test_build_final_prompt_reports_too_long_with_separate_guard_emit():
    messages: list[str] = []
    guards: list[str] = []
    result = core.build_final_prompt(
        "12345",
        handoff="",
        load_prefix=lambda _path: "PREFIX",
        apply_guardrail=lambda task: "G" + task,
        max_prompt_chars=5,
        emit=messages.append,
        emit_guard=guards.append,
    )
    assert result is None
    assert messages == []
    assert "The brief is 5" in guards[0]
    assert "the guardrail and handoff add" in guards[0]
    assert "add 7." in guards[0]


# ── usage logging ────────────────────────────────────────────────────────────


def test_usage_start_entry_key_order_with_and_without_agent():
    plain = core.usage_start_entry("m", 3, "run-1")
    assert list(plain) == [
        "ts",
        "model",
        "prompt_chars",
        "elapsed_s",
        "phase",
        "run_id",
    ]
    assert plain["elapsed_s"] == 0

    armed = core.usage_start_entry("m", 3, "run-1", agent="a", with_agent=True)
    assert list(armed) == [
        "ts",
        "model",
        "agent",
        "prompt_chars",
        "elapsed_s",
        "phase",
        "run_id",
    ]
    assert armed["agent"] == "a"


def test_usage_finish_entry_key_order_matches_sibling_usage_shape():
    row = core.usage_finish_entry(
        model="m",
        prompt_len=3,
        elapsed=1.234,
        run_id="run-1",
        session_id="sess",
        usage={"total": 5},
        cost=0.25,
        error=None,
        agent="a",
        with_agent=True,
        before_phase={"arm": "opencode"},
        after_run_id={"sandbox": "win"},
    )
    assert list(row) == [
        "ts",
        "model",
        "agent",
        "prompt_chars",
        "elapsed_s",
        "session_id",
        "usage",
        "cost",
        "error",
        "arm",
        "phase",
        "run_id",
        "sandbox",
    ]
    assert row["elapsed_s"] == 1.23
    assert row["arm"] == "opencode"
    assert row["sandbox"] == "win"
    assert row["phase"] == "finish"


def test_append_jsonl_row_writes_rows_and_swallows_oserror(tmp_path):
    log = tmp_path / "usage.jsonl"
    core.append_jsonl_row(log, {"a": 1}, newline="\n")
    core.append_jsonl_row(log, {"a": 2}, newline="\n")
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert rows == [{"a": 1}, {"a": 2}]
    assert b"\r\n" not in log.read_bytes()

    blocked = tmp_path / "is-a-directory"
    blocked.mkdir()
    core.append_jsonl_row(blocked, {"a": 1})  # must not raise


def test_add_session_entry_forwards_the_row_and_swallows_failure():
    calls: list[dict] = []

    class _State:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def add_session_entry(self, **kwargs):
            calls.append(kwargs)

    module = SimpleNamespace(SharedState=_State)
    core.add_session_entry(
        load_shared_state=lambda: module,
        engine="free-claude",
        model="m",
        session_id="s",
        summary="x" * 600,
        files_changed=["a.py"],
        scope_clean=True,
    )
    assert calls[0]["summary"] == "x" * 500
    assert calls[0]["files_changed"] == ["a.py"]
    assert calls[0]["verification"] == {"scope_clean": True}

    def boom():
        raise RuntimeError("db down")

    messages: list[str] = []
    core.add_session_entry(
        load_shared_state=boom,
        engine="free-claude",
        model="m",
        session_id="s",
        summary="x",
        files_changed=[],
        scope_clean=False,
        emit=messages.append,
        label="free_delegate",
    )
    assert messages == ["free_delegate: session log skipped (RuntimeError)"]


# ── shared state: admission and locks ────────────────────────────────────────


def test_acquire_and_release_admission_lease_messages():
    released: list[tuple] = []

    class _State:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def acquire_admission(self, *, lane):
            return 41

        def release_admission(self, lease_id, *, lane):
            released.append((lease_id, lane))

    assert core.acquire_admission_lease(lambda: _State(), lane="opencode") == 41
    core.release_admission_lease(lambda: _State(), 41, lane="opencode")
    assert released == [(41, "opencode")]

    def broken():
        raise RuntimeError("db locked")

    messages: list[str] = []
    assert (
        core.acquire_admission_lease(
            broken,
            lane="gemini",
            emit=messages.append,
            label="antigravity",
        )
        is None
    )
    assert messages == [
        "antigravity: admission service failed (RuntimeError); refusing to start"
    ]

    messages.clear()
    assert (
        core.acquire_admission_lease(
            broken,
            lane="opencode",
            emit=messages.append,
            label="opencode",
            refusal_suffix="",
        )
        is None
    )
    assert messages == ["opencode: admission service failed (RuntimeError)"]

    class _BrokenRelease(_State):
        def release_admission(self, lease_id, *, lane):
            raise RuntimeError("db locked")

    messages.clear()
    core.release_admission_lease(
        lambda: _BrokenRelease(),
        1,
        lane="opencode",
        emit=messages.append,
        label="opencode",
    )
    assert messages == [
        "opencode: could not release the admission lease (RuntimeError)"
    ]


def test_acquire_lock_guarded_missing_module_allows_and_broken_refuses():
    assert (
        core.acquire_lock_guarded(
            load_shared_state=lambda: (_ for _ in ()).throw(ImportError("absent")),
            key="src",
            engine="free-claude",
            model="m",
            session_id="s",
            reason="r",
            emit=lambda _m: None,
            label="free_delegate",
            missing_module_allows=True,
        )
        is True
    )

    with pytest.raises(ImportError):
        core.acquire_lock_guarded(
            load_shared_state=lambda: (_ for _ in ()).throw(ImportError("absent")),
            key="src",
            engine="e",
            model=None,
            session_id="s",
            reason="r",
            emit=lambda _m: None,
            label="label",
        )

    class _Boom:
        def __init__(self, *_args, **_kwargs):
            raise OSError("database is locked")

    messages: list[str] = []
    module = SimpleNamespace(SharedState=_Boom)
    assert (
        core.acquire_lock_guarded(
            load_shared_state=lambda: module,
            key="src",
            engine="free-claude",
            model="m",
            session_id="s",
            reason="r",
            emit=messages.append,
            label="free_delegate",
            missing_module_allows=True,
        )
        is False
    )
    assert messages == [
        "free_delegate: lock service failed (OSError); refusing to write without a lock"
    ]


def test_release_lock_guarded_reports_failure_without_raising():
    class _Broken:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def release_directory_lock(self, _key, **_kwargs):
            raise RuntimeError("stuck")

    messages: list[str] = []
    core.release_lock_guarded(
        load_shared_state=lambda: SimpleNamespace(SharedState=_Broken),
        key="src",
        engine="free-claude",
        session_id="s",
        emit=messages.append,
        label="free_delegate",
    )
    assert messages == [
        "free_delegate: could not release the directory lock (RuntimeError)"
    ]


def test_directory_lock_helpers_forward_arguments():
    recorded: list[tuple] = []

    class _State:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def acquire_directory_lock(self, key, **kwargs):
            recorded.append(("acquire", key, kwargs))
            return True

        def release_directory_lock(self, key, **kwargs):
            recorded.append(("release", key, kwargs))

    factory = _State
    assert (
        core.acquire_directory_lock(
            factory,
            "src",
            engine="gemini",
            model="m",
            session_id="s",
            reason="Antigravity headless write delegation",
        )
        is True
    )
    core.release_directory_lock(factory, "src", engine="gemini", session_id="s")
    assert recorded[0][0] == "acquire"
    assert recorded[0][2]["reason"] == "Antigravity headless write delegation"
    assert recorded[1] == ("release", "src", {"engine": "gemini", "session_id": "s"})


def test_lock_key_is_repo_relative(tmp_path):
    sub = tmp_path / "src"
    sub.mkdir()
    assert core.lock_key(sub, tmp_path) == "src"
    assert core.lock_key(tmp_path, tmp_path) == "."
    outside = tmp_path.parent / "outside-delegate-core"
    assert core.lock_key(outside, tmp_path) == str(outside)


# ── control paths ────────────────────────────────────────────────────────────


def test_new_control_violations_and_content_digests_forward_through_module():
    seen: dict = {}

    def new_violations(before, after, *, before_digests=None, root=None):
        seen.update(
            before=before,
            after=after,
            before_digests=before_digests,
            root=root,
        )
        return ["tools/guard_rules.py"]

    module = SimpleNamespace(
        violations=lambda porcelain: ["tools/guard_rules.py"] if porcelain else [],
        content_digests=lambda root, paths: {path: f"{root}:{path}" for path in paths},
        new_violations=new_violations,
    )

    assert core.new_control_violations(
        module, None, None, before_digests={"a": "b"}, root=Path("r")
    ) == ["tools/guard_rules.py"]
    assert seen == {
        "before": "",
        "after": "",
        "before_digests": {"a": "b"},
        "root": Path("r"),
    }
    assert core.content_digests(module, Path("root"), " M tools/guard_rules.py") == {
        "tools/guard_rules.py": "root:tools/guard_rules.py"
    }


def test_control_path_violation_messages_dump_and_exit_code():
    messages: list[str] = []
    assert core.control_path_violation([], emit=messages.append) == 0
    assert messages == []

    code = core.control_path_violation(
        ["tools/a.py", "AGENTS.md"],
        emit=messages.append,
        result={"text": "worker output"},
        dump_worker_output=True,
    )
    assert code == 3
    assert messages[0] == (
        "[control-path] worker changed harness control paths: tools/a.py, AGENTS.md"
    )
    assert messages[1] == "--- worker output (control-path violation) ---"
    assert messages[2] == "worker output"

    messages.clear()
    assert (
        core.control_path_violation(
            ["tools/a.py"],
            emit=messages.append,
            label="control-path violation; changed: ",
        )
        == 3
    )
    assert messages == ["control-path violation; changed: tools/a.py"]


# ── protected state helpers ──────────────────────────────────────────────────


def test_protected_state_violation_missing_baseline_and_change():
    calls: list[tuple] = []

    class _Protected:
        @staticmethod
        def fingerprint(_root):
            return {"a": "b"}

        @staticmethod
        def new_violations(before, after, **kwargs):
            calls.append((before, after, kwargs))
            return [" .solocode/reviews/forged.json".strip()]

    messages: list[str] = []
    assert (
        core.protected_state_violation(
            _Protected, Path("."), None, emit=messages.append
        )
        == 3
    )
    assert messages == [
        "[control-path] could not fingerprint protected state before the run"
    ]

    messages.clear()
    assert (
        core.protected_state_violation(
            _Protected,
            Path("."),
            {"a": "b"},
            allow_new_under=(".solocode/task-receipts/",),
            emit=messages.append,
        )
        == 3
    )
    assert messages[0] == (
        "[control-path] worker changed protected state: .solocode/reviews/forged.json"
    )
    assert calls[0][2] == {"allow_new_under": (".solocode/task-receipts/",)}

    calls.clear()
    assert (
        core.protected_state_violation(
            _Protected, Path("."), {"a": "b"}, emit=lambda _m: None
        )
        == 3
    )
    assert calls[0][2] == {}


def test_home_credential_violation_and_gate_changes():
    messages: list[str] = []
    assert (
        core.home_credential_violation(
            SimpleNamespace(), None, allowed=False, home=Path("."), emit=messages.append
        )
        == 0
    )
    assert messages == []

    protected = SimpleNamespace(
        home_changes=lambda _before, _after: [".gitconfig", ".netrc"],
        home_fingerprint=lambda _home: {"x": "y"},
        gate_changes=lambda _before, _after: ["tools/guard_rules.py"],
        gate_fingerprint=lambda _root: {"g": "h"},
    )
    assert (
        core.home_credential_violation(
            protected,
            {"x": "y"},
            allowed=True,
            home=Path("."),
            emit=messages.append,
        )
        == 0
    )
    assert messages == []

    assert (
        core.home_credential_violation(
            protected,
            {"x": "y"},
            allowed=False,
            home=Path("."),
            emit=messages.append,
        )
        == 3
    )
    assert messages == [
        "[home] the run changed operator credentials: .gitconfig, .netrc"
    ]

    messages.clear()
    core.report_gate_changes(
        protected, Path("."), {"g": "h"}, allowed=False, emit=messages.append
    )
    assert messages == []
    core.report_gate_changes(
        protected, Path("."), {"g": "h"}, allowed=True, emit=messages.append
    )
    assert messages == [
        "[control-path] the fence moved during the run: tools/guard_rules.py"
    ]


def test_ignored_write_violation_allowed_and_denied():
    protected = SimpleNamespace(
        recent_ignored_writes=lambda _root, _since: ["node_modules/pkg/index.js"]
    )
    messages: list[str] = []
    assert (
        core.ignored_write_violation(
            protected,
            Path("."),
            1.0,
            allowed=True,
            emit=messages.append,
        )
        == 0
    )
    assert messages == ["[ignored-writes] allowed: node_modules/pkg/index.js"]

    messages.clear()
    assert (
        core.ignored_write_violation(
            protected,
            Path("."),
            1.0,
            allowed=False,
            emit=messages.append,
        )
        == 3
    )
    assert messages == [
        "[ignored-writes] the run wrote into a generated tree: node_modules/pkg/index.js",
        "[ignored-writes] re-run with --allow-ignored-writes if that was intended",
    ]


def test_safe_state_reads_values_and_failures_as_none():
    protected = SimpleNamespace(
        fingerprint=lambda _root: {"a": "b"},
        gate_fingerprint=lambda _root: None,
    )
    assert core.safe_state(protected, "fingerprint", Path(".")) == {"a": "b"}
    assert core.safe_state(protected, "gate_fingerprint", Path(".")) is None

    def boom(_root):
        raise RuntimeError("unreadable")

    broken = SimpleNamespace(fingerprint=boom)
    assert core.safe_state(broken, "fingerprint", Path(".")) is None


# ── restore / receipts / post-run checks ─────────────────────────────────────


def test_capture_restore_snapshot_disabled_error_and_success():
    calls: list[tuple] = []
    messages: list[str] = []
    module = SimpleNamespace(
        capture=lambda root, target: (
            calls.append((root, target)) or SimpleNamespace(run_id="restore-1")
        )
    )

    assert (
        core.capture_restore_snapshot(
            module, Path("r"), Path("t"), enabled=False, emit=messages.append
        )
        is None
    )
    assert calls == []
    assert messages == []

    snap = core.capture_restore_snapshot(
        module, Path("r"), Path("t"), enabled=True, emit=messages.append
    )
    assert snap.run_id == "restore-1"
    assert messages == [
        "[restore] snapshot=restore-1 "
        "(undo: python tools/restore.py apply restore-1 --yes)"
    ]

    def failing(_root, _target):
        raise OSError("disk full")

    messages.clear()
    broken = SimpleNamespace(capture=failing)
    assert (
        core.capture_restore_snapshot(
            broken, Path("r"), Path("t"), enabled=True, emit=messages.append
        )
        is None
    )
    assert messages == ["[restore] unavailable: disk full"]


def test_revert_on_failure_only_when_enabled_with_a_snapshot():
    applied: list[tuple] = []
    messages: list[str] = []
    module = SimpleNamespace(
        apply=lambda root, snapshot, delete_new=False: (
            applied.append((root, snapshot, delete_new)) or {"restore": 2}
        )
    )
    snap = object()

    core.revert_on_failure(module, Path("r"), None, enabled=True, emit=messages.append)
    core.revert_on_failure(module, Path("r"), snap, enabled=False, emit=messages.append)
    assert applied == []

    core.revert_on_failure(module, Path("r"), snap, enabled=True, emit=messages.append)
    assert applied == [(Path("r"), snap, True)]
    assert messages == ["[restore] reverted: {'restore': 2}"]

    def failing(_root, _snapshot, delete_new=False):
        raise OSError("cannot write")

    messages.clear()
    core.revert_on_failure(
        SimpleNamespace(apply=failing),
        Path("r"),
        snap,
        enabled=True,
        emit=messages.append,
    )
    assert messages == ["[restore] revert failed: cannot write"]


def test_receipt_status_covers_every_verdict():
    assert core.receipt_status(0, {"error": None}, scope_error_code=4) == "VERIFIED"
    assert core.receipt_status(4, {}, scope_error_code=4) == "SCOPE_VIOLATION"
    assert core.receipt_status(2, {"error": "boom"}, scope_error_code=4) == "FAILED"
    assert core.receipt_status(0, {"error": "boom"}, scope_error_code=4) == "FAILED"


def test_record_receipt_records_and_swallows_failure(tmp_path):
    recorded: list[dict] = []

    class _Receipts:
        @staticmethod
        def record_task_receipt(**kwargs):
            recorded.append(kwargs)
            return tmp_path / "receipt.json"

    messages: list[str] = []
    core.record_receipt(
        load_sibling=lambda _name: _Receipts,
        task="do it",
        worker="opencode",
        model="m",
        allowed_directory=str(tmp_path),
        status="VERIFIED",
        run_id="run-1",
        emit=messages.append,
    )
    assert recorded == [
        {
            "task": "do it",
            "worker": "opencode",
            "model": "m",
            "allowed_directory": str(tmp_path),
            "status": "VERIFIED",
            "run_id": "run-1",
        }
    ]
    assert messages == ["task_receipt: receipt.json"]

    def missing(_name):
        raise RuntimeError("no module")

    messages.clear()
    core.record_receipt(
        load_sibling=missing,
        task="do it",
        worker="opencode",
        model="m",
        allowed_directory=str(tmp_path),
        status="FAILED",
        run_id="run-2",
        emit=messages.append,
    )
    assert messages == ["task_receipt: unavailable (RuntimeError)"]


def test_run_post_run_checks_builds_argv_and_reports_blocking_finding():
    seen: list[list[str]] = []
    module = SimpleNamespace(main=lambda argv: (seen.append(argv) or 0))
    messages: list[str] = []

    assert (
        core.run_post_run_checks(
            module,
            "dir",
            allow_control_paths=True,
            changed_paths=["a.py", "b.py"],
            emit=messages.append,
        )
        == 0
    )
    assert seen == [
        [
            "--directory",
            "dir",
            "--strict",
            "--allow-test-edits",
            "--changed",
            "a.py",
            "b.py",
        ]
    ]
    assert messages == []

    blocking = SimpleNamespace(main=lambda _argv: 3)
    assert (
        core.run_post_run_checks(
            blocking,
            "dir",
            allow_control_paths=False,
            changed_paths=None,
            emit=messages.append,
        )
        == 3
    )
    assert messages == ["[post-run] blocking finding; see the lines above"]


# ── process / result reporting ───────────────────────────────────────────────


class _Proc:
    def __init__(self, *, out="out", err="err", returncode=0, timeout=False):
        self.pid = 4242
        self.returncode = returncode
        self._out = out
        self._err = err
        self._timeout = timeout

    def communicate(self, timeout=None):
        if self._timeout:
            self._timeout = False
            raise subprocess.TimeoutExpired(cmd="worker", timeout=timeout or 0)
        return self._out, self._err


def test_collect_registered_output_normal_and_timeout():
    finishes: list[tuple] = []
    killed: list[int] = []

    class _Registry:
        @staticmethod
        def record_finish(run_id, exit_code, *, state):
            finishes.append((run_id, exit_code, state))

    control = SimpleNamespace(kill_tree=lambda pid: killed.append(pid))
    result = core.collect_registered_output(
        _Proc(out="o", err="e", returncode=0),
        "run-1",
        registry=_Registry,
        load_control=lambda: control,
        timeout_s=5,
    )
    assert result == ("o", "e", False, None)
    assert finishes == [("run-1", 0, "exited")]

    finishes.clear()
    timed = core.collect_registered_output(
        _Proc(out="partial", err="e", returncode=0, timeout=True),
        "run-2",
        registry=_Registry,
        load_control=lambda: control,
        timeout_s=5,
    )
    assert timed == ("partial", "e", True, None)
    assert killed == [4242]
    assert finishes == [("run-2", 0, "timeout")]


def test_collect_registered_output_communicate_failure_records_and_reports():
    finishes: list[tuple] = []

    class _Registry:
        @staticmethod
        def record_finish(run_id, exit_code, *, state):
            finishes.append((run_id, exit_code, state))

    class _Broken(_Proc):
        def communicate(self, timeout=None):
            raise RuntimeError("pipe closed")

    messages: list[str] = []
    stdout, stderr, timed_out, error = core.collect_registered_output(
        _Broken(),
        "run-1",
        registry=_Registry,
        load_control=lambda: None,
        timeout_s=5,
        on_communicate_error=lambda exc: messages.append(str(exc)),
    )
    assert (stdout, stderr, timed_out) == ("", "", False)
    assert isinstance(error, RuntimeError)
    assert finishes == [("run-1", None, "failed")]
    assert messages == ["pipe closed"]

    with pytest.raises(RuntimeError):
        core.collect_registered_output(
            _Broken(),
            "run-2",
            registry=_Registry,
            load_control=lambda: None,
            timeout_s=5,
        )


def test_timeout_result_keeps_parse_fragment_and_raw_fallback():
    parsed = core.timeout_result(
        '{"type":"text"}',
        5,
        parse=lambda _stdout: {"text": "half an answer", "error": None},
    )
    assert parsed == {
        "text": "half an answer",
        "error": "Timeout after 5s",
        "timed_out": True,
    }

    def exploding(_stdout):
        raise AttributeError("no events field")

    raw = core.timeout_result("partial raw", 5, parse=exploding)
    assert raw["text"] == "partial raw"
    assert raw["error"] == "Timeout after 5s"
    assert raw["timed_out"] is True

    empty = core.timeout_result("", 5, parse=exploding)
    assert empty["text"] == ""
    assert empty["error"] == "Timeout after 5s"
    assert empty["timed_out"] is True

    base = {"text": "", "error": "Timeout after 7s"}
    assert core.timeout_result("", 7, parse=exploding, base=base) is base


def test_report_result_error_and_timeout_fragment():
    messages: list[str] = []
    assert core.report_result_error({"error": None}, emit=messages.append) is None
    assert messages == []

    assert (
        core.report_result_error({"error": "boom"}, emit=messages.append, exit_code=2)
        == 2
    )
    assert messages == ["Error: boom"]

    messages.clear()
    core.report_timeout_fragment(
        {"timed_out": True, "text": "x" * 2500}, emit=messages.append
    )
    assert messages[0] == "--- partial output before the timeout (last 2000 chars) ---"
    assert messages[1] == "x" * 2000


def test_report_run_usage_with_and_without_cache_and_cost():
    result = {
        "session_id": "ses",
        "tokens": {
            "input": 1,
            "output": 2,
            "reasoning": 3,
            "total": 6,
            "cache": {"read": 4, "write": 5},
        },
        "cost": 0.123456,
    }
    messages: list[str] = []
    core.report_run_usage(result, 1.25, emit=messages.append, cache=True, cost=True)
    assert messages == [
        "session=ses  elapsed=1.2s",
        "tokens: in=1 out=2 reasoning=3 total=6 cache_read=4 cache_write=5",
        "cost: $0.123456",
    ]

    messages.clear()
    core.report_run_usage(result, 2.0, emit=messages.append)
    assert messages == [
        "session=ses  elapsed=2.0s",
        "tokens: in=1 out=2 total=6",
    ]

    messages.clear()
    core.report_run_usage({"session_id": None}, 0.5, emit=messages.append)
    assert messages == ["session=None  elapsed=0.5s"]


def test_inject_preflight_brief_and_fenced_lock_guarded(tmp_path):
    (tmp_path / "PRINCIPLES.md").write_text(
        "# Design Principles\n\n## P1 — Fail Closed\n\n"
        "**Rule:** When router fails, fail closed.\n**Because:** safety.\n**Example:** router.\n",
        encoding="utf-8",
    )
    base_prompt = core.STRICT_GUARDRAIL + "Fix tools/router.py"
    injected = core.inject_preflight_brief(base_prompt, tmp_path, ["tools/router.py"])
    assert "<preflight-brief" in injected
    assert injected.index(core.STRICT_GUARDRAIL) < injected.index("<preflight-brief")

    # Fail-safe when no targets or missing files
    assert core.inject_preflight_brief("hello", tmp_path, None) == "hello"
    assert (
        core.inject_preflight_brief("hello", tmp_path, ["nonexistent.xyz"]) == "hello"
    )

    # Fenced lock + verification
    import types

    from tools import shared_state

    fake_module = types.SimpleNamespace(
        SharedState=lambda: shared_state.SharedState(tmp_path / "state.db")
    )

    ok, token = core.acquire_fenced_lock_guarded(
        load_shared_state=lambda: fake_module,
        key="tools/router.py",
        engine="opencode",
        model="deepseek",
        session_id="s1",
        reason="test",
        emit=lambda _m: None,
        label="test",
    )
    assert ok is True and isinstance(token, int) and token > 0
    assert (
        core.verify_fence_guarded(
            load_shared_state=lambda: fake_module,
            key="tools/router.py",
            token=token,
            engine="opencode",
            emit=lambda _m: None,
            label="test",
        )
        is True
    )
    assert (
        core.verify_fence_guarded(
            load_shared_state=lambda: fake_module,
            key="tools/router.py",
            token=token + 99,
            engine="opencode",
            emit=lambda _m: None,
            label="test",
        )
        is False
    )


def test_check_delegate_depth_fail_closed_and_child_env():
    # Unset -> depth 0 allowed, child gets "1"
    ok, next_d, reason = core.check_delegate_depth({})
    assert ok is True and next_d == 1 and reason == ""
    assert core.child_delegate_env(next_d, {})[core.DELEGATE_DEPTH_ENV] == "1"

    # Depth 1 with default max 1 -> refused
    ok2, cur2, reason2 = core.check_delegate_depth({core.DELEGATE_DEPTH_ENV: "1"})
    assert ok2 is False and cur2 == 1 and "refused" in reason2

    # Invalid or negative values -> fail-closed
    for bad in ("abc", "-1"):
        ok_bad, _c, r_bad = core.check_delegate_depth({core.DELEGATE_DEPTH_ENV: bad})
        assert ok_bad is False and "refused" in r_bad

    # Max depth 2 with depth 1 -> allowed, child gets "2"
    ok3, next3, _r3 = core.check_delegate_depth(
        {core.DELEGATE_DEPTH_ENV: "1", core.MAX_DELEGATE_DEPTH_ENV: "2"}
    )
    assert ok3 is True and next3 == 2
