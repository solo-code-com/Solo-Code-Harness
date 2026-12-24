#!/usr/bin/env python3
"""Unit tests for workspace capture and restore tool."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import restore  # noqa: E402


def test_capture_then_plan_is_all_unchanged(tmp_path: Path) -> None:
    """1. capture then plan is all unchanged."""
    root = tmp_path
    (root / "a.txt").write_text("alpha", encoding="utf-8")
    (root / "b.txt").write_text("beta", encoding="utf-8")

    snap = restore.capture(root, root)
    p = restore.plan(root, snap)

    assert p["unchanged"] == ["a.txt", "b.txt"]
    assert p["restore"] == []
    assert p["create"] == []
    assert p["delete"] == []


def test_edited_file_plan_and_apply_restores_bytes_and_mode(tmp_path: Path) -> None:
    """2. After a captured file is edited, plan lists it under restore and apply puts the original bytes back, mode included."""
    root = tmp_path
    f = root / "sample.txt"
    f.write_text("original bytes", encoding="utf-8")
    orig_mode = stat.S_IMODE(f.stat().st_mode)

    snap = restore.capture(root, root)

    # Edit file content
    f.write_text("corrupted content by delegated worker", encoding="utf-8")

    p = restore.plan(root, snap)
    assert p["restore"] == ["sample.txt"]

    res = restore.apply(root, snap)
    assert res["restore"] == 1
    assert f.read_text(encoding="utf-8") == "original bytes"
    assert stat.S_IMODE(f.stat().st_mode) == orig_mode


def test_new_file_delete_behavior_with_and_without_delete_new(tmp_path: Path) -> None:
    """3. A file that did not exist at capture time appears under delete, and is only removed with delete_new=True; without it the file survives."""
    root = tmp_path
    (root / "base.txt").write_text("base file", encoding="utf-8")

    snap = restore.capture(root, root)

    new_file = root / "extra_untracked.txt"
    new_file.write_text("created by worker", encoding="utf-8")

    p = restore.plan(root, snap)
    assert p["delete"] == ["extra_untracked.txt"]

    # Without delete_new: file survives
    res_keep = restore.apply(root, snap, delete_new=False)
    assert res_keep["delete"] == 0
    assert new_file.is_file()
    assert new_file.read_text(encoding="utf-8") == "created by worker"

    # With delete_new=True: file is removed
    res_del = restore.apply(root, snap, delete_new=True)
    assert res_del["delete"] == 1
    assert not new_file.exists()


def test_deleted_file_recreated_by_apply(tmp_path: Path) -> None:
    """4. A deleted file is recreated by apply."""
    root = tmp_path
    sub_dir = root / "nested"
    sub_dir.mkdir(parents=True)
    f = sub_dir / "target.txt"
    f.write_text("must be restored", encoding="utf-8")

    snap = restore.capture(root, root)

    # Delete the file
    f.unlink()

    p = restore.plan(root, snap)
    assert p["create"] == ["nested/target.txt"]

    res = restore.apply(root, snap)
    assert res["create"] == 1
    assert f.is_file()
    assert f.read_text(encoding="utf-8") == "must be restored"


def test_symlink_captured_and_restored_as_link(tmp_path: Path, monkeypatch) -> None:
    """5. A symlink is captured as a link, not as the content of its target, and restored as a link."""
    root = tmp_path
    target = root / "target.txt"
    target.write_text("target content", encoding="utf-8")
    link = root / "link.txt"

    can_symlink = True
    try:
        link.symlink_to("target.txt")
    except OSError:
        can_symlink = False

    if can_symlink:
        snap = restore.capture(root, root)
        link_entries = [e for e in snap.entries if e.path == "link.txt"]
        assert len(link_entries) == 1
        assert link_entries[0].kind == "link"
        assert link_entries[0].value == "target.txt"

        # Remove link and verify plan & apply
        link.unlink()
        p = restore.plan(root, snap)
        assert "link.txt" in p["create"]

        restore.apply(root, snap)
        assert link.is_symlink()
        assert os.readlink(link) == "target.txt"
    else:
        # Fallback environment without Windows symlink creation privilege
        symlinks_created: list[tuple[str, str]] = []
        orig_is_symlink = Path.is_symlink
        link_is_present = True
        orig_unlink = Path.unlink

        def fake_is_symlink(self):
            if self.name == "link.txt":
                return link_is_present
            return orig_is_symlink(self)

        def fake_readlink(path):
            if str(path).endswith("link.txt"):
                return "target.txt"
            return os.readlink(path)

        def fake_symlink(src, dst):
            nonlocal link_is_present
            link_is_present = True
            symlinks_created.append((src, str(dst)))

        def fake_unlink(self, missing_ok=False):
            nonlocal link_is_present
            if self.name == "link.txt":
                link_is_present = False
            return orig_unlink(self, missing_ok=missing_ok)

        link.write_text("placeholder", encoding="utf-8")
        monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        monkeypatch.setattr(Path, "unlink", fake_unlink)
        monkeypatch.setattr(os, "readlink", fake_readlink)
        monkeypatch.setattr(os, "symlink", fake_symlink)

        snap = restore.capture(root, root)
        link_entries = [e for e in snap.entries if e.path == "link.txt"]
        assert len(link_entries) == 1
        assert link_entries[0].kind == "link"
        assert link_entries[0].value == "target.txt"

        # Target content was not copied into restore files store
        store_target = root / restore.RESTORE_DIR / snap.run_id / "files" / "link.txt"
        assert not store_target.is_file()

        link.unlink()
        p = restore.plan(root, snap)
        assert "link.txt" in p["create"]

        restore.apply(root, snap)
        assert len(symlinks_created) == 1
        assert symlinks_created[0][0] == "target.txt"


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


def test_junction_capture_does_not_copy_target_and_apply_refuses_write_through(
    tmp_path: Path, capsys
) -> None:
    """A Windows junction is captured as a link without copying behind it, and apply refuses to write through one."""
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_bytes = b"outside-must-remain-byte-identical\n"
    outside_file.write_bytes(outside_bytes)

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "inside.txt").write_text("inside", encoding="utf-8")
    junc = ws / "junc"
    _make_junction(junc, outside)

    snap = restore.capture(ws, ws)
    junc_entries = [e for e in snap.entries if e.path == "junc"]
    assert len(junc_entries) == 1
    assert junc_entries[0].kind == "link"
    assert not any(e.path.startswith("junc/") for e in snap.entries)
    store_files = ws / restore.RESTORE_DIR / snap.run_id / "files"
    assert not (store_files / "junc").exists()
    assert not (store_files / "junc" / "secret.txt").exists()

    # Now capture a normal tree, then replace a directory with a junction to outside.
    ws2 = tmp_path / "ws2"
    (ws2 / "sub").mkdir(parents=True)
    (ws2 / "sub" / "secret.txt").write_bytes(b"corrupted-if-written-outside\n")
    snap2 = restore.capture(ws2, ws2)

    (ws2 / "sub" / "secret.txt").unlink()
    (ws2 / "sub").rmdir()
    _make_junction(ws2 / "sub", outside)

    counts = restore.apply(ws2, snap2)
    out = capsys.readouterr().out
    assert "[restore] refusing to write through a reparse point:" in out
    assert counts["skipped"] == 1
    assert counts["create"] == 0
    assert outside_file.read_bytes() == outside_bytes

    # Also refuse when the target path itself was a file and is now a junction.
    ws3 = tmp_path / "ws3"
    ws3.mkdir()
    (ws3 / "slot").write_bytes(b"original-file\n")
    snap3 = restore.capture(ws3, ws3)
    (ws3 / "slot").unlink()
    _make_junction(ws3 / "slot", outside)

    counts3 = restore.apply(ws3, snap3)
    out3 = capsys.readouterr().out
    assert "[restore] refusing to write through a reparse point:" in out3
    assert counts3["skipped"] == 1
    assert counts3["restore"] == 0
    assert outside_file.read_bytes() == outside_bytes


def test_ignored_directory_skipped_and_not_in_plan(tmp_path: Path) -> None:
    """6. A directory that is_snapshot_ignored says to skip, such as node_modules, is never copied and a change inside it never shows in the plan."""
    root = tmp_path
    app_file = root / "app.py"
    app_file.write_text("valid_app = True", encoding="utf-8")

    nm_dir = root / "node_modules"
    nm_dir.mkdir(parents=True)
    nm_dep = nm_dir / "dependency.js"
    nm_dep.write_text("console.log(1)", encoding="utf-8")

    snap = restore.capture(root, root)
    snap_paths = [e.path for e in snap.entries]
    assert "app.py" in snap_paths
    assert not any("node_modules" in p for p in snap_paths)

    # Mutate files inside node_modules
    nm_dep.write_text("console.log(2)", encoding="utf-8")
    (nm_dir / "untracked.js").write_text("console.log(3)", encoding="utf-8")

    p = restore.plan(root, snap)
    for category, paths in p.items():
        assert not any("node_modules" in path for path in paths), (
            f"node_modules found in {category}"
        )


def test_max_bytes_marks_partial_and_does_not_raise(tmp_path: Path) -> None:
    """7. max_bytes small enough to stop halfway marks the snapshot partial and does not raise."""
    root = tmp_path
    (root / "a.txt").write_text("A" * 40, encoding="utf-8")
    (root / "b.txt").write_text("B" * 40, encoding="utf-8")
    (root / "c.txt").write_text("C" * 40, encoding="utf-8")

    # max_bytes = 50 allows a.txt (40 bytes), but adding b.txt (40 bytes -> 80) exceeds 50
    snap = restore.capture(root, root, max_bytes=50)

    assert snap.partial is True
    assert len(snap.entries) == 1
    assert snap.entries[0].path == "a.txt"
    assert restore.LAST_PARTIAL_NOTE is not None
    assert "Stopped at" in restore.LAST_PARTIAL_NOTE


def test_prune_keeps_newest_n_and_removes_older(tmp_path: Path) -> None:
    """8. prune keeps the newest N and removes older ones."""
    root = tmp_path
    (root / "content.txt").write_text("stable", encoding="utf-8")

    run_ids: list[str] = []
    for i in range(5):
        run_id = f"restore-20261124-10000{i}-11223{i}"
        snap = restore.capture(root, root, run_id=run_id)
        run_ids.append(snap.run_id)

    all_snaps = restore.list_snapshots(root)
    assert len(all_snaps) == 5

    removed = restore.prune(root, keep=2)
    assert len(removed) == 3
    assert set(removed) == {run_ids[0], run_ids[1], run_ids[2]}

    remaining = restore.list_snapshots(root)
    assert len(remaining) == 2
    assert remaining == [run_ids[4], run_ids[3]]


def test_cli_apply_without_yes_prints_plan_and_does_not_write(
    tmp_path: Path, capsys
) -> None:
    """CLI apply without --yes prints the plan and exits 0 without writing."""
    root = tmp_path
    f = root / "config.json"
    f.write_text('{"env": "prod"}', encoding="utf-8")

    snap = restore.capture(root, root)
    f.write_text('{"env": "corrupt"}', encoding="utf-8")

    # Run apply without --yes
    code = restore.main(["apply", snap.run_id, "--root", str(root)])
    assert code == 0

    captured = capsys.readouterr()
    assert f"Plan for snapshot {snap.run_id}:" in captured.out
    assert "restore (1):" in captured.out
    assert "config.json" in captured.out

    # File was not overwritten
    assert f.read_text(encoding="utf-8") == '{"env": "corrupt"}'

    # Run apply with --yes
    code_yes = restore.main(["apply", snap.run_id, "--root", str(root), "--yes"])
    assert code_yes == 0
    assert f.read_text(encoding="utf-8") == '{"env": "prod"}'


def test_cli_subcommands(tmp_path: Path, capsys) -> None:
    """Test capture, list, show, and prune via CLI."""
    root = tmp_path
    (root / "x.txt").write_text("hello", encoding="utf-8")

    # capture CLI
    capture_code = restore.main(
        ["capture", "--directory", str(root), "--root", str(root)]
    )
    assert capture_code == 0
    captured = capsys.readouterr()
    assert "Captured snapshot restore-" in captured.out

    snapshots = restore.list_snapshots(root)
    assert len(snapshots) == 1
    run_id = snapshots[0]

    # list CLI
    list_code = restore.main(["list", "--root", str(root)])
    assert list_code == 0
    captured_list = capsys.readouterr()
    assert run_id in captured_list.out

    # show CLI
    show_code = restore.main(["show", run_id, "--root", str(root)])
    assert show_code == 0
    captured_show = capsys.readouterr()
    assert f"Run ID: {run_id}" in captured_show.out
    assert "x.txt" in captured_show.out

    # prune CLI
    prune_code = restore.main(["prune", "--root", str(root), "--keep", "0"])
    assert prune_code == 0
    captured_prune = capsys.readouterr()
    assert "Pruned 1 snapshots:" in captured_prune.out
    assert len(restore.list_snapshots(root)) == 0


def test_capture_works_inside_an_ignored_parent(tmp_path):
    """A worktree lives under .solocode, which the snapshot ignores.

    Judging the target against the repository root called every path in it
    ignored, so capture returned nothing and the run had no undo at all.
    """
    root = tmp_path
    target = root / ".solocode" / "worktrees" / "w" / "probe"
    target.mkdir(parents=True)
    (target / "a.txt").write_text("x", encoding="utf-8")

    snap = restore.capture(root, target)
    assert len(snap.entries) == 1

    (target / "a.txt").write_text("y", encoding="utf-8")
    assert len(restore.plan(root, snap)["restore"]) == 1


def _snapshot_dirs(store: Path, count: int, *, legacy: bool = False) -> list[str]:
    """Create `count` fake snapshot directories named like real run ids."""
    run_ids = [f"restore-20261124-10000{i}-11223{i}" for i in range(count)]
    for run_id in run_ids:
        directory = store / run_id
        directory.mkdir(parents=True)
        if legacy:
            (directory / "files").mkdir()
        (directory / "manifest.json").write_text("{}", encoding="utf-8")
    return run_ids


def test_enforce_retention_keeps_newest_and_removes_oldest(tmp_path, monkeypatch):
    """The oldest snapshots go first, so the newest N survive."""
    store = tmp_path / restore.RESTORE_DIR
    run_ids = _snapshot_dirs(store, 4)
    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "2")

    removed = restore._enforce_retention(store)

    assert removed == 2
    assert sorted(p.name for p in store.iterdir()) == run_ids[2:]


def test_enforce_retention_leaves_a_non_snapshot_directory_alone(tmp_path, monkeypatch):
    """Only a name matching the run-id format is a candidate."""
    store = tmp_path / restore.RESTORE_DIR
    _snapshot_dirs(store, 3)
    other = store / "not-a-snapshot"
    other.mkdir()
    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "2")

    assert restore._enforce_retention(store) == 1
    assert other.is_dir()


def test_restore_keep_limit_reads_the_env_override(monkeypatch):
    """A positive int wins; absent or unparsable falls back to the default."""
    monkeypatch.delenv("HARNESS_RESTORE_KEEP", raising=False)
    assert restore._restore_keep_limit() == restore.MAX_RESTORE_SNAPSHOTS

    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "7")
    assert restore._restore_keep_limit() == 7

    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "not-a-number")
    assert restore._restore_keep_limit() == restore.MAX_RESTORE_SNAPSHOTS


def test_enforce_retention_is_disabled_by_a_non_positive_keep(tmp_path, monkeypatch):
    """0 and negative values keep every snapshot instead of pruning all of them."""
    store = tmp_path / restore.RESTORE_DIR
    _snapshot_dirs(store, 3)
    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "0")

    assert restore._enforce_retention(store) == 0
    assert len(list(store.iterdir())) == 3


def test_enforce_retention_survives_an_unreadable_store(tmp_path, monkeypatch):
    """A missing path or a file where the store should be is not an error."""
    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "2")
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")

    assert restore._enforce_retention(tmp_path / "absent") == 0
    assert restore._enforce_retention(blocker) == 0


def test_enforce_retention_ignores_a_rmtree_failure(tmp_path, monkeypatch):
    """A snapshot that cannot be removed is skipped, not raised."""
    store = tmp_path / restore.RESTORE_DIR
    _snapshot_dirs(store, 3, legacy=True)
    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "2")

    def _locked(_path):
        raise OSError("locked")

    monkeypatch.setattr(restore.shutil, "rmtree", _locked)

    assert restore._enforce_retention(store) == 0
    assert len(list(store.iterdir())) == 3


def test_enforce_retention_ignores_a_manifest_only_removal_failure(
    tmp_path, monkeypatch
):
    """The manifest-only fast path swallows an OSError instead of raising."""
    store = tmp_path / restore.RESTORE_DIR
    _snapshot_dirs(store, 3)
    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "2")

    def _locked(_self, *args, **kwargs):
        raise OSError("locked")

    monkeypatch.setattr(Path, "rmdir", _locked)

    assert restore._enforce_retention(store) == 0
    assert len(list(store.iterdir())) == 3


def test_capture_prunes_the_oldest_snapshot_at_capture_time(tmp_path, monkeypatch):
    """The cap is enforced by capture itself, after the new manifest exists."""
    root = tmp_path
    (root / "a.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("HARNESS_RESTORE_KEEP", "2")

    for index in range(3):
        restore.capture(
            root, root, run_id=f"restore-20261124-10000{index}-11223{index}"
        )

    remaining = sorted(
        p.name for p in (root / restore.RESTORE_DIR).iterdir() if p.name != "blobs"
    )
    assert remaining == [
        "restore-20261124-100001-112231",
        "restore-20261124-100002-112232",
    ]


def _blob_files(root: Path) -> list[Path]:
    blobs = root / restore.RESTORE_DIR / "blobs"
    if not blobs.is_dir():
        return []
    return sorted(p for p in blobs.rglob("*") if p.is_file())


def test_capture_stores_content_in_a_deduped_blob_store(tmp_path: Path) -> None:
    """Identical bytes share one blob and a second capture does not rewrite it."""
    root = tmp_path
    (root / "one.txt").write_text("shared bytes", encoding="utf-8")
    (root / "two.txt").write_text("shared bytes", encoding="utf-8")

    snap = restore.capture(root, root, run_id="restore-20261124-100001-112231")
    blobs = _blob_files(root)
    assert len(blobs) == 1
    blob = blobs[0]
    sha = hashlib.sha256(b"shared bytes").hexdigest()
    assert blob.name == f"{sha}.z"
    assert blob.parent.name == sha[:2]
    assert zlib.decompress(blob.read_bytes()) == b"shared bytes"
    assert len(snap.entries) == 2

    os.utime(blob, (1_000_000, 1_000_000))
    (root / ".solocode" / "stat-cache.json").unlink(missing_ok=True)

    restore.capture(root, root, run_id="restore-20261124-100002-112232")
    assert _blob_files(root) == blobs
    assert blob.stat().st_mtime == 1_000_000
    assert not list((root / restore.RESTORE_DIR / "blobs").rglob("*.tmp"))


def test_new_snapshots_store_only_a_manifest(tmp_path: Path) -> None:
    """A new snapshot dir holds manifest.json and no copied files tree."""
    root = tmp_path
    (root / "a.txt").write_text("alpha", encoding="utf-8")

    snap = restore.capture(root, root)
    snapshot_dir = root / restore.RESTORE_DIR / snap.run_id
    assert sorted(p.name for p in snapshot_dir.iterdir()) == ["manifest.json"]
    assert not (snapshot_dir / "files").exists()
    assert _blob_files(root)


def test_legacy_snapshot_with_files_dir_still_restores(tmp_path: Path) -> None:
    """A snapshot written by the old files/ layout is preferred and restored."""
    root = tmp_path
    target = root / "legacy.txt"
    original = b"legacy bytes\n"
    target.write_bytes(original)
    mode = f"{stat.S_IMODE(target.stat().st_mode):o}"
    run_id = "restore-20261124-100000-abcdef"
    legacy_dir = root / restore.RESTORE_DIR / run_id
    (legacy_dir / "files").mkdir(parents=True)
    (legacy_dir / "files" / "legacy.txt").write_bytes(original)
    manifest = {
        "run_id": run_id,
        "root": str(root),
        "directory": str(root),
        "created": "2026-11-24T10:00:00+00:00",
        "partial": False,
        "stopped_at": None,
        "entries": [
            {
                "path": "legacy.txt",
                "kind": "file",
                "value": hashlib.sha256(original).hexdigest(),
                "size": len(original),
                "mode": mode,
            }
        ],
    }
    (legacy_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    target.write_bytes(b"tampered")
    snap = restore.load(root, run_id)
    counts = restore.apply(root, snap)

    assert counts["restore"] == 1
    assert target.read_bytes() == original
    assert f"{stat.S_IMODE(target.stat().st_mode):o}" == mode


def test_restore_is_byte_for_byte_for_binary_content(tmp_path: Path) -> None:
    """Binary bytes with NULs and CRLF come back identical."""
    root = tmp_path
    payload = bytes(range(256)) + b"\r\n\x00end"
    target = root / "blob.bin"
    target.write_bytes(payload)

    snap = restore.capture(root, root)
    target.write_bytes(b"corrupted\x00")

    restore.apply(root, snap)
    assert target.read_bytes() == payload


def test_apply_raises_when_the_blob_is_missing(tmp_path: Path) -> None:
    """A manifest-only snapshot with its blob gone raises FileNotFoundError."""
    root = tmp_path
    target = root / "a.txt"
    target.write_text("alpha", encoding="utf-8")

    snap = restore.capture(root, root)
    for blob in _blob_files(root):
        blob.unlink()
    target.write_text("changed", encoding="utf-8")

    with pytest.raises(FileNotFoundError):
        restore.apply(root, snap)


def test_capture_cache_hit_accepts_compressed_and_raw_blobs(
    tmp_path: Path, monkeypatch
) -> None:
    """A cached unchanged file skips _store_blob for a .z blob and a raw blob."""
    root = tmp_path
    (root / "a.txt").write_bytes(b"cache hit bytes")
    restore.capture(root, root, run_id="restore-20261124-100001-112231")

    calls: list[Path] = []
    original = restore._store_blob

    def _tracked(root_path: Path, source: Path) -> str:
        calls.append(source)
        return original(root_path, source)

    monkeypatch.setattr(restore, "_store_blob", _tracked)
    restore.capture(root, root, run_id="restore-20261124-100002-112232")
    assert calls == []

    blob = _blob_files(root)[0]
    assert blob.name.endswith(".z")
    sha = blob.name[:-2]
    raw = blob.with_name(sha)
    blob.rename(raw)

    restore.capture(root, root, run_id="restore-20261124-100003-112233")
    assert calls == []
    assert raw.is_file()
    assert not blob.exists()


def test_capture_stores_zlib_compressed_blob_keyed_by_original_sha(
    tmp_path: Path,
) -> None:
    """A capture stores <sha>.z keyed by the SHA-256 of the original bytes."""
    root = tmp_path
    payload = b"zlib blob payload\n"
    (root / "a.txt").write_bytes(payload)

    snap = restore.capture(root, root)
    entry = next(e for e in snap.entries if e.path == "a.txt")
    sha = hashlib.sha256(payload).hexdigest()
    assert entry.value == sha

    blobs = _blob_files(root)
    assert len(blobs) == 1
    blob = blobs[0]
    assert blob.name == f"{sha}.z"
    assert blob.parent.name == sha[:2]
    assert zlib.decompress(blob.read_bytes()) == payload


def test_round_trip_apply_restores_identical_bytes_and_mode(tmp_path: Path) -> None:
    """A compressed blob round-trips binary bytes and file mode exactly."""
    root = tmp_path
    target = root / "binary.dat"
    payload = bytes(range(256)) + b"\r\n\x00tail"
    target.write_bytes(payload)
    original_mode = stat.S_IMODE(target.stat().st_mode)

    snap = restore.capture(root, root)
    target.write_bytes(b"corrupted")
    counts = restore.apply(root, snap)

    assert counts["restore"] == 1
    assert target.read_bytes() == payload
    assert stat.S_IMODE(target.stat().st_mode) == original_mode


def test_compression_shrinks_a_compressible_payload(tmp_path: Path) -> None:
    """The stored .z blob is smaller than highly repetitive source bytes."""
    root = tmp_path
    payload = b"repeat-me-" * 2000
    (root / "repeat.txt").write_bytes(payload)

    restore.capture(root, root)
    blobs = _blob_files(root)
    assert len(blobs) == 1
    stored = blobs[0]
    assert stored.name.endswith(".z")
    assert stored.stat().st_size < len(payload)
    assert zlib.decompress(stored.read_bytes()) == payload


def test_snapshot_with_only_a_raw_blob_still_applies(tmp_path: Path) -> None:
    """A legacy raw <sha> blob with no .z sibling is still restored."""
    root = tmp_path
    target = root / "raw.txt"
    original = b"raw legacy blob bytes\n"
    target.write_bytes(original)
    mode = f"{stat.S_IMODE(target.stat().st_mode):o}"
    run_id = "restore-20261124-100000-abcdef"
    sha = hashlib.sha256(original).hexdigest()
    blob = root / restore.RESTORE_DIR / "blobs" / sha[:2] / sha
    blob.parent.mkdir(parents=True)
    blob.write_bytes(original)
    snapshot_dir = root / restore.RESTORE_DIR / run_id
    snapshot_dir.mkdir(parents=True)
    manifest = {
        "run_id": run_id,
        "root": str(root),
        "directory": str(root),
        "created": "2026-11-24T10:00:00+00:00",
        "partial": False,
        "stopped_at": None,
        "entries": [
            {
                "path": "raw.txt",
                "kind": "file",
                "value": sha,
                "size": len(original),
                "mode": mode,
            }
        ],
    }
    (snapshot_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    target.write_bytes(b"tampered")
    snap = restore.load(root, run_id)
    counts = restore.apply(root, snap)

    assert counts["restore"] == 1
    assert target.read_bytes() == original


def test_legacy_files_store_still_applies(tmp_path: Path) -> None:
    """A legacy <run_id>/files/<path> snapshot with no blob still restores."""
    root = tmp_path
    nested = root / "nested"
    nested.mkdir()
    target = nested / "legacy.txt"
    original = b"legacy files tree bytes\n"
    target.write_bytes(original)
    mode = f"{stat.S_IMODE(target.stat().st_mode):o}"
    run_id = "restore-20261124-100001-abcdef"
    legacy_dir = root / restore.RESTORE_DIR / run_id
    store_file = legacy_dir / "files" / "nested" / "legacy.txt"
    store_file.parent.mkdir(parents=True)
    store_file.write_bytes(original)
    manifest = {
        "run_id": run_id,
        "root": str(root),
        "directory": str(root),
        "created": "2026-11-24T10:00:00+00:00",
        "partial": False,
        "stopped_at": None,
        "entries": [
            {
                "path": "nested/legacy.txt",
                "kind": "file",
                "value": hashlib.sha256(original).hexdigest(),
                "size": len(original),
                "mode": mode,
            }
        ],
    }
    (legacy_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    target.write_bytes(b"tampered")
    snap = restore.load(root, run_id)
    counts = restore.apply(root, snap)

    assert counts["restore"] == 1
    assert target.read_bytes() == original
    assert f"{stat.S_IMODE(target.stat().st_mode):o}" == mode


def test_compress_existing_blobs_rewrites_raw_as_z(tmp_path: Path) -> None:
    """A raw blob becomes <sha>.z and the raw file is removed."""
    root = tmp_path
    payload = b"compressible raw blob bytes " * 200
    sha = hashlib.sha256(payload).hexdigest()
    raw = root / restore.RESTORE_DIR / "blobs" / sha[:2] / sha
    raw.parent.mkdir(parents=True)
    raw.write_bytes(payload)
    compressed = raw.with_name(f"{sha}.z")

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 1
    assert result["skipped"] == 0
    assert result["mismatched"] == 0
    assert result["bytes_before"] == len(payload)
    assert result["bytes_after"] == compressed.stat().st_size
    assert result["bytes_after"] < result["bytes_before"]
    assert not raw.exists()
    assert compressed.is_file()
    assert zlib.decompress(compressed.read_bytes()) == payload


def test_compress_existing_blobs_reports_a_mismatched_blob(tmp_path: Path) -> None:
    """Content that does not hash to its name is reported and left untouched."""
    root = tmp_path
    name = hashlib.sha256(b"expected bytes").hexdigest()
    wrong = b"different bytes"
    raw = root / restore.RESTORE_DIR / "blobs" / name[:2] / name
    raw.parent.mkdir(parents=True)
    raw.write_bytes(wrong)
    compressed = raw.with_name(f"{name}.z")

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 0
    assert result["mismatched"] == 1
    assert result["mismatched_paths"] == [raw.relative_to(root).as_posix()]
    assert raw.read_bytes() == wrong
    assert not compressed.exists()


def test_compress_existing_blobs_skips_when_z_already_exists(tmp_path: Path) -> None:
    """An existing .z blob is left untouched and the raw sibling is skipped."""
    root = tmp_path
    payload = b"already compressed bytes"
    sha = hashlib.sha256(payload).hexdigest()
    raw = root / restore.RESTORE_DIR / "blobs" / sha[:2] / sha
    raw.parent.mkdir(parents=True)
    raw.write_bytes(payload)
    compressed = raw.with_name(f"{sha}.z")
    compressed.write_bytes(zlib.compress(payload, 6))
    existing = compressed.read_bytes()

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 0
    assert result["skipped"] == 1
    assert result["mismatched"] == 0
    assert raw.is_file()
    assert compressed.read_bytes() == existing


def test_cli_compress_runs_and_returns_zero(tmp_path: Path, capsys) -> None:
    """The compress subcommand migrates raw blobs and returns 0."""
    root = tmp_path
    payload = b"cli compress payload " * 50
    sha = hashlib.sha256(payload).hexdigest()
    raw = root / restore.RESTORE_DIR / "blobs" / sha[:2] / sha
    raw.parent.mkdir(parents=True)
    raw.write_bytes(payload)

    code = restore.main(["compress", "--root", str(root)])

    assert code == 0
    out = capsys.readouterr().out
    assert "Compressed 1" in out
    assert not raw.exists()
    assert (raw.parent / f"{sha}.z").is_file()


def test_compress_existing_blobs_returns_zeros_without_blobs_dir(
    tmp_path: Path,
) -> None:
    """A missing blobs directory is treated as an empty store."""
    result = restore.compress_existing_blobs(tmp_path)

    assert result["compressed"] == 0
    assert result["skipped"] == 0
    assert result["mismatched"] == 0
    assert result["bytes_before"] == 0
    assert result["bytes_after"] == 0
    assert result["mismatched_paths"] == []


def test_compress_existing_blobs_skips_non_shard_entries(tmp_path: Path) -> None:
    """Files and non-two-hex directories at the blobs root are skipped."""
    root = tmp_path
    blobs_root = root / restore.BLOBS_DIR
    blobs_root.mkdir(parents=True)
    (blobs_root / "stray.txt").write_text("not a shard", encoding="utf-8")
    (blobs_root / "abc").mkdir()
    (blobs_root / "gg").mkdir()

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 0
    assert result["skipped"] == 0
    assert result["mismatched"] == 0
    assert (blobs_root / "stray.txt").is_file()


def test_compress_existing_blobs_skips_a_shard_iterdir_error(
    tmp_path: Path, monkeypatch
) -> None:
    """An unreadable shard is skipped instead of aborting the migration."""
    root = tmp_path
    shard = root / restore.BLOBS_DIR / "aa"
    shard.mkdir(parents=True)
    real_iterdir = Path.iterdir

    def flaky_iterdir(self: Path):
        if self == shard:
            raise OSError("locked shard")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", flaky_iterdir)

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 0
    assert result["skipped"] == 0
    assert result["mismatched"] == 0


def test_compress_existing_blobs_skips_non_file_raw_entries(
    tmp_path: Path,
) -> None:
    """A directory inside a valid shard is not treated as a raw blob."""
    root = tmp_path
    shard = root / restore.BLOBS_DIR / "aa"
    nested = shard / "nested"
    nested.mkdir(parents=True)

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 0
    assert result["skipped"] == 0
    assert result["mismatched"] == 0
    assert nested.is_dir()


def test_compress_existing_blobs_skips_raw_when_stat_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """An OSError reading the raw blob's stat skips it."""
    root = tmp_path
    payload = b"stat fails"
    sha = hashlib.sha256(payload).hexdigest()
    raw = root / restore.BLOBS_DIR / sha[:2] / sha
    raw.parent.mkdir(parents=True)
    raw.write_bytes(payload)

    real_is_file = Path.is_file
    real_stat = Path.stat

    def file_check(self: Path) -> bool:
        if self == raw:
            return True
        return real_is_file(self)

    def failing_stat(self: Path, *, follow_symlinks: bool = True):
        if self == raw and follow_symlinks:
            raise OSError("stat failed")
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "is_file", file_check)
    monkeypatch.setattr(Path, "stat", failing_stat)

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 0
    assert result["skipped"] == 0
    assert result["bytes_before"] == 0
    assert raw.lstat().st_size == len(payload)


def test_compress_existing_blobs_skips_raw_when_read_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """An OSError reading the raw blob bytes counts it as skipped."""
    root = tmp_path
    payload = b"read fails"
    sha = hashlib.sha256(payload).hexdigest()
    raw = root / restore.BLOBS_DIR / sha[:2] / sha
    raw.parent.mkdir(parents=True)
    raw.write_bytes(payload)
    real_read_bytes = Path.read_bytes

    def failing_read_bytes(self: Path) -> bytes:
        if self == raw:
            raise OSError("read failed")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", failing_read_bytes)

    result = restore.compress_existing_blobs(root)

    assert result["compressed"] == 0
    assert result["skipped"] == 1
    assert result["bytes_before"] == len(payload)
    assert result["bytes_after"] == len(payload)
    assert raw.exists()
    assert not (raw.parent / f"{sha}.z").exists()


def test_compress_existing_blobs_skips_when_z_appears_after_temp_write(
    tmp_path: Path, monkeypatch
) -> None:
    """A .z blob that appears before publish wins and the raw stays."""
    root = tmp_path
    payload = b"race with another compressor " * 20
    sha = hashlib.sha256(payload).hexdigest()
    blobs_root = root / restore.BLOBS_DIR
    raw = blobs_root / sha[:2] / sha
    raw.parent.mkdir(parents=True)
    raw.write_bytes(payload)
    compressed = raw.with_name(f"{sha}.z")

    real_is_file = Path.is_file
    calls = 0

    def racing_is_file(self: Path) -> bool:
        nonlocal calls
        if self == compressed:
            calls += 1
            return calls > 1
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", racing_is_file)

    result = restore.compress_existing_blobs(root)

    assert calls == 2
    assert result["compressed"] == 0
    assert result["skipped"] == 1
    assert result["bytes_after"] == len(payload)
    assert raw.exists()
    assert not compressed.exists()
    assert not list(blobs_root.glob("*.tmp"))


def test_compress_existing_blobs_cleans_temp_when_replace_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """An os.replace failure removes the temp file and re-raises."""
    root = tmp_path
    payload = b"replace fails"
    sha = hashlib.sha256(payload).hexdigest()
    blobs_root = root / restore.BLOBS_DIR
    raw = blobs_root / sha[:2] / sha
    raw.parent.mkdir(parents=True)
    raw.write_bytes(payload)
    compressed = raw.with_name(f"{sha}.z")

    def failing_replace(src: object, dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(restore.os, "replace", failing_replace)

    with pytest.raises(OSError):
        restore.compress_existing_blobs(root)

    assert raw.exists()
    assert not compressed.exists()
    assert not list(blobs_root.glob("*.tmp"))
