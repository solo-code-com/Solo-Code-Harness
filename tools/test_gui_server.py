#!/usr/bin/env python3
"""Tests for tools/gui_server.py — the local JEV worker console."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "gui_server.py"


def _load():
    spec = importlib.util.spec_from_file_location("tools.gui_server", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── discovery ────────────────────────────────────────────────────────────────


def test_env_key_names_returns_names_not_values(tmp_path):
    mod = _load()
    p = tmp_path / ".env"
    p.write_text("# comment\nA_KEY=super-secret\n\nB=2\nA_KEY=dup\n", encoding="utf-8")
    names = mod.env_key_names(p)
    assert names == ["A_KEY", "B"]
    assert all("secret" not in n for n in names)


def test_env_key_names_missing_file(tmp_path):
    assert _load().env_key_names(tmp_path / "nope") == []


def test_providers_reads_catalog(tmp_path):
    mod = _load()
    p = tmp_path / "opencode.json"
    p.write_text(
        json.dumps(
            {"providers": {"x": {"models": {"m1": {}, "m2": {}}}, "y": {"models": {}}}}
        ),
        encoding="utf-8",
    )
    assert mod.providers(p) == {"x": ["m1", "m2"], "y": []}


def test_providers_bad_json_is_empty(tmp_path):
    mod = _load()
    p = tmp_path / "opencode.json"
    p.write_text("{ not json", encoding="utf-8")
    assert mod.providers(p) == {}


def test_known_models_builds_flat_refs():
    mod = _load()
    assert mod.known_models({"b": ["k2"], "a": ["k1"]}) == [
        {"provider": "a", "key": "k1", "ref": "a/k1"},
        {"provider": "b", "key": "k2", "ref": "b/k2"},
    ]


def test_workers_ready_requires_cli_and_wrapper(tmp_path, monkeypatch):
    mod = _load()
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "opencode_delegate.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        mod.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == "opencode" else None,
    )
    by_id = {w["id"]: w for w in mod.workers(tmp_path)}
    assert by_id["opencode"]["ready"] is True
    assert by_id["kilo"]["ready"] is False  # CLI present? no -> not ready
    assert all(w["note"] is None for w in by_id.values())  # no worker is 'pending'


# ── argv builder / validation (the security-relevant part) ───────────────────


def test_build_argv_opencode_free():
    mod = _load()
    assert mod.build_argv("opencode", "b", None, {"free": True}) == [
        sys.executable,
        "tools/opencode_delegate.py",
        "b",
        "--free",
    ]


def test_build_argv_kilo_and_dsh():
    mod = _load()
    assert mod.build_argv("kilo", "b", "m", {}) == [
        sys.executable,
        "tools/kilo_cli_delegate.py",
        "b",
        "--model",
        "m",
    ]
    assert mod.build_argv("dsh", "b", None, {}) == [
        sys.executable,
        "tools/dsh_delegate.py",
        "b",
    ]


def test_build_argv_rejects_unknown_worker():
    mod = _load()
    with pytest.raises(ValueError):
        mod.build_argv("bogus", "b", None, {})


def test_validate_run_accepts_and_rejects():
    mod = _load()
    for worker in ("opencode", "kilo", "dsh", "gemini"):
        mod.validate_run(worker, "x", None, set())
    mod.validate_run("opencode", "x", "prov/key", {"prov/key"})
    for args in (
        ("bogus", "x", None, set()),
        ("opencode", "   ", None, set()),
        ("opencode", "x" * 25_000, None, set()),
        ("opencode", "x", "prov/nope", {"prov/key"}),
    ):
        with pytest.raises(ValueError):
            mod.validate_run(*args)


def test_build_argv_gemini_is_read_only_and_forwards_the_model():
    """The Gemini worker runs the Antigravity wrapper, never a write flag.

    The browser console can start a worker, so the argv it builds is the fence:
    a `--auto-approve` here would let a UI click edit the tree.
    """
    mod = _load()
    argv = mod.build_argv(
        "gemini", "brief", "gemini-4-hydrogen-high", {"allow_tools": True}
    )
    assert argv == [
        sys.executable,
        "tools/antigravity_delegate.py",
        "brief",
        "--model",
        "gemini-4-hydrogen-high",
        "--allow-tools",
    ]
    assert "--auto-approve" not in argv


def test_validate_run_rejects_a_non_gemini_model_for_the_gemini_worker():
    """A model from another family must not reach the Antigravity CLI."""
    mod = _load()
    with pytest.raises(ValueError, match="not a Gemini model"):
        mod.validate_run("gemini", "x", "opencode-go/deepseek-v4.1-flash", set())
    with pytest.raises(ValueError, match="bad model string"):
        mod.validate_run("gemini", "x", "bad model with spaces", set())


# ── HTTP surface ─────────────────────────────────────────────────────────────


@pytest.fixture()
def server():
    mod = _load()
    httpd = mod.build_server("127.0.0.1", 0, "tok123", 30)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield mod, httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def _call(port, path, *, token=None, method="GET", payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"X-Token": token} if token else {}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:  # noqa: S310 — fixed 127.0.0.1 URL
            return res.status, res.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_index_is_public_and_carries_the_token(server):
    _, port = server
    status, body = _call(port, "/")
    assert status == 200
    assert "Solo-Code Orchestrator Console" in body
    assert "tok123" in body  # injected so the page can call the API


def test_state_requires_token(server):
    _, port = server
    assert _call(port, "/api/state")[0] == 403
    status, body = _call(port, "/api/state", token="tok123")  # noqa: S106 — test fixture
    assert status == 200
    assert "workers" in json.loads(body)


def test_run_rejects_non_runnable_worker(server):
    _, port = server
    status, body = _call(
        port,
        "/api/run",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",  # noqa: S106 — test fixture
        payload={"worker": "bogus", "brief": "x"},
    )
    assert status == 400
    assert "not runnable" in body


def test_run_ok_with_mocked_runner(server, monkeypatch):
    mod, port = server
    monkeypatch.setattr(
        mod,
        "run_task",
        lambda w, b, m, f, t: {
            "argv": ["x"],
            "returncode": 0,
            "stdout": "ok",
            "stderr": "",
        },
    )
    status, body = _call(
        port,
        "/api/run",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",  # noqa: S106 — test fixture
        payload={"worker": "opencode", "brief": "do x"},
    )
    assert status == 200
    assert json.loads(body)["stdout"] == "ok"


# ── streaming (SSE) ──────────────────────────────────────────────────────────


def test_sse_framing():
    mod = _load()
    assert (
        mod._sse("chunk", {"line": "hi"}) == b'event: chunk\ndata: {"line": "hi"}\n\n'
    )


def test_stream_endpoint_requires_token(server):
    _, port = server
    status, _ = _call(
        port,
        "/api/run/stream",
        method="POST",
        payload={"worker": "opencode", "brief": "x"},
    )
    assert status == 403


def test_stream_endpoint_streams_output(server, monkeypatch):
    mod, port = server
    monkeypatch.setattr(
        mod,
        "_stream_argv",
        lambda _w, _b, _m, _f: [sys.executable, "-c", "print('hello-stream')"],
    )
    status, body = _call(
        port,
        "/api/run/stream",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",  # noqa: S106 — test fixture
        payload={"worker": "opencode", "brief": "x"},
    )
    assert status == 200
    assert "event: start" in body
    assert "hello-stream" in body  # the child's stdout reached the stream
    assert "event: done" in body
    assert '"stop": "completed"' in body


def test_stream_start_event_carries_run_id(server, monkeypatch):
    mod, port = server
    monkeypatch.setattr(
        mod, "_stream_argv", lambda _w, _b, _m, _f: [sys.executable, "-c", "print('x')"]
    )
    status, body = _call(
        port,
        "/api/run/stream",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",
        payload={"worker": "opencode", "brief": "x"},
    )
    assert status == 200
    assert '"run_id": "' in body


# ── executor mode / sandbox status ───────────────────────────────────────────


def test_executor_mode_roundtrip(tmp_path):
    mod = _load()
    assert mod.executor_mode_enabled(tmp_path) is True  # absent -> ON (fail closed)
    mod.executor_mode_set(False, tmp_path)
    assert mod.executor_mode_enabled(tmp_path) is False
    mod.executor_mode_set(True, tmp_path)
    assert mod.executor_mode_enabled(tmp_path) is True


def test_executor_mode_accepts_off_with_comment(tmp_path):
    mod = _load()
    (tmp_path / ".solocode").mkdir()
    (tmp_path / ".solocode" / "executor-mode").write_text(
        "off  # later\n", encoding="utf-8"
    )
    assert mod.executor_mode_enabled(tmp_path) is False


def test_state_reports_executor_mode_and_sandboxes(server, monkeypatch):
    mod, port = server
    monkeypatch.setattr(mod, "executor_mode_enabled", lambda root=None: False)
    status, body = _call(port, "/api/state", token="tok123")  # noqa: S106 — test fixture
    assert status == 200
    payload = json.loads(body)
    assert payload["executor_mode"] is False
    assert "opencode" in payload["sandboxes"]


def test_executor_mode_endpoint_toggles(server, monkeypatch):
    mod, port = server
    seen: dict = {}
    monkeypatch.setattr(
        mod, "executor_mode_set", lambda on, root=None: seen.update(on=on)
    )
    monkeypatch.setattr(
        mod, "executor_mode_enabled", lambda root=None: bool(seen.get("on"))
    )
    status, body = _call(
        port,
        "/api/executor-mode",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",
        payload={"on": True},
    )
    assert status == 200
    assert seen["on"] is True
    assert json.loads(body)["executor_mode"] is True


# ── stop ─────────────────────────────────────────────────────────────────────


def test_stop_run_and_stop_all(monkeypatch):
    mod = _load()
    signalled: list[int] = []
    fell_back: list[int] = []
    waited: list[int] = []

    def spy_kill_tree(pid):
        signalled.append(pid)
        return [pid]

    monkeypatch.setattr(mod.session_control, "kill_tree", spy_kill_tree)

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def kill(self):
            fell_back.append(self.pid)

        def wait(self, timeout=None):
            waited.append(self.pid)

    mod._RUNNING["a"] = FakeProc(4242)
    mod._RUNNING["b"] = FakeProc(4243)
    assert mod.stop_run("a") is True
    assert mod.stop_run("a") is False  # already gone
    assert mod.stop_all() == 1
    assert signalled == [4242, 4243]
    assert waited == [4242, 4243]
    assert fell_back == []


def test_stop_run_falls_back_to_the_direct_child(monkeypatch):
    """A tree kill that refuses must still stop the child, not raise out of stop."""

    def failing_kill_tree(pid):
        raise RuntimeError(f"cannot kill tree {pid}")

    mod = _load()
    monkeypatch.setattr(mod.session_control, "kill_tree", failing_kill_tree)
    killed: list[int] = []

    class FakeProc:
        pid = 4242

        def kill(self):
            killed.append(self.pid)

        def wait(self, timeout=None):
            return None

    mod._RUNNING["a"] = FakeProc()
    assert mod.stop_run("a") is True
    assert killed == [4242]


def test_run_task_reports_a_timeout(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "build_argv", lambda *a, **k: ["worker"])

    def fake_run_with_tree_kill(argv, **kwargs):
        raise mod.subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(
        mod.session_control, "run_with_tree_kill", fake_run_with_tree_kill
    )

    result = mod.run_task("opencode", "brief", None, {}, 30)

    assert result["returncode"] is None
    assert result["stdout"] == ""
    assert result["stderr"] == "timeout after 30s"


def test_stop_endpoint_unknown_run(server):
    _, port = server
    status, body = _call(
        port,
        "/api/stop",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",
        payload={"run_id": "nope"},
    )
    assert status == 200
    assert json.loads(body)["stopped"] == 0


# ── orchestrator agent worker ────────────────────────────────────────────────


def test_build_argv_orchestrator_adds_agent_and_session():
    mod = _load()
    assert mod.build_argv("solocode-orchestrator", "b", None, {}) == [
        sys.executable,
        "tools/opencode_delegate.py",
        "b",
        "--agent",
        "solocode-orchestrator",
    ]
    assert mod.build_argv("solocode-orchestrator", "b", "m", {"session": "ses_1"}) == [
        sys.executable,
        "tools/opencode_delegate.py",
        "b",
        "--agent",
        "solocode-orchestrator",
        "--model",
        "m",
        "--session",
        "ses_1",
    ]


def test_workers_includes_the_orchestrator_agent(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    by_id = {w["id"]: w for w in mod.workers()}
    assert by_id["solocode-orchestrator"]["ready"] is True
    assert by_id["solocode-orchestrator"]["cli"] == "opencode"


# ── control-sequence sanitizing ──────────────────────────────────────────────


def test_stream_task_sanitizes_a_chunk():
    mod = _load()
    argv = [
        sys.executable,
        "-c",
        "print(chr(27) + '[31mred' + chr(27) + '[0m')",
    ]
    events = list(mod.stream_task(argv, 30))
    lines = [data["line"] for event, data in events if event == "chunk"]
    assert lines  # the child produced output
    assert all(chr(27) not in line for line in lines)
    assert any("red" in line for line in lines)


def test_run_task_sanitizes_stdout(monkeypatch):
    mod = _load()
    monkeypatch.setattr(
        mod,
        "build_argv",
        lambda *_a, **_k: [
            sys.executable,
            "-c",
            "print(chr(27) + '[31mred' + chr(27) + '[0m')",
        ],
    )
    result = mod.run_task("opencode", "brief", None, {}, 30)
    assert result["returncode"] == 0
    assert chr(27) not in result["stdout"]
    assert "red" in result["stdout"]


# ── workbench (read-mostly view) ─────────────────────────────────────────────


def test_workbench_endpoint_requires_token_and_has_five_keys(server, monkeypatch):
    mod, port = server
    fake_session = {
        "run_id": "run-1",
        "worker": "opencode",
        "state": "running",
        "pid": 4242,
    }
    monkeypatch.setattr(mod.session_registry, "list_sessions", lambda: [fake_session])
    monkeypatch.setattr(
        mod.restore,
        "list_snapshots",
        lambda root: ["restore-20260101-000000-abcdef"],
    )
    monkeypatch.setattr(mod, "list_worktrees", lambda root=None, limit=20: [])
    monkeypatch.setattr(
        mod.gov_gate,
        "status",
        lambda root, deep=False: {
            "ok": True,
            "code": 0,
            "gate": "status",
            "summary": "tier=public executor_mode=True staged=0",
            "details": {},
        },
    )

    assert _call(port, "/api/workbench")[0] == 403

    status, body = _call(port, "/api/workbench", token="tok123")  # noqa: S106
    payload = json.loads(body)
    assert status == 200
    assert set(payload) == {
        "sessions",
        "worktrees",
        "snapshots",
        "gov_status",
        "changes",
        "handoff",
    }
    assert payload["sessions"] == [fake_session]
    assert payload["worktrees"] == []
    assert payload["snapshots"] == ["restore-20260101-000000-abcdef"]
    assert payload["gov_status"]["summary"].startswith("tier=")
    assert set(payload["changes"]) == {"status", "diffstat"}


def test_the_workbench_page_renders_a_worktrees_panel(server):
    """There is no DOM in CI, so the page is checked structurally; the panel
    exists, the head is truncated, and no HTML sink is present.
    """
    _, port = server
    status, body = _call(port, "/")

    assert status == 200
    assert 'id="work-worktrees"' in body
    assert "(không có worktree)" in body
    assert "slice(0, 8)" in body
    assert "innerHTML" not in body


def test_interrupt_rejects_bad_run_ids_and_forwards_a_good_one(server, monkeypatch):
    mod, port = server
    seen: list[str] = []

    def fake_interrupt(run_id, **_kwargs):
        seen.append(run_id)
        return {"run_id": run_id, "killed": True}

    monkeypatch.setattr(mod.session_control, "interrupt", fake_interrupt)

    for bad in ("", "run 1", "run/1"):
        status, _ = _call(
            port,
            "/api/sessions/interrupt",
            token="tok123",  # noqa: S106 — test fixture
            method="POST",
            payload={"run_id": bad},
        )
        assert status == 400
    assert seen == []

    status, body = _call(
        port,
        "/api/sessions/interrupt",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",
        payload={"run_id": "run-1"},
    )
    assert status == 200
    assert json.loads(body)["killed"] is True
    assert seen == ["run-1"]


def test_restore_plan_validates_the_run_id(server, monkeypatch):
    mod, port = server
    monkeypatch.setattr(mod.restore, "load", lambda root, run_id: {"run_id": run_id})
    monkeypatch.setattr(
        mod.restore,
        "plan",
        lambda root, snapshot: {
            "restore": ["a.py"],
            "create": ["b.py"],
            "delete": [],
            "unchanged": ["c.py", "d.py"],
        },
    )

    for bad in ("abc", "../restore-20260101-000000-abcdef"):
        status, _ = _call(
            port,
            "/api/restore/plan",
            token="tok123",  # noqa: S106 — test fixture
            method="POST",
            payload={"run_id": bad},
        )
        assert status == 400

    status, body = _call(
        port,
        "/api/restore/plan",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",
        payload={"run_id": "restore-20260101-000000-abcdef"},
    )
    assert status == 200
    plan = json.loads(body)
    assert {key: len(plan[key]) for key in plan} == {
        "restore": 1,
        "create": 1,
        "delete": 0,
        "unchanged": 2,
    }


def test_state_includes_the_meter(server):
    _, port = server
    status, body = _call(port, "/api/state", token="tok123")  # noqa: S106 — test fixture
    assert status == 200
    meter = json.loads(body)["meter"]
    assert isinstance(meter, dict)
    assert "runs" in meter


# ── degraded paths ───────────────────────────────────────────────────────────


def test_list_worktrees_parses_porcelain_blocks(monkeypatch):
    mod = _load()
    porcelain = (
        "worktree /a\nHEAD 111\nbranch refs/heads/main\n"
        "\n"
        "worktree /b\nHEAD 222\ndetached\n"
    )
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *_a, **_k: types.SimpleNamespace(stdout=porcelain, returncode=0),
    )

    found = mod.list_worktrees()

    assert len(found) == 2
    assert found[0]["path"] == "/a"
    assert found[0]["head"] == "111"
    assert found[0]["branch"] == "refs/heads/main"
    assert found[0]["detached"] is False
    assert found[1]["path"] == "/b"
    assert found[1]["head"] == "222"
    assert found[1]["branch"] == ""
    assert found[1]["detached"] is True
    assert mod.list_worktrees(limit=1) == [found[0]]

    def unreachable(*_a, **_k):
        raise OSError("git missing")

    monkeypatch.setattr(mod.subprocess, "run", unreachable)
    assert mod.list_worktrees() == []


def test_workbench_payload_degrades_when_governance_fails(monkeypatch):
    mod = _load()

    def failing_status(root, deep=False):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(mod.gov_gate, "status", failing_status)
    monkeypatch.setattr(mod.session_registry, "list_sessions", lambda: [])
    monkeypatch.setattr(mod.restore, "list_snapshots", lambda root: [])
    monkeypatch.setattr(mod, "list_worktrees", lambda root=None, limit=20: [])

    payload = mod.workbench_payload()

    assert payload["gov_status"] == {"ok": False, "summary": "unavailable"}
    assert set(payload) == {
        "sessions",
        "worktrees",
        "snapshots",
        "gov_status",
        "changes",
        "handoff",
    }


def test_restore_plan_returns_404_when_the_snapshot_is_missing(server, monkeypatch):
    mod, port = server

    def missing(root, run_id):
        raise FileNotFoundError(run_id)

    monkeypatch.setattr(mod.restore, "load", missing)
    status, body = _call(
        port,
        "/api/restore/plan",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",
        payload={"run_id": "restore-20260101-000000-abcdef"},
    )
    assert status == 404
    assert "error" in json.loads(body)


def test_restore_plan_returns_400_when_the_plan_raises(server, monkeypatch):
    mod, port = server
    sentinel = {"snapshot": "restore-20260101-000000-abcdef"}

    def failing_plan(root, snapshot):
        raise ValueError("cannot plan")

    monkeypatch.setattr(mod.restore, "load", lambda root, run_id: sentinel)
    monkeypatch.setattr(mod.restore, "plan", failing_plan)
    status, _ = _call(
        port,
        "/api/restore/plan",
        token="tok123",  # noqa: S106 — test fixture
        method="POST",
        payload={"run_id": "restore-20260101-000000-abcdef"},
    )
    assert status == 400


def test_run_task_timeout_leaves_a_timeout_message(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "build_argv", lambda *_a, **_k: ["worker"])

    def timeout_run(argv, **_kwargs):
        raise mod.subprocess.TimeoutExpired(cmd="x", timeout=30)

    monkeypatch.setattr(mod.session_control, "run_with_tree_kill", timeout_run)

    result = mod.run_task("opencode", "brief", None, {}, 30)

    assert result["returncode"] is None
    assert "timeout" in result["stderr"]


def test_stream_task_reports_a_launch_failure():
    mod = _load()
    events = list(mod.stream_task(["surely-not-a-real-executable-xyz"], 30))
    failures = [data for event, data in events if event == "error"]
    assert len(failures) == 1
    assert isinstance(failures[0]["error"], str)


# ── remaining branches ───────────────────────────────────────────────────────


def test_module_load_inserts_paths(monkeypatch):
    tools = str(ROOT / "tools")
    root = str(ROOT)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in (tools, root)])
    mod = _load()
    assert tools in sys.path
    assert root in sys.path
    assert mod.DOC.exists()


def test_build_argv_opencode_with_model():
    mod = _load()
    assert mod.build_argv("opencode", "b", "m", {}) == [
        sys.executable,
        "tools/opencode_delegate.py",
        "b",
        "--model",
        "m",
    ]


def test_change_summary_returns_empty_when_git_fails(monkeypatch):
    mod = _load()

    def boom(*_a, **_k):
        raise OSError("git missing")

    monkeypatch.setattr(mod.subprocess, "run", boom)
    assert mod.change_summary() == {"status": "", "diffstat": ""}


def test_list_worktrees_handles_bare_and_pathless_blocks(monkeypatch):
    mod = _load()
    porcelain = "worktree /a\nHEAD 1\nbare\n\nHEAD 2\n"
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *_a, **_k: types.SimpleNamespace(stdout=porcelain, returncode=0),
    )
    found = mod.list_worktrees()
    assert len(found) == 1
    assert found[0]["bare"] is True


def test_stream_task_timeout_and_empty_queue_branches(monkeypatch):
    mod = _load()

    class FakeProc:
        pid = 99
        stdout = []

        def __init__(self, poll_value=0):
            self._poll_value = poll_value

        def poll(self):
            return self._poll_value

        def wait(self, timeout=None):
            return 7

    killed: list[int] = []
    monkeypatch.setattr(
        mod.session_control, "kill_tree", lambda pid: killed.append(pid)
    )
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(mod.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(mod, "change_summary", lambda: {"status": "", "diffstat": ""})

    events = list(mod.stream_task(["x"], 0))
    assert events[-1][1]["stop"] == "timeout"
    assert events[-1][1]["exit"] is None
    assert killed == [99]

    class _Queue:
        def __init__(self, limit=1):
            self.calls = 0
            self.limit = limit

        def put(self, _item):
            return None

        def get(self, timeout=None):
            self.calls += 1
            if self.calls <= self.limit:
                raise mod.queue.Empty()
            return None

        def empty(self):
            return True

    # Child still running on queue.Empty: continue and wait for output.
    monkeypatch.setattr(mod.queue, "Queue", lambda: _Queue(limit=1))
    monkeypatch.setattr(
        mod.subprocess, "Popen", lambda *a, **k: FakeProc(poll_value=None)
    )
    monkeypatch.setattr(mod.time, "monotonic", lambda: 0.0)
    events = list(mod.stream_task(["x"], 10))
    assert events[-1][1]["exit"] == 7

    # Child already exited with an empty queue: stop waiting.
    monkeypatch.setattr(mod.queue, "Queue", lambda: _Queue(limit=99))
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: FakeProc(poll_value=0))
    events = list(mod.stream_task(["x"], 10))
    assert events[-1][1]["exit"] == 7


def test_stream_swallows_broken_pipe(monkeypatch):
    mod = _load()

    class _Writer:
        def write(self, _data):
            raise BrokenPipeError("gone")

        def flush(self):
            pass

    class _FakeHandler:
        wfile = _Writer()

        def send_response(self, *_a):
            pass

        def send_header(self, *_a):
            pass

        def end_headers(self):
            pass

    monkeypatch.setattr(mod, "_stream_argv", lambda *a: ["x"])
    monkeypatch.setattr(mod, "stream_task", lambda *a, **k: [("start", {})])
    mod.Handler._stream(_FakeHandler(), "opencode", "b", None, {}, 10)


def test_unknown_routes_and_bad_body(server, capsys):
    _, port = server
    assert _call(port, "/nope")[0] == 404
    assert _call(port, "/api/nope", method="POST")[0] == 404
    status, body = _call(port, "/api/stop", token="tok123", method="POST")  # noqa: S106 - test-only literal token for the local server
    assert status == 400
    assert "bad body size" in body

    headers = {"X-Token": "tok123", "Content-Type": "application/json"}
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/stop",
        data=b"not json",
        headers=headers,
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=5)  # noqa: S310 — fixed 127.0.0.1 URL
        status = 200
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read().decode()
    assert status == 400
    assert "invalid JSON" in body


def test_stop_all_endpoint(server):
    _, port = server
    status, body = _call(
        port,
        "/api/stop",
        token="tok123",  # noqa: S106 - test-only literal token for the local server
        method="POST",
        payload={"all": True},
    )
    assert status == 200
    assert "stopped" in json.loads(body)


def test_main_print_token_and_serving(monkeypatch, capsys):
    mod = _load()
    assert mod.main(["--print-token"]) == 0
    assert capsys.readouterr().out.strip()

    closed: list[bool] = []

    class _FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            closed.append(True)

    monkeypatch.setattr(mod, "build_server", lambda *a, **k: _FakeServer())
    opened: list[str] = []
    monkeypatch.setitem(
        sys.modules, "webbrowser", types.SimpleNamespace(open=opened.append)
    )

    assert mod.main(["--host", "127.0.0.1", "--port", "0", "--open"]) == 0
    out = capsys.readouterr().out
    assert "JEV worker console:" in out
    assert "stopped" in out
    assert opened
    assert closed == [True]


def test_gemini_safe_flags_and_allow_dir_validation(tmp_path):
    mod = _load()
    (tmp_path / "src" / "app").mkdir(parents=True)

    argv = mod.build_argv(
        "gemini",
        "check module",
        "gemini-helium-medium",
        {
            "sandbox": True,
            "effort": "high",
            "fail_on_answer_secrets": True,
            "worktree": True,
            "record_receipt": True,
            "auto_approve": True,
            "allow_dir": "src/app",
        },
        root=tmp_path,
    )
    assert argv == [
        sys.executable,
        "tools/antigravity_delegate.py",
        "check module",
        "--model",
        "gemini-helium-medium",
        "--sandbox",
        "--effort",
        "high",
        "--fail-on-answer-secrets",
        "--worktree",
        "--record-receipt",
        "--auto-approve",
        "--allow-dir",
        "src/app",
    ]

    for bad_flags in (
        {"auto_approve": True},
        {"allow_dir": "src/app"},
        {"auto_approve": True, "allow_tools": True, "allow_dir": "src/app"},
        {"auto_approve": True, "allow_dir": "."},
        {"auto_approve": True, "allow_dir": "../outside"},
        {"auto_approve": True, "allow_dir": "C:/tmp"},
        {"auto_approve": True, "allow_dir": "src/*"},
        {"auto_approve": True, "allow_dir": "src/missing"},
        {"effort": "ultra"},
    ):
        with pytest.raises(ValueError):
            mod.validate_run(
                "gemini",
                "brief",
                "gemini-helium-medium",
                set(),
                flags=bad_flags,
                root=tmp_path,
            )


def test_list_handoff_and_workbench_payload(tmp_path):
    mod = _load()
    assert mod.list_handoff(tmp_path) == {"items": [], "pending": 0, "completed": 0}

    handoff = tmp_path / ".gemini" / "antigravity" / "handoff"
    (handoff / "inbox").mkdir(parents=True)
    (handoff / "outbox").mkdir(parents=True)
    (handoff / "inbox" / ".gitkeep").write_text("", encoding="utf-8")
    (handoff / "inbox" / "task-a-plan.md").write_text("# A\n", encoding="utf-8")
    (handoff / "inbox" / "task-b-plan.md").write_text("# B\n", encoding="utf-8")
    (handoff / "outbox" / "task-a-report.md").write_text(
        "# Report A\n", encoding="utf-8"
    )

    summary = mod.list_handoff(tmp_path)
    assert summary["pending"] == 1
    assert summary["completed"] == 1
    assert [(i["slug"], i["status"]) for i in summary["items"]] == [
        ("task-a", "completed"),
        ("task-b", "pending"),
    ]
    payload = mod.workbench_payload(tmp_path)
    assert payload["handoff"] == summary


def test_antigravity_probe_endpoint_auth_and_response(server, monkeypatch):
    mod, port = server
    status_403, _ = _call(port, "/api/antigravity/probe", token="wrong")  # noqa: S106
    assert status_403 == 403

    monkeypatch.setattr(mod.antigravity_delegate, "find_agy_binary", lambda: "agy.exe")
    monkeypatch.setattr(
        mod.antigravity_probe,
        "build_report",
        lambda binary: {
            "binary": binary,
            "found": True,
            "default_model": "gemini-helium-medium",
            "missing_models": [],
        },
    )
    status_200, body = _call(port, "/api/antigravity/probe", token="tok123")  # noqa: S106
    assert status_200 == 200
    data = json.loads(body)
    assert data["found"] is True
    assert data["default_model"] == "gemini-helium-medium"
