#!/usr/bin/env python3
"""Unit tests for tools/retention.py."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tools import retention  # noqa: E402


def _make_session(root: Path, name: str, mtime: float) -> Path:
    path = root / retention.SESSIONS_DIR / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": name}) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def _make_restore(root: Path, name: str, mtime: float) -> Path:
    snap = root / retention.RESTORE_DIR / name
    snap.mkdir(parents=True, exist_ok=True)
    data = snap / "manifest.json"
    data.write_text(json.dumps({"run_id": name}) + "\n", encoding="utf-8")
    os.utime(data, (mtime, mtime))
    os.utime(snap, (mtime, mtime))
    return snap


def test_dry_run_changes_nothing(tmp_path: Path, capsys) -> None:
    """1. plan and CLI without --apply leave every file intact and create no archive."""
    base_time = time.time() - 1000
    sessions = [_make_session(tmp_path, f"s{i}", base_time + i * 10) for i in range(4)]
    restores = [_make_restore(tmp_path, f"r{i}", base_time + i * 10) for i in range(4)]
    usage = tmp_path / ".solocode" / "kilo-usage.jsonl"
    usage.write_text("\n".join(f"line-{i}" for i in range(10)) + "\n", encoding="utf-8")

    planned = retention.plan(
        tmp_path, keep_restore=1, keep_sessions=1, keep_usage_lines=3
    )
    assert len(planned["restore"]) == 3
    assert len(planned["sessions"]) == 3
    assert len(planned["usage"]) == 1

    code = retention.main(
        [
            "--root",
            str(tmp_path),
            "--keep-restore",
            "1",
            "--keep-sessions",
            "1",
            "--keep-usage-lines",
            "3",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "restore" in out
    assert "sessions" in out
    assert "usage" in out

    for path in sessions:
        assert path.is_file()
    for snap in restores:
        assert snap.is_dir()
    assert len(usage.read_text(encoding="utf-8").splitlines()) == 10
    assert not (tmp_path / retention.ARCHIVE_DIR).exists()


def test_reviews_and_task_receipts_are_never_planned(tmp_path: Path) -> None:
    """2. Old files in reviews and task-receipts are never planned and survive apply."""
    old_time = time.time() - (365 * 86400)
    review_file = tmp_path / ".solocode" / "reviews" / "review-1.json"
    review_file.parent.mkdir(parents=True, exist_ok=True)
    review_file.write_text('{"verdict": "pass"}\n', encoding="utf-8")
    os.utime(review_file, (old_time, old_time))

    receipt_file = tmp_path / ".solocode" / "task-receipts" / "receipt-1.json"
    receipt_file.parent.mkdir(parents=True, exist_ok=True)
    receipt_file.write_text('{"status": "VERIFIED"}\n', encoding="utf-8")
    os.utime(receipt_file, (old_time, old_time))

    _make_session(tmp_path, "old-session", old_time)

    planned = retention.plan(
        tmp_path, keep_restore=0, keep_sessions=0, keep_usage_lines=0
    )
    all_planned = (
        planned["restore"]
        + planned["sessions"]
        + [item["path"] for item in planned["usage"]]
    )
    assert all("reviews" not in entry for entry in all_planned)
    assert all("task-receipts" not in entry for entry in all_planned)

    retention.apply(tmp_path, planned)
    assert review_file.is_file()
    assert receipt_file.is_file()


def test_keeps_newest_sessions(tmp_path: Path) -> None:
    """3. Five session files with distinct mtimes: keep 2 newest, archive other 3."""
    base = 1_700_000_000.0
    files = [_make_session(tmp_path, f"sess-{i}", base + i * 60) for i in range(5)]

    planned = retention.plan(tmp_path, keep_sessions=2)
    assert len(planned["sessions"]) == 3

    retention.apply(tmp_path, planned)

    for old_file in files[:3]:
        assert not old_file.exists()
    for newest_file in files[3:]:
        assert newest_file.is_file()

    archived = list((tmp_path / retention.ARCHIVE_DIR / "sessions").rglob("*.json"))
    assert sorted(p.name for p in archived) == [
        "sess-0.json",
        "sess-1.json",
        "sess-2.json",
    ]


def test_keeps_newest_restore_snapshots(tmp_path: Path) -> None:
    """4. Five restore snapshots with distinct mtimes: keep 2 newest, archive other 3."""
    base = 1_700_000_000.0
    snaps = [_make_restore(tmp_path, f"snap-{i}", base + i * 60) for i in range(5)]

    planned = retention.plan(tmp_path, keep_restore=2)
    assert len(planned["restore"]) == 3

    retention.apply(tmp_path, planned)

    for old_snap in snaps[:3]:
        assert not old_snap.exists()
    for newest_snap in snaps[3:]:
        assert newest_snap.is_dir()

    archived_manifests = list(
        (tmp_path / retention.ARCHIVE_DIR / "restore").rglob("manifest.json")
    )
    assert sorted(p.parent.name for p in archived_manifests) == [
        "snap-0",
        "snap-1",
        "snap-2",
    ]


def test_usage_log_rotation_keeps_the_tail(tmp_path: Path) -> None:
    """5. Usage log with 10 lines, keep 5: live keeps last 5, archive keeps first 5."""
    usage = tmp_path / ".solocode" / "opencode-usage.jsonl"
    usage.parent.mkdir(parents=True, exist_ok=True)
    lines = [f'{{"seq": {i}}}\n' for i in range(10)]
    usage.write_text("".join(lines), encoding="utf-8")

    sizes = retention.usage_size(tmp_path)
    assert sizes == {"opencode-usage.jsonl": usage.stat().st_size}

    planned = retention.plan(tmp_path, keep_usage_lines=5)
    assert len(planned["usage"]) == 1
    assert planned["usage"][0]["keep_lines"] == 5
    assert planned["usage"][0]["move_lines"] == 5

    retention.apply(tmp_path, planned)

    live_lines = usage.read_text(encoding="utf-8").splitlines(keepends=True)
    assert live_lines == lines[5:]

    archived_logs = list(
        (tmp_path / retention.ARCHIVE_DIR / "usage").rglob("opencode-usage.jsonl")
    )
    assert len(archived_logs) == 1
    archived_lines = (
        archived_logs[0].read_text(encoding="utf-8").splitlines(keepends=True)
    )
    assert archived_lines == lines[:5]


def test_purge_deletes_only_inside_the_archive(tmp_path: Path) -> None:
    """6. Purge older_than_days=1 removes old archive entry and keeps recent & live files."""
    now = time.time()
    old_mtime = now - (5 * 86400)
    recent_mtime = now - 60

    archive_sessions = tmp_path / retention.ARCHIVE_DIR / "sessions"
    old_batch = archive_sessions / "20200101T000000-000000Z"
    old_batch.mkdir(parents=True, exist_ok=True)
    old_entry = old_batch / "old.json"
    old_entry.write_text("{}\n", encoding="utf-8")
    os.utime(old_entry, (old_mtime, old_mtime))
    os.utime(old_batch, (old_mtime, old_mtime))

    recent_batch = archive_sessions / "20261125T000000-000000Z"
    recent_batch.mkdir(parents=True, exist_ok=True)
    recent_entry = recent_batch / "recent.json"
    recent_entry.write_text("{}\n", encoding="utf-8")
    os.utime(recent_entry, (recent_mtime, recent_mtime))
    os.utime(recent_batch, (recent_mtime, recent_mtime))

    # An old live file outside archive must never be touched by purge.
    old_review = tmp_path / ".solocode" / "reviews" / "keep-me.json"
    old_review.parent.mkdir(parents=True, exist_ok=True)
    old_review.write_text("{}\n", encoding="utf-8")
    os.utime(old_review, (old_mtime, old_mtime))

    removed = retention.purge(tmp_path, older_than_days=1)
    assert len(removed) == 1
    assert not old_batch.exists()
    assert recent_entry.is_file()
    assert old_review.is_file()


def test_protected_dirs_refused_even_when_asked(tmp_path: Path) -> None:
    """7. apply refuses plans naming reviews or task-receipts, moving nothing."""
    review_file = tmp_path / ".solocode" / "reviews" / "r1.json"
    review_file.parent.mkdir(parents=True, exist_ok=True)
    review_file.write_text("{}\n", encoding="utf-8")

    receipt_file = tmp_path / ".solocode" / "task-receipts" / "t1.json"
    receipt_file.parent.mkdir(parents=True, exist_ok=True)
    receipt_file.write_text("{}\n", encoding="utf-8")

    sess = _make_session(tmp_path, "s1", time.time() - 100)

    bad_plans = [
        {
            "reviews": [".solocode/reviews/r1.json"],
            "sessions": [".solocode/sessions/s1.json"],
        },
        {
            "restore": [".solocode/reviews/r1.json"],
            "sessions": [".solocode/sessions/s1.json"],
        },
        {"sessions": [".solocode/task-receipts/t1.json"]},
    ]
    for bad in bad_plans:
        with pytest.raises(ValueError):
            retention.apply(tmp_path, bad)

    assert review_file.is_file()
    assert receipt_file.is_file()
    assert sess.is_file()
    assert not (tmp_path / retention.ARCHIVE_DIR).exists()


def test_cli_json_apply_and_purge(tmp_path: Path, capsys) -> None:
    """8. CLI --purge without --apply previews only; --apply --purge deletes old archive."""
    now = time.time()
    _make_session(tmp_path, "s-old", now - 200)
    _make_session(tmp_path, "s-new", now - 10)

    old_archive = tmp_path / retention.ARCHIVE_DIR / "sessions" / "old-batch"
    old_archive.mkdir(parents=True, exist_ok=True)
    old_file = old_archive / "gone.json"
    old_file.write_text("{}\n", encoding="utf-8")
    old_mtime = now - (10 * 86400)
    os.utime(old_file, (old_mtime, old_mtime))
    os.utime(old_archive, (old_mtime, old_mtime))

    code_dry = retention.main(
        [
            "--root",
            str(tmp_path),
            "--keep-sessions",
            "1",
            "--purge",
            "1",
            "--json",
        ]
    )
    assert code_dry == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["dry_run"] is True
    assert len(dry_payload["purge_plan"]) == 1
    assert old_archive.exists()
    assert (tmp_path / retention.SESSIONS_DIR / "s-old.json").is_file()

    code_apply = retention.main(
        [
            "--root",
            str(tmp_path),
            "--keep-sessions",
            "1",
            "--apply",
            "--purge",
            "1",
            "--json",
        ]
    )
    assert code_apply == 0
    apply_payload = json.loads(capsys.readouterr().out)
    assert apply_payload["dry_run"] is False
    assert apply_payload["applied"]["counts"]["sessions"] == 1
    assert len(apply_payload["purged"]) == 1
    assert not old_archive.exists()
    assert not (tmp_path / retention.SESSIONS_DIR / "s-old.json").exists()
    assert (tmp_path / retention.SESSIONS_DIR / "s-new.json").is_file()


def _make_blob(root: Path, content: bytes) -> Path:
    sha = hashlib.sha256(content).hexdigest()
    path = root / retention.BLOBS_DIR / sha[:2] / sha
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _make_compressed_blob(root: Path, content: bytes) -> Path:
    sha = hashlib.sha256(content).hexdigest()
    path = root / retention.BLOBS_DIR / sha[:2] / f"{sha}.z"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(content, 6))
    return path


def _manifest_data(root: Path, name: str, blob_sha: str) -> dict:
    return {
        "run_id": name,
        "root": str(root),
        "directory": str(root),
        "created": "2026-11-24T10:00:00+00:00",
        "partial": False,
        "stopped_at": None,
        "entries": [
            {
                "path": "a.txt",
                "kind": "file",
                "value": blob_sha,
                "size": 1,
                "mode": "644",
            }
        ],
    }


def _make_referencing_snapshot(root: Path, name: str, blob_sha: str) -> Path:
    snap = _make_restore(root, name, time.time())
    (snap / "manifest.json").write_text(
        json.dumps(_manifest_data(root, name, blob_sha)), encoding="utf-8"
    )
    return snap


def test_orphan_blob_plan_is_dry_run_and_changes_nothing(tmp_path: Path) -> None:
    """plan reports an unreferenced blob without deleting it."""
    referenced = _make_blob(tmp_path, b"referenced")
    orphan = _make_blob(tmp_path, b"orphan")
    _make_referencing_snapshot(tmp_path, "r1", referenced.name)

    planned = retention.plan(tmp_path, keep_restore=5)

    assert planned["blobs"] == [orphan.relative_to(tmp_path).as_posix()]
    assert planned["counts"]["blobs"]["move"] == 1
    assert orphan.is_file()
    assert referenced.is_file()
    assert not any("blobs" in item for item in planned["restore"])


def test_apply_removes_only_unreferenced_blobs(tmp_path: Path) -> None:
    """apply deletes the orphan blob and leaves the referenced one in place."""
    referenced = _make_blob(tmp_path, b"referenced")
    orphan = _make_blob(tmp_path, b"orphan")
    _make_referencing_snapshot(tmp_path, "r1", referenced.name)

    planned = retention.plan(tmp_path, keep_restore=5)
    result = retention.apply(tmp_path, planned, archive=False)

    assert not orphan.exists()
    assert referenced.is_file()
    assert result["blobs"] == [orphan.relative_to(tmp_path).as_posix()]
    assert result["counts"]["blobs"] == 1


def test_archived_manifest_keeps_its_blob(tmp_path: Path) -> None:
    """A blob named by an archived restore manifest is not an orphan."""
    archived_blob = _make_blob(tmp_path, b"archived")
    archive_snap = (
        tmp_path / retention.ARCHIVE_DIR / "restore" / "20260101T000000-000000Z" / "r0"
    )
    archive_snap.mkdir(parents=True)
    (archive_snap / "manifest.json").write_text(
        json.dumps(_manifest_data(tmp_path, "r0", archived_blob.name)),
        encoding="utf-8",
    )

    planned = retention.plan(tmp_path)

    assert planned["blobs"] == []
    retention.apply(tmp_path, planned, archive=False)
    assert archived_blob.is_file()


def test_corrupt_manifest_prevents_blob_deletion(tmp_path: Path) -> None:
    """An unreadable manifest makes the blob sweep fail safe: nothing is deleted."""
    orphan = _make_blob(tmp_path, b"orphan")
    broken = tmp_path / retention.RESTORE_DIR / "broken"
    broken.mkdir(parents=True)
    (broken / "manifest.json").write_text("{not json", encoding="utf-8")

    planned = retention.plan(tmp_path)
    assert planned["blobs"] == []

    retention.apply(tmp_path, planned, archive=False)
    assert orphan.is_file()

    forced = {
        "restore": [],
        "sessions": [],
        "usage": [],
        "blobs": [orphan.relative_to(tmp_path).as_posix()],
    }
    result = retention.apply(tmp_path, forced, archive=False)
    assert orphan.is_file()
    assert result["blobs"] == []


def test_orphan_compressed_blob_is_planned_and_collected(tmp_path: Path) -> None:
    """An unreferenced .z blob is reported in the plan and deleted on apply."""
    orphan = _make_compressed_blob(tmp_path, b"orphan compressed")

    planned = retention.plan(tmp_path, keep_restore=5)
    rel = orphan.relative_to(tmp_path).as_posix()
    assert planned["blobs"] == [rel]
    assert planned["counts"]["blobs"]["move"] == 1

    result = retention.apply(tmp_path, planned, archive=False)
    assert not orphan.exists()
    assert result["blobs"] == [rel]
    assert result["counts"]["blobs"] == 1


def test_referenced_compressed_blob_is_kept(tmp_path: Path) -> None:
    """A .z blob named by a snapshot manifest (bare sha) is not collected."""
    blob = _make_compressed_blob(tmp_path, b"kept compressed")
    sha = blob.name[:-2]
    _make_referencing_snapshot(tmp_path, "r1", sha)

    planned = retention.plan(tmp_path, keep_restore=5)
    assert planned["blobs"] == []

    retention.apply(tmp_path, planned, archive=False)
    assert blob.is_file()


# --- additional helper, validation, apply, and purge coverage ----------------


def test_retention_helpers_edge_cases(tmp_path: Path) -> None:
    assert retention._root_path(str(tmp_path)) == tmp_path
    assert retention._root_path(tmp_path) == tmp_path
    assert retention._is_protected_relpath(".solocode/reviews/x") is True
    assert retention._is_protected_relpath(".solocode/sessions/x") is False

    with pytest.raises(ValueError):
        retention._assert_not_protected(
            tmp_path, tmp_path / "outside.txt", "outside.txt"
        )

    normal = tmp_path / "file.bin"
    normal.write_bytes(b"12345")
    assert retention._dir_bytes(normal) == 5
    assert retention._file_bytes(normal) == 5
    assert retention._file_bytes(tmp_path / "missing.bin") == 0
    assert retention._dir_bytes(tmp_path / "missing-dir") == 0
    assert retention._mtime_key(tmp_path / "missing.bin")[0] == 0.0

    sha = "a" * 64
    assert retention._blob_digest(sha) == sha
    assert retention._blob_digest(sha + ".z") == sha
    assert retention._blob_digest("short") is None
    assert retention._blob_digest("z" * 64) is None


def test_blob_files_filters_top_files_subdirs_and_bad_names(tmp_path: Path) -> None:
    assert retention._blob_files(tmp_path) == []

    blobs = tmp_path / retention.BLOBS_DIR
    blobs.mkdir(parents=True)
    (blobs / "stray.txt").write_text("x", encoding="utf-8")

    shard = blobs / "aa"
    shard.mkdir()
    (shard / "subdir").mkdir()
    (shard / "not-a-digest").write_text("x", encoding="utf-8")
    (shard / ("b" * 64)).write_text("mismatched shard", encoding="utf-8")
    digest = "a" * 64
    valid = shard / digest
    valid.write_text("valid", encoding="utf-8")

    shard2 = blobs / "bb"
    shard2.mkdir()
    other = shard2 / ("b" * 64)
    other.write_text("valid other", encoding="utf-8")

    assert retention._blob_files(tmp_path) == [valid, other]


def test_referenced_blobs_manifest_shapes(tmp_path: Path) -> None:
    def _write_manifest(root: Path, data: object) -> None:
        snap = root / retention.RESTORE_DIR / "snap"
        snap.mkdir(parents=True)
        (snap / "manifest.json").write_text(json.dumps(data), encoding="utf-8")

    root = tmp_path / "not-list"
    _write_manifest(root, {"entries": "nope"})
    assert retention._referenced_blobs(root) is None

    root = tmp_path / "entry-not-dict"
    _write_manifest(root, {"entries": ["nope"]})
    assert retention._referenced_blobs(root) is None

    root = tmp_path / "dir-kind"
    _write_manifest(
        root,
        {"entries": [{"kind": "dir", "value": "x"}]},
    )
    assert retention._referenced_blobs(root) == set()

    root = tmp_path / "bad-value"
    _write_manifest(
        root,
        {"entries": [{"kind": "file", "value": "not-a-blob"}]},
    )
    assert retention._referenced_blobs(root) is None

    root = tmp_path / "good"
    sha = "c" * 64
    _write_manifest(
        root,
        {
            "entries": [
                {"kind": "file", "value": sha},
                {"kind": "dir"},
            ]
        },
    )
    assert retention._referenced_blobs(root) == {sha}


def test_referenced_blobs_rglob_oserror_returns_none(monkeypatch, tmp_path: Path):
    base = tmp_path / retention.RESTORE_DIR
    base.mkdir(parents=True)

    def _boom(self, pattern):
        raise OSError("unreadable")

    monkeypatch.setattr(Path, "rglob", _boom)
    assert retention._referenced_blobs(tmp_path) is None


def test_plan_validates_keep_counts_and_handles_usage_shapes(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        retention.plan(tmp_path, keep_restore=-1)

    assert retention.usage_size(tmp_path) == {}

    solocode = tmp_path / ".solocode"
    solocode.mkdir()
    # A directory matching the glob must be skipped as not a regular file.
    (solocode / "dir-usage.jsonl").mkdir()
    usage = solocode / "kilo-usage.jsonl"
    usage.write_text("a\nb\n", encoding="utf-8")

    planned = retention.plan(tmp_path, keep_usage_lines=0)
    assert planned["usage"][0]["keep_lines"] == 0
    assert planned["usage"][0]["move_lines"] == 2

    planned_keep_all = retention.plan(tmp_path, keep_usage_lines=10)
    assert planned_keep_all["usage"] == []


def test_apply_validates_plan_shape_and_paths(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        retention.apply(tmp_path, [])
    with pytest.raises(TypeError):
        retention.apply(tmp_path, {"restore": "nope"})
    with pytest.raises(ValueError):
        retention.apply(tmp_path, {"restore": ["/absolute/path"]})
    with pytest.raises(ValueError):
        retention.apply(tmp_path, {"restore": [".solocode/archive/restore/x"]})
    with pytest.raises(TypeError):
        retention.apply(tmp_path, {"blobs": "nope"})
    with pytest.raises(ValueError):
        retention.apply(tmp_path, {"blobs": ["/absolute/path"]})
    with pytest.raises(ValueError):
        retention.apply(tmp_path, {"blobs": [".solocode/archive/restore/x"]})
    with pytest.raises(ValueError):
        retention.apply(tmp_path, {"blobs": [".solocode/sessions/x"]})
    with pytest.raises(ValueError):
        retention.apply(tmp_path, {"sessions": ["../outside.json"]})


def test_apply_archive_false_handles_missing_and_existing_entries(
    tmp_path: Path,
) -> None:
    restore = tmp_path / retention.RESTORE_DIR / "snap"
    restore.mkdir(parents=True)
    (restore / "manifest.json").write_text("{}", encoding="utf-8")
    session = tmp_path / retention.SESSIONS_DIR / "s.json"
    session.parent.mkdir(parents=True)
    session.write_text("{}\n", encoding="utf-8")
    usage = tmp_path / ".solocode" / "kilo-usage.jsonl"
    usage.write_text("line1\nline2\n", encoding="utf-8")

    plan = {
        "restore": [
            ".solocode/restore/missing",
            ".solocode/restore/snap",
        ],
        "sessions": [
            ".solocode/sessions/missing.json",
            ".solocode/sessions/s.json",
        ],
        "usage": [
            str(usage.relative_to(tmp_path).as_posix()),
        ],
    }
    result = retention.apply(tmp_path, plan, archive=False)
    assert result["restore"] == [".solocode/restore/snap"]
    assert result["sessions"] == [".solocode/sessions/s.json"]
    assert result["usage"] == [".solocode/kilo-usage.jsonl"]
    assert not restore.exists()
    assert not session.exists()
    assert "deleted" in result


def test_apply_usage_edge_cases(tmp_path: Path) -> None:
    usage = tmp_path / ".solocode" / "kilo-usage.jsonl"
    usage.parent.mkdir(parents=True)
    usage.write_text("l1\nl2\n", encoding="utf-8")
    rel = usage.relative_to(tmp_path).as_posix()

    with pytest.raises(ValueError):
        retention.apply(tmp_path, {"usage": [{"path": rel, "keep_lines": -1}]})

    result = retention.apply(
        tmp_path,
        {
            "usage": [
                ".solocode/kilo-usage.jsonl",
                ".solocode/missing-usage.jsonl",
                {"path": rel, "keep_lines": 10},
            ]
        },
        archive=True,
    )
    assert result["usage"] == [".solocode/kilo-usage.jsonl"]
    assert usage.read_text(encoding="utf-8") == ""

    empty = tmp_path / ".solocode" / "empty-usage.jsonl"
    empty.write_text("", encoding="utf-8")
    result = retention.apply(
        tmp_path,
        {"usage": [{"path": ".solocode/empty-usage.jsonl", "keep_lines": 0}]},
        archive=True,
    )
    assert result["usage"] == []


def test_apply_skips_missing_blob_entries(tmp_path: Path) -> None:
    result = retention.apply(
        tmp_path,
        {
            "blobs": [
                ".solocode/restore/blobs/aa/" + "a" * 64,
            ]
        },
        archive=False,
    )
    assert result["blobs"] == []


def test_purge_and_plan_purge_edge_cases(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        retention.plan_purge(tmp_path, older_than_days=-1)
    with pytest.raises(ValueError):
        retention.purge(tmp_path, older_than_days=-1)
    assert retention.plan_purge(tmp_path) == []
    assert retention.purge(tmp_path) == []

    archive = tmp_path / retention.ARCHIVE_DIR
    sessions = archive / "sessions"
    sessions.mkdir(parents=True)
    old_file = sessions / "old-file.json"
    old_file.write_text("{}\n", encoding="utf-8")
    old_time = time.time() - (10 * 86400)
    os.utime(old_file, (old_time, old_time))

    assert (
        retention._collect_purge_targets(
            archive.resolve(), archive / "missing", time.time()
        )
        == []
    )
    preview = retention.plan_purge(tmp_path, older_than_days=1)
    assert preview == [old_file.relative_to(tmp_path).as_posix()]
    removed = retention.purge(tmp_path, older_than_days=1)
    assert removed == [old_file.relative_to(tmp_path).as_posix()]
    assert not old_file.exists()
    # purge() calls _prune_empty_dirs with the archive root as both arguments,
    # and that guard returns before descending, so the category dir stays.
    assert sessions.is_dir()


def test_cli_non_json_purge_preview_and_apply(tmp_path: Path, capsys) -> None:
    now = time.time()
    archive = tmp_path / retention.ARCHIVE_DIR / "sessions" / "old"
    archive.mkdir(parents=True)
    old_file = archive / "gone.json"
    old_file.write_text("{}\n", encoding="utf-8")
    old_time = now - (10 * 86400)
    os.utime(old_file, (old_time, old_time))
    os.utime(archive, (old_time, old_time))

    assert retention.main(["--root", str(tmp_path), "--purge", "1"]) == 0
    assert "Purge preview" in capsys.readouterr().out

    assert retention.main(["--root", str(tmp_path), "--apply", "--purge", "1"]) == 0
    assert "Purged (older than 1d)" in capsys.readouterr().out
