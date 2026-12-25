#!/usr/bin/env python3
"""Tests for tools/win_sandbox.py — Windows ACL restricted-token confinement.

The pure layer (path identity, argv parsing, SID derivation, quoting) runs on
every platform. The confinement layer is exercised for real on Windows: the
availability probe, SID comparison, ACL grant/revoke idempotency, a confined
spawn, and the runner boundary (writes inside allowed, outside denied).
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "win_sandbox.py"
# The runner's own failure exit: the child never ran, so a denial that carries
# this code proves nothing about enforcement.
RUNNER_FAILURE_EXIT = 127

WIN_ONLY = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows ACL restricted tokens are Windows-only"
)


def _load():
    spec = importlib.util.spec_from_file_location("win_sandbox_under_test", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@contextmanager
def _normal_acl_dir():
    """A temp root with a normal inheritable ACL.

    PyTest's numbered basetemp (``.pytest_temp``) carries a PROTECTED DACL that
    names only Owner Rights/System/Administrators, and ``tempfile.mkdtemp``
    applies the same protected DACL. Under a WRITE_RESTRICTED token the owner
    then has no explicit write ACE on any child, so confinement fails there for
    a reason unrelated to this module. A plain ``mkdir`` under ``%TEMP%``
    inherits the usual caller-owned ACL a real workspace has.
    """
    root = (
        Path(tempfile.gettempdir())
        / f"win-sandbox-test-{os.getpid()}-{uuid.uuid4().hex}"
    )
    root.mkdir()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run_cli(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *argv],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _has_capability_ace(path: Path) -> bool:
    """Read the directory's DACL and ask whether its capability ACE sits on it."""
    mod = _load()
    k32, adv = mod._api()
    sid = mod._parse_sid(adv, mod.workspace_write_sid(str(path)))
    try:
        old_acl, descriptor = mod._read_current_dacl(k32, adv, str(path))
        try:
            return bool(old_acl) and mod._has_exact_grant(old_acl, sid)
        finally:
            if descriptor:
                k32.LocalFree(ctypes.c_void_p(descriptor))
    finally:
        k32.LocalFree(ctypes.c_void_p(sid))


# ── pure: path identity and boundaries ───────────────────────────────────────


def test_canonical_path_is_absolute(tmp_path):
    mod = _load()
    assert Path(mod.canonical_path(str(tmp_path))).is_absolute()


def test_contains_directory_identity_child_and_sibling(tmp_path):
    mod = _load()
    root = tmp_path / "root"
    child = root / "child"
    sibling = tmp_path / "sibling"
    child.mkdir(parents=True)
    sibling.mkdir()
    assert mod.contains_directory(str(root), str(root)) is True
    assert mod.contains_directory(str(root), str(child)) is True
    assert mod.contains_directory(str(child), str(root)) is False
    assert mod.contains_directory(str(root), str(sibling)) is False


@WIN_ONLY
def test_contains_directory_across_drives_is_disjoint():
    """F: workspace + C: %TEMP% is the normal layout; relpath raises there."""
    mod = _load()
    assert mod.contains_directory("C:\\ws", "F:\\ws") is False
    assert mod.contains_directory("F:\\ws", "C:\\Temp\\t") is False
    assert mod.contains_directory("C:\\ws", "C:\\ws\\child") is True


def test_workspace_write_sid_is_deterministic_and_distinct(tmp_path):
    mod = _load()
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    assert mod.workspace_write_sid(a) == mod.workspace_write_sid(a)
    assert mod.workspace_write_sid(a) != mod.workspace_write_sid(b)
    assert mod.workspace_write_sid(a).startswith("S-1-4-")
    assert not mod.workspace_write_sid(a).endswith("-1")


def test_temp_write_sid_is_domain_separated(tmp_path):
    mod = _load()
    root = str(tmp_path)
    assert mod.temp_write_sid(root) != mod.workspace_write_sid(root)
    assert mod.temp_write_sid(root).endswith("-1")
    assert (
        mod.temp_write_sid(root).count("-")
        == mod.workspace_write_sid(root).count("-") + 1
    )


def test_assert_temp_root_outside_workspace(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    inside = ws / "tmp"
    inside.mkdir(parents=True)
    with pytest.raises(ValueError):
        mod.assert_temp_root_outside_workspace(str(ws), str(inside))
    mod.assert_temp_root_outside_workspace(str(ws), str(tmp_path / "outside"))


def test_assert_private_temp_disjoint(tmp_path):
    mod = _load()
    writable = tmp_path / "writable"
    nested = writable / "temp"
    nested.mkdir(parents=True)
    with pytest.raises(ValueError):
        mod.assert_private_temp_disjoint([str(writable)], str(nested))
    with pytest.raises(ValueError):
        mod.assert_private_temp_disjoint([str(nested)], str(writable))
    assert (
        mod.assert_private_temp_disjoint([str(writable)], str(tmp_path / "other"))
        is None
    )


# ── pure: command-line quoting ───────────────────────────────────────────────


def test_windows_command_line_quoting():
    mod = _load()
    assert mod.windows_command_line([]) == ""
    assert mod.windows_command_line(["plain"]) == "plain"
    assert mod.windows_command_line([""]) == '""'
    assert mod.windows_command_line(["a b"]) == '"a b"'
    assert mod.windows_command_line(["a b", 'c"d']) == '"a b" "c\\"d"'


def test_confined_argv_prefixes_the_runner():
    mod = _load()
    argv = mod.confined_argv(
        ["program", "arg"], "C:/ws", "C:/tmp", also_write=["C:/state"]
    )
    assert argv[:3] == [sys.executable, str(SCRIPT), "run"]
    assert argv[argv.index("--workspace") + 1] == "C:/ws"
    assert argv[argv.index("--temp") + 1] == "C:/tmp"
    assert argv[argv.index("--also-write") + 1] == "C:/state"
    assert argv[argv.index("--mode") + 1] == "workspace-write"
    assert argv[argv.index("--") + 1 :] == ["program", "arg"]


def test_confined_argv_read_only_carries_no_extra_root():
    mod = _load()
    argv = mod.confined_argv(["x"], "w", "t", mode="read-only")
    assert argv[argv.index("--mode") + 1] == "read-only"
    assert "--also-write" not in argv


# ── pure: runner argv contract ───────────────────────────────────────────────


def test_parse_runner_argv_accepts_the_contract():
    mod = _load()
    parsed = mod.parse_runner_argv(
        [
            "--workspace",
            "w",
            "--temp",
            "t",
            "--mode",
            "read-only",
            "--",
            "cmd",
            "/c",
            "x",
        ]
    )
    assert parsed.workspace == "w"
    assert parsed.temp == "t"
    assert parsed.mode == "read-only"
    assert parsed.argv == ["cmd", "/c", "x"]
    assert parsed.seam_managed is False
    assert parsed.also_write == []


def test_parse_runner_argv_collects_every_also_write():
    mod = _load()
    parsed = mod.parse_runner_argv(
        [
            "--workspace",
            "w",
            "--temp",
            "t",
            "--mode",
            "workspace-write",
            "--also-write",
            "a",
            "--also-write",
            "b",
            "--",
            "cmd",
        ]
    )
    assert parsed.also_write == ["a", "b"]


def test_parse_runner_argv_rejects_bad_input():
    mod = _load()
    cases = [
        ["--workspace", "w", "--temp", "t", "--mode", "nope", "--", "x"],
        ["--workspace", "w", "--temp", "t", "--", "x"],
        ["--workspace", "w", "--mode", "read-only", "--", "x"],
        ["--temp", "t", "--mode", "read-only", "--", "x"],
        ["--workspace", "w", "--temp", "t", "--mode", "read-only"],
        ["--bogus", "w", "--temp", "t", "--mode", "read-only", "--", "x"],
        ["--workspace", "--temp", "t", "--mode", "read-only", "--", "x"],
    ]
    for raw in cases:
        with pytest.raises(ValueError):
            mod.parse_runner_argv(raw)


# ── pure: sandbox construction validation ────────────────────────────────────


def test_win_sandbox_rejects_a_missing_workspace(tmp_path):
    mod = _load()
    with pytest.raises(ValueError):
        mod.WinSandbox(mode="read-only", workspace_root=str(tmp_path / "absent"))


def test_win_sandbox_workspace_write_requires_temp(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(ValueError):
        mod.WinSandbox(mode="workspace-write", workspace_root=str(ws))


def test_win_sandbox_read_only_rejects_temp(tmp_path):
    mod = _load()
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    ws.mkdir()
    tmp.mkdir()
    with pytest.raises(ValueError):
        mod.WinSandbox(mode="read-only", workspace_root=str(ws), temp_dir=str(tmp))


def test_win_sandbox_rejects_temp_inside_workspace(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    inside = ws / "tmp"
    inside.mkdir(parents=True)
    with pytest.raises(ValueError):
        mod.WinSandbox(
            mode="workspace-write", workspace_root=str(ws), temp_dir=str(inside)
        )


def test_also_write_needs_workspace_write(tmp_path):
    mod = _load()
    ws, extra = tmp_path / "ws", tmp_path / "extra"
    ws.mkdir()
    extra.mkdir()
    with pytest.raises(ValueError):
        mod.WinSandbox(
            mode="read-only", workspace_root=str(ws), also_write=[str(extra)]
        )


def test_also_write_must_be_a_directory(tmp_path):
    mod = _load()
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    ws.mkdir()
    tmp.mkdir()
    with pytest.raises(ValueError):
        mod.WinSandbox(
            mode="workspace-write",
            workspace_root=str(ws),
            temp_dir=str(tmp),
            also_write=[str(tmp_path / "absent")],
        )


def test_spawn_before_init_and_dispose_without_init(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    ws.mkdir()
    sandbox = mod.WinSandbox(mode="read-only", workspace_root=str(ws))
    with pytest.raises(RuntimeError):
        sandbox.spawn(["cmd", "/c", "echo"])
    sandbox.dispose()  # never initialized: a no-op, never a crash


# ── pure: self-test and no-arg main ──────────────────────────────────────────


def test_main_self_test_exits_zero(capsys):
    mod = _load()
    assert mod.main(["--self-test"]) == 0
    assert "self-test passed" in capsys.readouterr().out


def test_revert_without_a_scope_is_a_usage_error(capsys):
    mod = _load()
    assert mod.main(["revert"]) == 1
    assert "pass --workspace, --temp and/or --also-write" in capsys.readouterr().err


# ── Windows: availability, SID machinery, ACLs, confinement ──────────────────


@WIN_ONLY
def test_probe_reports_this_host_supports_restricted_tokens(capsys):
    mod = _load()
    result = mod.probe()
    assert result["available"] is True
    assert result["enforcement"] == "partial"
    assert mod.main(["probe"]) == 0
    assert json.loads(capsys.readouterr().out)["available"] is True
    assert mod.confinement_available() is True


@WIN_ONLY
def test_local_alloc_is_freed():
    mod = _load()
    k32, _adv = mod._api()
    memory = mod._local_alloc(k32, 16)
    assert memory
    k32.LocalFree(ctypes.c_void_p(memory))


@WIN_ONLY
def test_sid_equals_matches_and_differs():
    mod = _load()
    k32, adv = mod._api()
    first = mod._parse_sid(adv, "S-1-5-18")
    same = mod._parse_sid(adv, "S-1-5-18")
    other = mod._parse_sid(adv, "S-1-5-19")
    try:
        assert mod._sid_equals(first, same) is True
        assert mod._sid_equals(first, other) is False
    finally:
        for sid in (first, same, other):
            k32.LocalFree(ctypes.c_void_p(sid))


@WIN_ONLY
def test_create_restricted_token_requires_write_sids():
    mod = _load()
    k32, adv = mod._api()
    with pytest.raises(mod.RunnerFailure):
        mod._create_restricted_token(k32, adv, 1, 2, 3, [], "workspace-write")


@WIN_ONLY
def test_grant_write_is_idempotent_and_detected(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    ws.mkdir()
    k32, adv = mod._api()
    sid = mod._parse_sid(adv, mod.workspace_write_sid(str(ws)))
    try:
        mod.grant_write(str(ws), sid)
        old_acl, descriptor = mod._read_current_dacl(k32, adv, str(ws))
        try:
            assert mod._has_exact_grant(old_acl, sid) is True
        finally:
            k32.LocalFree(ctypes.c_void_p(descriptor))
        mod.grant_write(str(ws), sid)  # second call takes the exact-ACE skip
        assert mod.revoke_write(str(ws), sid) is True
    finally:
        k32.LocalFree(ctypes.c_void_p(sid))


@WIN_ONLY
def test_win_sandbox_read_only_init_spawn_dispose(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    ws.mkdir()
    sandbox = mod.WinSandbox(mode="read-only", workspace_root=str(ws))
    sandbox.init()
    try:
        with pytest.raises(RuntimeError):
            sandbox.init()
        result = sandbox.spawn(["cmd", "/c", "echo", "hi"])
        assert result.exit_code == 0
        assert result.pid > 0
    finally:
        sandbox.dispose()
    with pytest.raises(RuntimeError):
        sandbox.spawn(["cmd", "/c", "echo"])


@WIN_ONLY
def test_runner_read_only_runs_the_child(tmp_path):
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    ws.mkdir()
    tmp.mkdir()
    proc = _run_cli(
        "run",
        "--workspace",
        str(ws),
        "--temp",
        str(tmp),
        "--mode",
        "read-only",
        "--",
        "cmd",
        "/c",
        "echo CONFINED_OK",
    )
    assert proc.returncode == 0
    assert "CONFINED_OK" in proc.stdout


@WIN_ONLY
def test_runner_read_only_denies_a_write_inside_the_workspace():
    """Read-only's promise is deny-everywhere, measured against a writable control."""
    with _normal_acl_dir() as root:
        ws, tmp = root / "ws", root / "tmp"
        ws.mkdir()
        tmp.mkdir()

        allowed = _run_cli(
            "run",
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "workspace-write",
            "--",
            "cmd",
            "/c",
            "echo x> control.txt",
        )
        assert allowed.returncode == 0
        assert (ws / "control.txt").exists()

        denied = _run_cli(
            "run",
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "read-only",
            "--",
            "cmd",
            "/c",
            "echo x> read-only.txt",
        )
        # The child must have run and been denied. ``!= 0`` alone would also
        # accept a runner crash (exit 127), which proves no enforcement at all.
        assert denied.returncode not in (0, RUNNER_FAILURE_EXIT)
        assert "harness-acl-run:" not in denied.stderr
        assert not (ws / "read-only.txt").exists()


@WIN_ONLY
def test_runner_workspace_write_allows_inside_denies_outside():
    with _normal_acl_dir() as root:
        ws, tmp = root / "ws", root / "tmp"
        ws.mkdir()
        tmp.mkdir()
        outside = root / "outside.txt"

        inside = _run_cli(
            "run",
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "workspace-write",
            "--",
            "cmd",
            "/c",
            "echo x> inside.txt",
        )
        assert inside.returncode == 0
        assert (ws / "inside.txt").exists()

        denied = _run_cli(
            "run",
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "workspace-write",
            "--",
            "cmd",
            "/c",
            f"echo x> {outside}",
        )
        assert denied.returncode != 0
        assert not outside.exists()


@WIN_ONLY
def test_runner_reports_a_missing_workspace(tmp_path):
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    proc = _run_cli(
        "run",
        "--workspace",
        str(tmp_path / "absent"),
        "--temp",
        str(tmp),
        "--mode",
        "read-only",
        "--",
        "cmd",
        "/c",
        "echo",
    )
    assert proc.returncode == 127
    assert proc.stderr.startswith("harness-acl-run:")


# ── Windows: revert (the way back from the standing workspace ACE) ───────────


@WIN_ONLY
def test_revert_drops_the_ace_a_run_leaves_standing():
    with _normal_acl_dir() as root:
        ws, tmp = root / "ws", root / "tmp"
        ws.mkdir()
        tmp.mkdir()
        run = _run_cli(
            "run",
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "workspace-write",
            "--",
            "cmd",
            "/c",
            "echo x> inside.txt",
        )
        assert run.returncode == 0
        assert _has_capability_ace(ws) is True

        first = _run_cli("revert", "--workspace", str(ws))
        assert first.returncode == 0
        assert json.loads(first.stdout)["workspace"]["removed"] is True
        assert _has_capability_ace(ws) is False

        # Nothing left to remove is a success, not an error: revert is idempotent.
        second = _run_cli("revert", "--workspace", str(ws))
        assert second.returncode == 0
        assert json.loads(second.stdout)["workspace"]["removed"] is False


@WIN_ONLY
def test_revert_takes_the_temp_ace_off():
    with _normal_acl_dir() as root:
        tmp = root / "tmp"
        tmp.mkdir()
        mod = _load()
        k32, adv = mod._api()
        sid = mod._parse_sid(adv, mod.temp_write_sid(str(tmp)))
        try:
            mod.grant_write(str(tmp), sid)
        finally:
            k32.LocalFree(ctypes.c_void_p(sid))

        first = _run_cli("revert", "--temp", str(tmp))
        assert first.returncode == 0
        assert json.loads(first.stdout)["temp"]["removed"] is True
        second = _run_cli("revert", "--temp", str(tmp))
        assert json.loads(second.stdout)["temp"]["removed"] is False


@WIN_ONLY
def test_revert_reports_a_missing_directory(tmp_path):
    proc = _run_cli("revert", "--workspace", str(tmp_path / "absent"))
    assert proc.returncode == 1
    assert proc.stderr.startswith("win_sandbox revert:")


@WIN_ONLY
def test_also_write_opens_one_extra_root_then_revokes_it():
    """A worker's state dir needs a grant; unlike the workspace, it is temporary."""
    with _normal_acl_dir() as root:
        ws, tmp, state = root / "ws", root / "tmp", root / "state"
        for path in (ws, tmp, state):
            path.mkdir()
        target = state / "ok.txt"

        denied = _run_cli(
            "run",
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "workspace-write",
            "--",
            "cmd",
            "/c",
            f"echo x> {target}",
        )
        assert denied.returncode != 0
        assert not target.exists()

        allowed = _run_cli(
            "run",
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--also-write",
            str(state),
            "--mode",
            "workspace-write",
            "--",
            "cmd",
            "/c",
            f"echo x> {target}",
        )
        assert allowed.returncode == 0
        assert target.exists()

        # Disposed with the run, so the caller's own directory gets its DACL back.
        assert _has_capability_ace(state) is False


# The CLI tests above drive the real seam, but they run in a child process, so
# coverage cannot see the functions they exercise. These call the same ones
# in-process — same assertions, visible to the ratchet.


@WIN_ONLY
def test_revoke_grant_reports_presence_then_absence(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    ws.mkdir()
    sid_string = mod.workspace_write_sid(str(ws))
    k32, adv = mod._api()
    sid = mod._parse_sid(adv, sid_string)
    try:
        mod.grant_write(str(ws), sid)
    finally:
        k32.LocalFree(ctypes.c_void_p(sid))

    assert mod.revoke_grant(str(ws), sid_string) is True
    assert mod.revoke_grant(str(ws), sid_string) is False
    assert _has_capability_ace(ws) is False


@WIN_ONLY
def test_revert_in_process_reports_an_absent_grant(tmp_path, capsys):
    mod = _load()
    ws = tmp_path / "ws"
    ws.mkdir()
    assert mod._revert(str(ws), None) == 0
    assert json.loads(capsys.readouterr().out)["workspace"]["removed"] is False

    # A missing directory is a refused scope, not a traceback.
    assert mod._revert(str(tmp_path / "absent"), None) == 1
    assert capsys.readouterr().err.startswith("win_sandbox revert:")


@WIN_ONLY
def test_sandbox_grants_and_revokes_an_extra_root_in_process(tmp_path):
    """The extra-root grant lifecycle, called directly so coverage can see it."""
    mod = _load()
    ws, tmp, state = tmp_path / "ws", tmp_path / "tmp", tmp_path / "state"
    for path in (ws, tmp, state):
        path.mkdir()
    sandbox = mod.WinSandbox(
        mode="workspace-write",
        workspace_root=str(ws),
        temp_dir=str(tmp),
        also_write=[str(state)],
    )
    sandbox.init()
    try:
        assert _has_capability_ace(state) is True
    finally:
        sandbox.dispose()
    assert _has_capability_ace(state) is False


@WIN_ONLY
def test_revert_in_process_reports_an_extra_root(tmp_path, capsys):
    mod = _load()
    state = tmp_path / "state"
    state.mkdir()
    sid_string = mod.workspace_write_sid(str(state))
    k32, adv = mod._api()
    sid = mod._parse_sid(adv, sid_string)
    try:
        mod.grant_write(str(state), sid)
    finally:
        k32.LocalFree(ctypes.c_void_p(sid))

    assert mod._revert(None, None, [str(state)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report[str(state)]["removed"] is True


# ── branch coverage for Win32 failure paths (fakes, no host mutation) ────────


@contextmanager
def _no_lock(path):
    yield


def test_win32_error_carries_api_code_and_detail():
    mod = _load()
    err = mod.Win32Error("LocalAlloc", 5, "detail")
    assert (err.api, err.code, err.detail) == ("LocalAlloc", 5, "detail")
    assert str(err) == "LocalAlloc failed (Win32 5): detail"


def test_quote_arg_handles_backslashes_and_quotes():
    mod = _load()
    assert mod._quote_arg("a\\ b") == '"a\\ b"'
    assert mod._quote_arg("a \\") == '"a \\\\"'
    assert mod._quote_arg('a\\"b') == '"a\\\\\\"b"'


def test_parse_runner_argv_missing_value_after_flag():
    mod = _load()
    with pytest.raises(ValueError, match="missing value after --workspace"):
        mod.parse_runner_argv(["--workspace"])


def test_bindings_reject_non_windows(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod.sys, "platform", "linux")
    with pytest.raises(mod.RunnerFailure):
        mod._bindings()


def test_last_error_k32_returns_win32_error():
    mod = _load()
    err = mod._last_error_k32("SomeApi", "detail")
    assert isinstance(err, mod.Win32Error)
    assert err.api == "SomeApi"


def test_read_current_dacl_raises_on_nonzero_status():
    mod = _load()
    adv = types.SimpleNamespace(GetNamedSecurityInfoW=lambda *args: 5)
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._read_current_dacl(types.SimpleNamespace(), adv, "C:/x")
    assert excinfo.value.api == "GetNamedSecurityInfoW"


def _sid_address(revision=1, count=0, authority=b"\0\0\0\0\0\x01", subs=()):
    raw = (
        bytes([revision, count])
        + authority
        + b"".join(sub.to_bytes(4, "little") for sub in subs)
    )
    buffer = ctypes.create_string_buffer(raw, len(raw))
    return ctypes.addressof(buffer), buffer


def test_sid_equals_rejects_malformed_headers():
    mod = _load()
    left, _keep_left = _sid_address(count=0)
    right, _keep_right = _sid_address(revision=2, count=0)
    assert mod._sid_equals(left, right) is False

    other_count, _keep_count = _sid_address(count=1, subs=(7,))
    empty, _keep_empty = _sid_address(count=0)
    assert mod._sid_equals(other_count, empty) is False

    too_many = b"\x01\x10" + b"\0\0\0\0\0\x01" + b"\0" * (16 * 4)
    many_left = ctypes.create_string_buffer(too_many, len(too_many))
    many_right = ctypes.create_string_buffer(too_many, len(too_many))
    assert (
        mod._sid_equals(ctypes.addressof(many_left), ctypes.addressof(many_right))
        is False
    )

    authority_a, _keep_a = _sid_address(authority=b"\0\0\0\0\0\x01")
    authority_b, _keep_b = _sid_address(authority=b"\0\0\0\0\0\x02")
    assert mod._sid_equals(authority_a, authority_b) is False
    assert mod._sid_equals(*_sid_address(count=0)) is True


def _acl_buffer(raw):
    buffer = ctypes.create_string_buffer(raw, len(raw))
    return buffer, ctypes.addressof(buffer)


def test_has_exact_grant_rejects_bad_acl_and_ace_sizes():
    mod = _load()
    raw = bytearray(16)
    raw[2:4] = (4).to_bytes(2, "little")
    _buf, address = _acl_buffer(bytes(raw))
    assert mod._has_exact_grant(address, 0) is False

    raw = bytearray(16)
    raw[2:4] = (16).to_bytes(2, "little")
    raw[4:6] = (1).to_bytes(2, "little")
    raw[10:12] = (4).to_bytes(2, "little")
    _buf, address = _acl_buffer(bytes(raw))
    assert mod._has_exact_grant(address, 0) is False


class _FakeK32:
    def __init__(self, freed=None, closed=None):
        self.freed = freed if freed is not None else []
        self.closed = closed if closed is not None else []

    def LocalFree(self, ptr):  # noqa: N802 - Win32 API name
        self.freed.append(getattr(ptr, "value", ptr))

    def CloseHandle(self, ptr):  # noqa: N802 - Win32 API name
        self.closed.append(getattr(ptr, "value", ptr))


def _entry(mod):
    return mod._build_explicit_access(1, mod.GRANT_ACCESS, mod.GRANT_MASK)


def test_merge_and_apply_error_paths():
    mod = _load()
    k32 = _FakeK32()
    failed_adv = types.SimpleNamespace(
        SetEntriesInAclW=lambda *args: 5,
        SetNamedSecurityInfoW=lambda *args: 0,
    )
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._merge_and_apply(k32, failed_adv, "C:/p", _entry(mod), 1, 99, "grantWrite")
    assert excinfo.value.api == "SetEntriesInAclW"
    assert k32.freed == [99]

    null_adv = types.SimpleNamespace(
        SetEntriesInAclW=lambda *args: 0,
        SetNamedSecurityInfoW=lambda *args: 0,
    )
    with pytest.raises(mod.Win32Error, match="null new ACL"):
        mod._merge_and_apply(k32, null_adv, "C:/p", _entry(mod), 1, 77, "grantWrite")
    assert k32.freed == [99, 77]

    def set_entries(count, entry_ptr, old, out_ptr):
        out_ptr._obj.value = 1234
        return 0

    set_failed_adv = types.SimpleNamespace(
        SetEntriesInAclW=set_entries,
        SetNamedSecurityInfoW=lambda *args: 5,
    )
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._merge_and_apply(
            k32, set_failed_adv, "C:/p", _entry(mod), 1, None, "grantWrite"
        )
    assert excinfo.value.api == "SetNamedSecurityInfoW"
    assert k32.freed == [99, 77, 1234]


def test_parse_sid_error_paths():
    mod = _load()
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._parse_sid(
            types.SimpleNamespace(ConvertStringSidToSidW=lambda *args: 0), "bad"
        )
    assert excinfo.value.api == "ConvertStringSidToSidW"

    with pytest.raises(mod.Win32Error, match="null SID"):
        mod._parse_sid(
            types.SimpleNamespace(ConvertStringSidToSidW=lambda *args: 1), "bad"
        )


def test_local_alloc_failure_raises():
    mod = _load()
    k32 = types.SimpleNamespace(LocalAlloc=lambda *args: 0)
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._local_alloc(k32, 16)
    assert excinfo.value.api == "LocalAlloc"


def test_revoke_write_without_a_dacl_returns_false(monkeypatch):
    mod = _load()
    freed = []
    k32 = _FakeK32(freed=freed)
    monkeypatch.setattr(mod, "_path_lock", _no_lock)
    monkeypatch.setattr(mod, "_api", lambda: (k32, types.SimpleNamespace()))
    monkeypatch.setattr(mod, "_read_current_dacl", lambda k32, adv, path: (None, 321))

    assert mod.revoke_write("C:/p", 5) is False
    assert freed == [321]


def test_open_current_token_error_paths():
    mod = _load()
    k32 = types.SimpleNamespace(GetCurrentProcess=lambda: 111)
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._open_current_token(
            k32, types.SimpleNamespace(OpenProcessToken=lambda *args: 0)
        )
    assert excinfo.value.api == "OpenProcessToken"

    def open_without_handle(process, rights, out_ptr):
        out_ptr._obj.value = 0
        return 1

    adv = types.SimpleNamespace(OpenProcessToken=open_without_handle)
    with pytest.raises(mod.Win32Error, match="null token handle"):
        mod._open_current_token(k32, adv)


def _token_adv(
    size,
    *,
    raw=None,
    second_rc=1,
    length=0,
    copy_rc=0,
):
    def get_token(token, info_class, buf, buf_size, needed_ptr):
        if buf_size == 0:
            needed_ptr._obj.value = size
            return 0
        if raw is not None and buf is not None and second_rc != 0:
            ctypes.memmove(buf.value, raw, len(raw))
        return second_rc

    return types.SimpleNamespace(
        GetTokenInformation=get_token,
        GetLengthSid=lambda sid: length,
        CopySid=lambda length, dest, src: copy_rc,
    )


def test_find_logon_sid_error_paths():
    mod = _load()
    k32 = types.SimpleNamespace(LocalAlloc=lambda a, b: 555, LocalFree=lambda ptr: None)

    with pytest.raises(mod.Win32Error) as excinfo:
        mod._find_logon_sid(k32, _token_adv(4), 1)
    assert excinfo.value.api == "GetTokenInformation"

    with pytest.raises(mod.Win32Error) as excinfo:
        mod._find_logon_sid(k32, _token_adv(24, second_rc=0), 1)
    assert excinfo.value.api == "GetTokenInformation"

    logon_raw = struct.pack("<I4xQI4x", 1, 0x1234, mod.SE_GROUP_LOGON_ID)
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._find_logon_sid(k32, _token_adv(24, raw=logon_raw, length=0), 1)
    assert excinfo.value.api == "GetLengthSid"

    with pytest.raises(mod.Win32Error) as excinfo:
        mod._find_logon_sid(k32, _token_adv(24, raw=logon_raw, length=12, copy_rc=0), 1)
    assert excinfo.value.api == "CopySid"

    no_groups = struct.pack("<I20x", 0)
    with pytest.raises(mod.RunnerFailure, match="no logon SID"):
        mod._find_logon_sid(k32, _token_adv(24, raw=no_groups), 1)


def test_make_well_known_sid_error_paths():
    mod = _load()
    freed = []
    k32 = types.SimpleNamespace(
        LocalAlloc=lambda a, b: 777,
        LocalFree=lambda ptr: freed.append(getattr(ptr, "value", ptr)),
    )
    failed_create = types.SimpleNamespace(
        CreateWellKnownSid=lambda *args: 0, IsValidSid=lambda sid: 1
    )
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._make_well_known_sid(k32, failed_create, mod.WIN_WORLD_SID)
    assert excinfo.value.api == "CreateWellKnownSid"
    assert freed == [777]

    invalid_sid = types.SimpleNamespace(
        CreateWellKnownSid=lambda *args: 1, IsValidSid=lambda sid: 0
    )
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._make_well_known_sid(k32, invalid_sid, mod.WIN_WORLD_SID)
    assert excinfo.value.api == "IsValidSid"
    assert freed == [777, 777]


def test_create_restricted_token_error_paths():
    mod = _load()
    k32 = types.SimpleNamespace()
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._create_restricted_token(
            k32,
            types.SimpleNamespace(CreateRestrictedToken=lambda *args: 0),
            1,
            2,
            3,
            [4],
            "workspace-write",
        )
    assert excinfo.value.api == "CreateRestrictedToken"

    with pytest.raises(mod.Win32Error, match="null token handle"):
        mod._create_restricted_token(
            k32,
            types.SimpleNamespace(CreateRestrictedToken=lambda *args: 1),
            1,
            2,
            3,
            [4],
            "workspace-write",
        )


def _dacl_adv(*, size, second_rc=1, pointer=0, set_entries_rc=0, new_acl=0):
    def get_token(token, info_class, buf, buf_size, needed_ptr):
        if buf_size == 0:
            needed_ptr._obj.value = size
            return 0
        if second_rc != 0 and pointer and buf is not None:
            ctypes.memmove(buf.value, struct.pack("<Q", pointer), 8)
        return second_rc

    def set_entries(count, entry_ptr, old, out_ptr):
        if new_acl:
            out_ptr._obj.value = new_acl
        return set_entries_rc

    return types.SimpleNamespace(
        GetTokenInformation=get_token, SetEntriesInAclW=set_entries
    )


def test_set_default_dacl_grant_error_paths():
    mod = _load()
    k32 = _FakeK32()
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._set_default_dacl_grant(k32, _dacl_adv(size=0, second_rc=0), 1, 2)
    assert excinfo.value.api == "GetTokenInformation"

    with pytest.raises(mod.Win32Error) as excinfo:
        mod._set_default_dacl_grant(k32, _dacl_adv(size=24, second_rc=0), 1, 2)
    assert excinfo.value.api == "GetTokenInformation"

    with pytest.raises(mod.RunnerFailure, match="no default DACL"):
        mod._set_default_dacl_grant(
            k32, _dacl_adv(size=8, second_rc=1, pointer=0), 1, 2
        )

    with pytest.raises(mod.Win32Error) as excinfo:
        mod._set_default_dacl_grant(
            k32,
            _dacl_adv(size=8, second_rc=1, pointer=4096, set_entries_rc=5),
            1,
            2,
        )
    assert excinfo.value.api == "SetEntriesInAclW"

    with pytest.raises(mod.Win32Error, match="null merged default DACL"):
        mod._set_default_dacl_grant(
            k32,
            _dacl_adv(size=8, second_rc=1, pointer=4096, set_entries_rc=0, new_acl=0),
            1,
            2,
        )

    missing_setter = _dacl_adv(
        size=8, second_rc=1, pointer=4096, set_entries_rc=0, new_acl=888
    )
    missing_setter.SetTokenInformation = lambda *args: 0
    with pytest.raises(mod.Win32Error) as excinfo:
        mod._set_default_dacl_grant(k32, missing_setter, 1, 2)
    assert excinfo.value.api == "SetTokenInformation"
    assert 888 in k32.freed


def test_win_sandbox_rejects_missing_temp_dir(tmp_path):
    mod = _load()
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(ValueError, match="temp does not exist"):
        mod.WinSandbox(
            mode="workspace-write",
            workspace_root=str(ws),
            temp_dir=str(tmp_path / "absent"),
        )


def test_init_failure_closes_current_token(tmp_path, monkeypatch):
    mod = _load()
    closed = []
    k32 = _FakeK32(closed=closed)
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(mod, "_api", lambda: (k32, types.SimpleNamespace()))
    monkeypatch.setattr(mod, "_open_current_token", lambda k32, adv: 1234)

    def no_logon(k32, adv, token):
        raise RuntimeError("no logon")

    monkeypatch.setattr(mod, "_find_logon_sid", no_logon)
    sandbox = mod.WinSandbox(mode="read-only", workspace_root=str(ws))

    with pytest.raises(RuntimeError, match="no logon"):
        sandbox.init()

    assert closed == [1234]
    assert sandbox._token is None


def test_init_failure_closes_restricted_token(tmp_path, monkeypatch):
    mod = _load()
    closed = []
    k32 = _FakeK32(closed=closed)
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(mod, "_api", lambda: (k32, types.SimpleNamespace()))
    monkeypatch.setattr(mod, "_open_current_token", lambda k32, adv: 1234)
    monkeypatch.setattr(mod, "_find_logon_sid", lambda k32, adv, token: 11)
    monkeypatch.setattr(mod, "_make_well_known_sid", lambda k32, adv, kind: 12)
    monkeypatch.setattr(mod, "_create_restricted_token", lambda *args: 33)

    def fail_default_dacl(*args):
        raise RuntimeError("default dacl failed")

    monkeypatch.setattr(mod, "_set_default_dacl_grant", fail_default_dacl)
    sandbox = mod.WinSandbox(mode="read-only", workspace_root=str(ws))

    with pytest.raises(RuntimeError, match="default dacl failed"):
        sandbox.init()

    assert closed == [1234, 33]
    assert sandbox._token is None


def _spawn_ready(tmp_path, mod, k32, adv):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    sandbox = mod.WinSandbox(mode="read-only", workspace_root=str(ws))
    sandbox._k32 = k32
    sandbox._adv = adv
    sandbox._token = 1
    return sandbox, ws


def _create_process_ok(info_ptr):
    info = info_ptr._obj
    info.hProcess = 101
    info.hThread = 102
    info.dwProcessId = 7


def test_spawn_create_process_failure(tmp_path):
    mod = _load()
    k32 = types.SimpleNamespace(GetStdHandle=lambda which: 0)
    adv = types.SimpleNamespace(CreateProcessAsUserW=lambda *args: 0)
    sandbox, ws = _spawn_ready(tmp_path, mod, k32, adv)

    with pytest.raises(mod.Win32Error) as excinfo:
        sandbox.spawn(["cmd"], cwd=str(ws))

    assert excinfo.value.api == "CreateProcessAsUserW"


def test_spawn_create_job_failure_cleans_up(tmp_path):
    mod = _load()
    closed = []
    terminated = []
    k32 = types.SimpleNamespace(
        GetStdHandle=lambda which: 0,
        CreateJobObjectW=lambda *args: 0,
        TerminateProcess=lambda handle, code: terminated.append(code),
        CloseHandle=lambda handle: closed.append(handle),
    )

    def create_ok(*args):
        _create_process_ok(args[-1])
        return 1

    adv = types.SimpleNamespace(CreateProcessAsUserW=create_ok)
    sandbox, ws = _spawn_ready(tmp_path, mod, k32, adv)

    with pytest.raises(mod.Win32Error) as excinfo:
        sandbox.spawn(["cmd"], cwd=str(ws))

    assert excinfo.value.api == "CreateJobObjectW"
    assert terminated == [1]
    assert len(closed) == 2


def test_spawn_assign_job_and_resume_failures_clean_up(tmp_path):
    mod = _load()
    for failing in ("AssignProcessToJobObject", "ResumeThread"):
        closed = []
        k32 = types.SimpleNamespace(
            GetStdHandle=lambda which: 0,
            CreateJobObjectW=lambda *args: 55,
            SetInformationJobObject=lambda *args: 1,
            AssignProcessToJobObject=lambda *args, _failing=failing: 0
            if _failing == "AssignProcessToJobObject"
            else 1,
            ResumeThread=lambda *args, _failing=failing: mod.INFINITE
            if _failing == "ResumeThread"
            else 0,
            TerminateProcess=lambda handle, code: None,
            CloseHandle=lambda handle, _closed=closed: _closed.append(handle),
        )

        def create_ok(*args):
            _create_process_ok(args[-1])
            return 1

        adv = types.SimpleNamespace(CreateProcessAsUserW=create_ok)
        sandbox, ws = _spawn_ready(tmp_path, mod, k32, adv)

        with pytest.raises(mod.Win32Error) as excinfo:
            sandbox.spawn(["cmd"], cwd=str(ws))

        assert excinfo.value.api == failing
        # job, hThread and hProcess are each closed on the error path.
        assert len(closed) == 3


def test_create_job_set_information_failure():
    mod = _load()
    closed = []
    k32 = types.SimpleNamespace(
        CreateJobObjectW=lambda *args: 55,
        SetInformationJobObject=lambda *args: 0,
        CloseHandle=lambda handle: closed.append(handle),
    )
    job, error = mod.WinSandbox._create_job(k32, types.SimpleNamespace(dwProcessId=7))
    assert job == 0
    assert error is not None
    assert error.api == "SetInformationJobObject"
    assert closed == [55]


def test_wait_failure_paths():
    mod = _load()
    failed_wait = types.SimpleNamespace(
        WaitForSingleObject=lambda process, timeout: mod.WAIT_FAILED
    )
    with pytest.raises(mod.Win32Error) as excinfo:
        mod.WinSandbox._wait(failed_wait, 99)
    assert excinfo.value.api == "WaitForSingleObject"

    failed_code = types.SimpleNamespace(
        WaitForSingleObject=lambda process, timeout: 0,
        GetExitCodeProcess=lambda process, code_ptr: 0,
    )
    with pytest.raises(mod.Win32Error) as excinfo:
        mod.WinSandbox._wait(failed_code, 99)
    assert excinfo.value.api == "GetExitCodeProcess"


def test_probe_rejects_non_windows(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod.sys, "platform", "linux")
    assert mod.probe() == {"available": False, "reason": "not Windows"}


def test_probe_reports_failure_reason(monkeypatch):
    mod = _load()
    k32 = types.SimpleNamespace(
        CloseHandle=lambda handle: None,
        LocalFree=lambda ptr: None,
        CreateJobObjectW=lambda *args: 0,
    )
    monkeypatch.setattr(mod, "_api", lambda: (k32, types.SimpleNamespace()))
    monkeypatch.setattr(mod, "_open_current_token", lambda k32, adv: 1)
    monkeypatch.setattr(mod, "_find_logon_sid", lambda k32, adv, token: 2)
    monkeypatch.setattr(mod, "_make_well_known_sid", lambda k32, adv, kind: 3)
    monkeypatch.setattr(mod, "_create_restricted_token", lambda *args: 4)

    result = mod.probe()

    assert result["available"] is False
    assert "CreateJobObjectW" in result["reason"]


class _FakeSandbox:
    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.mode = kwargs["mode"]
        self.temp_dir = kwargs.get("temp_dir")
        self.initialized = False
        self.disposed = 0
        self.spawned = []
        self.init_error = None
        self.dispose_error = None
        _FakeSandbox.instances.append(self)

    def init(self):
        if self.init_error:
            raise self.init_error
        self.initialized = True

    def spawn(self, argv, cwd=None):
        self.spawned.append((argv, cwd, os.environ.get("TMP"), os.environ.get("TEMP")))
        return types.SimpleNamespace(exit_code=3)

    def dispose(self):
        self.disposed += 1
        if self.dispose_error:
            raise self.dispose_error


def test_run_confined_workspace_write_runs_and_restores_env(tmp_path, monkeypatch):
    mod = _load()
    _FakeSandbox.instances = []
    monkeypatch.setattr(mod, "WinSandbox", _FakeSandbox)
    ws, tmp, extra = tmp_path / "ws", tmp_path / "tmp", tmp_path / "extra"
    for path in (ws, tmp, extra):
        path.mkdir()
    monkeypatch.setenv("TMP", "C:/orig-tmp")
    monkeypatch.delenv("TEMP", raising=False)

    code = mod.run_confined(
        [
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "workspace-write",
            "--also-write",
            str(extra),
            "--",
            "cmd",
            "/c",
            "x",
        ]
    )

    assert code == 3
    sandbox = _FakeSandbox.instances[0]
    assert sandbox.mode == "workspace-write"
    assert sandbox.temp_dir == str(tmp)
    assert sandbox.kwargs["also_write"] == [str(extra)]
    assert sandbox.disposed == 1
    argv, cwd, env_tmp, env_temp = sandbox.spawned[0]
    assert argv == ["cmd", "/c", "x"]
    assert cwd == str(ws)
    assert env_tmp == str(tmp)
    assert env_temp == str(tmp)
    assert os.environ.get("TMP") == "C:/orig-tmp"
    assert os.environ.get("TEMP") is None


def test_run_confined_read_only_passes_no_temp(tmp_path, monkeypatch):
    mod = _load()
    _FakeSandbox.instances = []
    monkeypatch.setattr(mod, "WinSandbox", _FakeSandbox)
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    ws.mkdir()
    tmp.mkdir()

    code = mod.run_confined(
        [
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "read-only",
            "--",
            "cmd",
        ]
    )

    assert code == 3
    sandbox = _FakeSandbox.instances[0]
    assert sandbox.mode == "read-only"
    assert sandbox.temp_dir is None
    assert sandbox.disposed == 1


def test_run_confined_rejects_bad_argv(capsys):
    mod = _load()
    with pytest.raises(mod.RunnerFailure):
        mod.run_confined(["--bogus"])
    assert "harness-acl-run:" in capsys.readouterr().err


def test_run_confined_rejects_missing_directories(tmp_path, capsys):
    mod = _load()
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    tmp.mkdir()
    with pytest.raises(mod.RunnerFailure):
        mod.run_confined(
            [
                "--workspace",
                str(ws),
                "--temp",
                str(tmp),
                "--mode",
                "read-only",
                "--",
                "cmd",
            ]
        )
    ws.mkdir()
    with pytest.raises(mod.RunnerFailure):
        mod.run_confined(
            [
                "--workspace",
                str(ws),
                "--temp",
                str(tmp_path / "absent"),
                "--mode",
                "read-only",
                "--",
                "cmd",
            ]
        )


def test_run_confined_init_failure_disposes_uninitialized(tmp_path, monkeypatch):
    mod = _load()
    _FakeSandbox.instances = []
    monkeypatch.setattr(mod, "WinSandbox", _FakeSandbox)
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    ws.mkdir()
    tmp.mkdir()

    def boom_init(self):
        raise RuntimeError("init failed")

    monkeypatch.setattr(_FakeSandbox, "init", boom_init)

    with pytest.raises(RuntimeError, match="init failed"):
        mod.run_confined(
            [
                "--workspace",
                str(ws),
                "--temp",
                str(tmp),
                "--mode",
                "read-only",
                "--",
                "cmd",
            ]
        )

    assert _FakeSandbox.instances[0].disposed == 1


def test_run_confined_reports_dispose_error(tmp_path, monkeypatch, capsys):
    mod = _load()
    _FakeSandbox.instances = []
    monkeypatch.setattr(mod, "WinSandbox", _FakeSandbox)
    ws, tmp = tmp_path / "ws", tmp_path / "tmp"
    ws.mkdir()
    tmp.mkdir()

    def fail_dispose(self):
        self.disposed += 1
        raise OSError("cleanup boom")

    monkeypatch.setattr(_FakeSandbox, "dispose", fail_dispose)

    code = mod.run_confined(
        [
            "--workspace",
            str(ws),
            "--temp",
            str(tmp),
            "--mode",
            "read-only",
            "--",
            "cmd",
        ]
    )

    assert code == 3
    assert "harness-acl-run: cleanup: cleanup boom" in capsys.readouterr().err


def test_revert_in_process_handles_temp_scope(tmp_path, monkeypatch, capsys):
    mod = _load()
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(mod, "revoke_grant", lambda path, sid: False)

    code = mod._revert(None, str(tmp), None)

    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["temp"]["sid"] == mod.temp_write_sid(str(tmp))
    assert report["temp"]["removed"] is False


def test_main_run_builds_runner_argv(tmp_path, monkeypatch):
    mod = _load()
    seen = []
    monkeypatch.setattr(mod, "run_confined", lambda raw: seen.append(raw) or 7)

    code = mod.main(
        [
            "run",
            "--workspace",
            "w",
            "--temp",
            "t",
            "--also-write",
            "s",
            "--mode",
            "read-only",
            "--",
            "cmd",
            "/c",
            "x",
        ]
    )

    assert code == 7
    assert seen == [
        [
            "--workspace",
            "w",
            "--temp",
            "t",
            "--mode",
            "read-only",
            "--also-write",
            "s",
            "--",
            "cmd",
            "/c",
            "x",
        ]
    ]


def test_main_run_maps_runner_failure_and_unexpected_error(monkeypatch, capsys):
    mod = _load()
    argv = [
        "run",
        "--workspace",
        "w",
        "--temp",
        "t",
        "--mode",
        "read-only",
        "--",
        "cmd",
    ]

    def raise_runner(raw):
        raise mod.RunnerFailure("bad runner")

    monkeypatch.setattr(mod, "run_confined", raise_runner)
    assert mod.main(argv) == 127

    def raise_unexpected(raw):
        raise ValueError("unexpected")

    monkeypatch.setattr(mod, "run_confined", raise_unexpected)
    assert mod.main(argv) == 127
    assert "harness-acl-run: unexpected" in capsys.readouterr().err


def test_main_without_a_command_prints_help(capsys):
    mod = _load()
    assert mod.main([]) == 1
    assert "usage:" in capsys.readouterr().out.lower()
