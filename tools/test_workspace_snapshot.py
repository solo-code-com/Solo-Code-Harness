#!/usr/bin/env python3
"""Unit tests for the workspace snapshot helpers shared by the wrappers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import workspace_snapshot  # noqa: E402


def test_changed_workspace_paths_detects_create_modify_and_delete():
    before = {"a.py": "one", "gone.py": "old"}
    after = {"a.py": "two", "new.py": "new"}

    assert workspace_snapshot.changed_workspace_paths(before, after) == [
        "a.py",
        "gone.py",
        "new.py",
    ]


def test_changed_workspace_paths_is_empty_for_identical_snapshots():
    before = {"a.py": "one"}

    assert workspace_snapshot.changed_workspace_paths(before, dict(before)) == []


def test_paths_outside_directory_uses_path_boundaries():
    paths = ["src/a.py", "src2/b.py", "README.md"]

    assert workspace_snapshot.paths_outside_directory(paths, "src") == [
        "src2/b.py",
        "README.md",
    ]
    assert workspace_snapshot.paths_outside_directory(paths, ".") == []


def test_paths_outside_directory_treats_the_directory_itself_as_inside():
    assert workspace_snapshot.paths_outside_directory(["src"], "src") == []


def test_snapshot_ignores_root_generated_dirs(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / ".venv" / "lib").mkdir(parents=True)
    (ws / ".pytest_temp_x").mkdir()
    (ws / "src" / "a.py").write_text("a", encoding="utf-8")
    (ws / ".venv" / "lib" / "v.py").write_text("v", encoding="utf-8")
    (ws / ".pytest_temp_x" / "t.py").write_text("t", encoding="utf-8")

    assert sorted(workspace_snapshot.snapshot_workspace(ws)) == ["src/a.py"]


def test_snapshot_ignores_root_build_and_dist_but_keeps_nested_ones(tmp_path):
    ws = tmp_path / "ws"
    (ws / "build").mkdir(parents=True)
    (ws / "dist").mkdir()
    (ws / "docs" / "build").mkdir(parents=True)
    (ws / "build" / "b.py").write_text("b", encoding="utf-8")
    (ws / "dist" / "d.js").write_text("d", encoding="utf-8")
    (ws / "docs" / "build" / "n.py").write_text("n", encoding="utf-8")

    assert sorted(workspace_snapshot.snapshot_workspace(ws)) == ["docs/build/n.py"]


def test_snapshot_keeps_workspace_under_ignored_name_in_its_path(tmp_path):
    """A workspace path containing 'build' must not prune every file."""
    ws = tmp_path / "build" / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("a", encoding="utf-8")

    before = workspace_snapshot.snapshot_workspace(ws)
    (ws / "src" / "a.py").write_text("changed", encoding="utf-8")
    after = workspace_snapshot.snapshot_workspace(ws)

    assert workspace_snapshot.changed_workspace_paths(before, after) == ["src/a.py"]


def test_snapshot_detects_change_in_nested_build_dir(tmp_path):
    """Only root-level build/dist are noise; a nested one can hold real content."""
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "docs" / "build").mkdir(parents=True)
    (ws / "docs" / "build" / "x.py").write_text("orig", encoding="utf-8")

    before = workspace_snapshot.snapshot_workspace(ws)
    (ws / "docs" / "build" / "x.py").write_text("out of scope", encoding="utf-8")
    after = workspace_snapshot.snapshot_workspace(ws)

    changed = workspace_snapshot.changed_workspace_paths(before, after)
    assert workspace_snapshot.paths_outside_directory(changed, "src") == [
        "docs/build/x.py"
    ]


def _make_junction(link: Path, target: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows directory junctions require win32")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"mklink /J failed: {proc.stderr or proc.stdout}")


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_the_win32_reparse_fallback_sees_a_junction(tmp_path):
    """3.10 and 3.11 have no Path.is_junction, so the paired checks are the only ones.

    The snapshot walker calls is_reparse_point, which prefers is_junction when
    the interpreter has it. The fallback must answer the same for a real
    junction, or those two versions walk into the link target and read content
    from outside the root.
    """
    target = tmp_path / "real"
    target.mkdir()
    (target / "secret.txt").write_text("x", encoding="utf-8")
    link = tmp_path / "junc"
    _make_junction(link, target)

    assert workspace_snapshot._is_reparse_point_win32(link) is True
    assert workspace_snapshot._is_reparse_point_win32(target) is False
    assert workspace_snapshot.is_reparse_point(link) is True
    assert workspace_snapshot.is_reparse_point(target) is False


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_is_reparse_point_uses_the_fallback_when_is_junction_is_absent(
    tmp_path, monkeypatch
):
    """Removing Path.is_junction must not turn a junction back into a directory.

    This is the 3.10/3.11 path. Deleting the method is how those versions look
    to this code, and it makes the assertion meaningful on 3.12+ too, where the
    attribute normally answers first.
    """
    target = tmp_path / "real"
    target.mkdir()
    (target / "secret.txt").write_text("x", encoding="utf-8")
    link = tmp_path / "junc"
    _make_junction(link, target)
    # Delete it from every class in the MRO: 3.13 defines it on both Path and
    # PathBase, while 3.10 and 3.11 define it nowhere. Walking the MRO is the
    # only spelling that means the same thing on all four versions.
    for cls in type(link).__mro__:
        if "is_junction" in cls.__dict__:
            monkeypatch.delattr(cls, "is_junction")
    assert getattr(link, "is_junction", None) is None, "the simulation must hide it"

    assert workspace_snapshot.is_reparse_point(link) is True
    assert workspace_snapshot.is_reparse_point(target) is False
    snapshot = workspace_snapshot.snapshot_workspace(tmp_path)
    assert "junc" in snapshot
    assert not any(str(Path("junc") / "secret.txt") == key for key in snapshot)


@pytest.mark.skipif(sys.platform != "win32", reason="the Win32 probe is Windows-only")
def test_the_win32_reparse_probe_answers_false_when_it_cannot_query(monkeypatch):
    """An unreadable attribute must read as "not a link", never as a crash.

    The probe runs inside every snapshot walk, so an OSError there would abort a
    whole delegation. The walker treats a missing answer as an ordinary
    directory, and an inaccessible path is reached again by the caller that
    owns it.
    """
    import ctypes

    class BrokenKernel32:
        def __getattr__(self, name):
            raise AttributeError(name)

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: BrokenKernel32())
    assert workspace_snapshot._is_reparse_point_win32(Path("anything")) is False


@pytest.mark.skipif(sys.platform != "win32", reason="the Win32 probe is Windows-only")
def test_the_win32_reparse_probe_answers_false_for_a_missing_path(tmp_path):
    """GetFileAttributesW returns INVALID_FILE_ATTRIBUTES for a path that is gone."""
    assert (
        workspace_snapshot._is_reparse_point_win32(tmp_path / "never-existed") is False
    )


def test_snapshot_reports_a_deleted_file(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("a", encoding="utf-8")

    before = workspace_snapshot.snapshot_workspace(ws)
    (ws / "src" / "a.py").unlink()
    after = workspace_snapshot.snapshot_workspace(ws)

    assert workspace_snapshot.changed_workspace_paths(before, after) == ["src/a.py"]


def test_snapshot_records_junction_as_link_marker_without_descending(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "inside.txt").write_text("inside", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside-secret", encoding="utf-8")

    junc = ws / "ext"
    _make_junction(junc, outside)

    snap = workspace_snapshot.snapshot_workspace(ws)
    assert "inside.txt" in snap
    assert "ext" in snap
    assert snap["ext"].startswith("link:")
    assert not any(key.startswith("ext/") for key in snap)


def test_is_snapshot_ignored_rejects_an_empty_relative_path():
    """A path with no parts is the root itself, which is never generated noise."""
    assert workspace_snapshot.is_snapshot_ignored(Path()) is False


def test_is_reparse_point_detects_a_symlink(tmp_path, monkeypatch):
    entry = tmp_path / "entry.txt"
    entry.write_text("x", encoding="utf-8")

    monkeypatch.setattr(Path, "is_symlink", lambda self: self == entry)

    assert workspace_snapshot.is_reparse_point(entry) is True


def test_read_reparse_target_falls_back_when_unreadable(tmp_path, monkeypatch):
    entry = tmp_path / "entry.txt"
    entry.write_text("x", encoding="utf-8")

    def _raise_oserror(*args, **kwargs):
        raise OSError("unreadable link")

    monkeypatch.setattr(workspace_snapshot.os, "readlink", _raise_oserror)

    assert workspace_snapshot.read_reparse_target(entry) == "<reparse>"


def test_snapshot_skips_an_ignored_file(tmp_path):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "node_modules").write_text("not a dir", encoding="utf-8")
    (ws / "sub" / "a.txt").write_text("a", encoding="utf-8")

    snap = workspace_snapshot.snapshot_workspace(ws)

    assert not any("node_modules" in key for key in snap)
    assert "sub/a.txt" in snap


def test_snapshot_marks_a_file_reparse_point(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "link.txt").write_text("x", encoding="utf-8")

    real_is_reparse_point = workspace_snapshot.is_reparse_point

    def _is_reparse_point(path):
        if path.name == "link.txt":
            return True
        return real_is_reparse_point(path)

    monkeypatch.setattr(workspace_snapshot, "is_reparse_point", _is_reparse_point)

    snap = workspace_snapshot.snapshot_workspace(ws)

    assert snap["sub/link.txt"].startswith("link:")


def test_snapshot_skips_a_file_that_cannot_be_read(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "a.txt").write_text("a", encoding="utf-8")
    (ws / "sub" / "b.txt").write_text("b", encoding="utf-8")

    real_read_bytes = Path.read_bytes

    def _read_bytes(self):
        if self.name == "a.txt":
            raise OSError("unreadable")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _read_bytes)

    snap = workspace_snapshot.snapshot_workspace(ws)

    assert "sub/a.txt" not in snap
    assert "sub/b.txt" in snap


def test_paths_outside_directory_normalises_dotdot():
    """`allowed/../outside.py` starts with the prefix but is outside the fence."""
    paths = ["allowed/../../outside.py", "allowed/ok.py"]
    assert workspace_snapshot.paths_outside_directory(paths, "allowed") == [
        "allowed/../../outside.py"
    ]


def test_paths_outside_directory_accepts_nested_paths():
    assert (
        workspace_snapshot.paths_outside_directory(["allowed/sub/a.py"], "allowed")
        == []
    )


def test_paths_outside_directory_normalised_inside_is_not_outside():
    """A path that normalises back inside the fence is inside it."""
    assert (
        workspace_snapshot.paths_outside_directory(["allowed/sub/../ok.py"], "allowed")
        == []
    )


def test_paths_outside_directory_returns_each_path_once():
    """A duplicate report must not repeat the same path."""
    paths = ["outside.py", "outside.py"]
    assert workspace_snapshot.paths_outside_directory(paths, "allowed") == [
        "outside.py"
    ]


def test_paths_outside_directory_keeps_the_directory_itself_inside():
    assert workspace_snapshot.paths_outside_directory(["allowed"], "allowed") == []


def test_a_plain_directory_is_not_a_reparse_point_off_windows(tmp_path, monkeypatch):
    """On a POSIX host a plain directory answers False without any Win32 call.

    Covering this branch needs the platform changed on purpose: the machine that
    measures it runs Windows, where the Win32 probe answers instead.
    """
    plain = tmp_path / "plain"
    plain.mkdir()
    saved = {
        cls: cls.__dict__["is_junction"]
        for cls in type(plain).__mro__
        if "is_junction" in cls.__dict__
    }
    for cls in saved:
        monkeypatch.delattr(cls, "is_junction")
    monkeypatch.setattr(workspace_snapshot.sys, "platform", "linux")
    monkeypatch.setattr(
        workspace_snapshot,
        "_is_reparse_point_win32",
        lambda _p: pytest.fail("the Win32 probe must not run off Windows"),
    )
    assert workspace_snapshot.is_reparse_point(plain) is False


@pytest.mark.skipif(sys.platform != "win32", reason="reparse tags are Windows-only")
def test_a_windows_app_exec_link_is_not_treated_as_a_link():
    """The reparse attribute alone is too wide: an AppExecLink is an ordinary file.

    A WindowsApps app-exec-link (python.exe under %LOCALAPPDATA%) carries
    FILE_ATTRIBUTE_REPARSE_POINT with tag 0x8000001B. Answering True for it would
    store a link marker instead of a content hash, so a real change to that file
    would never appear in the snapshot. A blind review found this after the first
    version of the fallback checked the attribute only.
    """
    candidate = (
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Microsoft"
        / "WindowsApps"
        / "python.exe"
    )
    if not candidate.exists():
        pytest.skip("no WindowsApps app-exec-link on this machine")
    assert workspace_snapshot._is_reparse_point_win32(candidate) is False
    assert workspace_snapshot.is_reparse_point(candidate) is False


@pytest.mark.skipif(sys.platform != "win32", reason="reparse tags are Windows-only")
def test_a_junction_carries_the_mount_point_tag(tmp_path):
    """The positive case for the tag check, so narrowing it cannot go silent."""
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "junc"
    _make_junction(link, target)
    assert (
        os.lstat(link).st_reparse_tag == workspace_snapshot.IO_REPARSE_TAG_MOUNT_POINT
    )
    assert os.lstat(target).st_reparse_tag == 0
