#!/usr/bin/env python3
"""A delegated worker can corrupt a file, and git checkout is the wrong tool to fix
it: it would also discard the operator uncommitted work. This module captures
the content of every file in scope before a run, and can put the tree back byte
for byte afterwards. Capture is cheap because it uses the same ignore rules as
the workspace snapshot, and restore never touches a path outside the recorded
root. Nothing here runs automatically: deleting a worker output is a decision,
not a cleanup."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import sys
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

try:
    from tools import _common
except ImportError:
    import _common  # noqa: F401


def _load_sibling(module_name: str):
    """Import a sibling tool module (tools/ may not be on sys.path)."""
    return _common.load_sibling(module_name, TOOLS)


workspace_snapshot = _load_sibling("workspace_snapshot")


class RestoreError(RuntimeError):
    """A snapshot could not be taken or restored."""


RESTORE_DIR = Path(".solocode") / "restore"
BLOBS_DIR = RESTORE_DIR / "blobs"
DEFAULT_MAX_BYTES = 100 * 1024 * 1024
# Each snapshot is a FULL copy of the tree: measured 10.8 MB and 1,077 files for this
# repository, created every couple of minutes while a wrapper runs. 50 of them cost 542 MB,
# which is pure disk on a machine that may see hundreds of runs. 10 still covers "undo the
# last few delegations", which is what the cap exists for; HARNESS_RESTORE_KEEP raises it
# for an operator who wants a longer history.
MAX_RESTORE_SNAPSHOTS = 10
_RUN_ID_PATTERN = re.compile(r"^restore-\d{8}-\d{6}-[0-9a-f]{6}$")
_SHA256_NAME_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_BLOB_SHARD_HEX = "0123456789abcdef"


def _blob_path(root: Path, digest: str) -> Path:
    """Location of the legacy raw blob for a sha256 hex digest."""
    return root / BLOBS_DIR / digest[:2] / digest


def _compressed_blob_path(root: Path, digest: str) -> Path:
    """Location of the zlib-compressed blob for a sha256 hex digest."""
    return root / BLOBS_DIR / digest[:2] / f"{digest}.z"


def _existing_blob(root: Path, digest: str) -> tuple[Path, bool] | None:
    """Return (path, is_compressed) for a stored blob, preferring the .z form."""
    compressed = _compressed_blob_path(root, digest)
    if compressed.is_file():
        return compressed, True
    raw = _blob_path(root, digest)
    if raw.is_file():
        return raw, False
    return None


def _write_decompressed_blob(source: Path, target: Path) -> None:
    """Stream a zlib-compressed blob into `target`."""
    decompressor = zlib.decompressobj()
    with source.open("rb") as src, target.open("wb") as out:
        for chunk in iter(lambda: src.read(65536), b""):
            out.write(decompressor.decompress(chunk))
        out.write(decompressor.flush())


def _store_blob(root: Path, source: Path) -> str:
    """Stream `source` into the content-addressed store in one read pass.

    Each chunk is hashed from the original bytes, then compressed at zlib level
    6 into the temp file, so a large file is read once. The blob key is the
    SHA-256 of the original uncompressed bytes and the blob is published as
    `<sha>.z` with an atomic replace only when absent; an existing blob is left
    untouched and the temp file is removed.
    """
    blobs_root = root / BLOBS_DIR
    blobs_root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    fd, tmp_name = tempfile.mkstemp(prefix=".blob-", suffix=".tmp", dir=str(blobs_root))
    tmp_path = Path(tmp_name)
    try:
        compressor = zlib.compressobj(6)
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            for chunk in iter(lambda: src.read(65536), b""):
                digest.update(chunk)
                out.write(compressor.compress(chunk))
            out.write(compressor.flush())
            out.flush()
        sha = digest.hexdigest()
        if _existing_blob(root, sha) is not None:
            tmp_path.unlink(missing_ok=True)
            return sha
        blob_path = _compressed_blob_path(root, sha)
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_path, blob_path)
        return sha
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


LAST_PARTIAL_NOTE: str | None = None
LAST_STOPPED_PATH: str | None = None


@dataclass(frozen=True)
class Entry:
    path: str
    kind: str  # 'file' or 'link'
    value: str  # sha256 for a file, the target for a link
    size: int
    mode: str


@dataclass(frozen=True)
class Snapshot:
    run_id: str
    root: Path
    directory: Path
    created: str
    partial: bool
    entries: list[Entry]


class CountsDict(dict):
    """Dictionary of operation counts supporting both canonical and past-tense keys."""

    def __getitem__(self, key: str) -> int:
        aliases = {"restored": "restore", "created": "create", "deleted": "delete"}
        return super().__getitem__(aliases.get(key, key))

    def get(self, key: str, default: int | None = None) -> int:
        aliases = {"restored": "restore", "created": "create", "deleted": "delete"}
        val = super().get(aliases.get(key, key), default)
        return default if val is None else val


def _sha256(path: Path) -> str:
    return _common.sha256_file(path)


def compress_existing_blobs(root: Path) -> dict[str, object]:
    """Rewrite legacy raw blobs as zlib-compressed `<sha>.z` files.

    A raw blob is only removed after its compressed replacement is published.
    A blob whose bytes do not hash to its name, or that already has a `.z`
    sibling, is left untouched and reported.
    """
    root_path = root if isinstance(root, pathlib.Path) else Path(root)
    blobs_root = root_path / BLOBS_DIR
    result: dict[str, object] = {
        "compressed": 0,
        "skipped": 0,
        "mismatched": 0,
        "bytes_before": 0,
        "bytes_after": 0,
        "mismatched_paths": [],
    }
    if not blobs_root.is_dir() or blobs_root.is_symlink():
        return result

    compressed_count = 0
    skipped_count = 0
    mismatched_count = 0
    bytes_before = 0
    bytes_after = 0
    mismatched_paths: list[str] = []

    shards = sorted(blobs_root.iterdir())
    for shard in shards:
        if (
            not shard.is_dir()
            or shard.is_symlink()
            or len(shard.name) != 2
            or any(ch not in _BLOB_SHARD_HEX for ch in shard.name)
        ):
            continue
        try:
            raw_blobs = sorted(shard.iterdir())
        except OSError:
            continue
        for raw_path in raw_blobs:
            if raw_path.is_symlink() or not raw_path.is_file():
                continue
            name = raw_path.name
            if not _SHA256_NAME_PATTERN.fullmatch(name) or name[:2] != shard.name:
                continue
            try:
                raw_size = raw_path.stat().st_size
            except OSError:
                continue
            bytes_before += raw_size
            compressed_path = _compressed_blob_path(root_path, name)
            if compressed_path.is_file():
                skipped_count += 1
                bytes_after += raw_size
                continue
            try:
                data = raw_path.read_bytes()
            except OSError:
                skipped_count += 1
                bytes_after += raw_size
                continue
            if hashlib.sha256(data).hexdigest() != name:
                mismatched_count += 1
                mismatched_paths.append(raw_path.relative_to(root_path).as_posix())
                bytes_after += raw_size
                continue
            compressed = zlib.compress(data, 6)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".blob-", suffix=".tmp", dir=str(blobs_root)
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(compressed)
                    out.flush()
                if compressed_path.is_file():
                    tmp_path.unlink(missing_ok=True)
                    skipped_count += 1
                    bytes_after += raw_size
                    continue
                compressed_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp_path, compressed_path)
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise
            raw_path.unlink()
            compressed_count += 1
            bytes_after += len(compressed)

    result["compressed"] = compressed_count
    result["skipped"] = skipped_count
    result["mismatched"] = mismatched_count
    result["bytes_before"] = bytes_before
    result["bytes_after"] = bytes_after
    result["mismatched_paths"] = mismatched_paths
    return result


def new_run_id(now: datetime.datetime | None = None) -> str:
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    elif now.tzinfo is not None:
        now = now.astimezone(datetime.timezone.utc)
    return f"restore-{now.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"


def _restore_keep_limit() -> int:
    """The snapshot cap: HARNESS_RESTORE_KEEP when it parses, else 50.

    A value of 0 or less disables pruning, and an unparsable value falls back to
    the default rather than silently keeping everything forever.
    """
    raw = os.environ.get("HARNESS_RESTORE_KEEP")
    if raw is None:
        return MAX_RESTORE_SNAPSHOTS
    try:
        return int(raw.strip())
    except ValueError:
        return MAX_RESTORE_SNAPSHOTS


def _enforce_retention(store_root: Path) -> int:
    """Delete the oldest snapshots beyond the cap; return how many were removed.

    Only `restore-<date>-<time>-<hex>` directories inside `store_root` are
    candidates, and only the oldest of them: the snapshot a capture just wrote is
    the newest, so an oldest-first sweep can never select it. Any I/O failure ends
    the sweep quietly — a snapshot that cannot be pruned is better than a capture
    that raises.
    """
    keep = _restore_keep_limit()
    if keep <= 0:
        return 0
    store_path = Path(store_root)
    try:
        snapshots = sorted(
            (
                entry
                for entry in store_path.iterdir()
                if entry.is_dir() and _RUN_ID_PATTERN.match(entry.name)
            ),
            key=lambda entry: entry.name,
        )
    except OSError:
        return 0
    excess = len(snapshots) - keep
    if excess <= 0:
        return 0
    removed = 0
    for entry in snapshots[:excess]:
        try:
            if (entry / "files").is_dir():
                # A legacy snapshot carries one copied file per captured path, so
                # it still needs a recursive delete.
                shutil.rmtree(entry)
            else:
                # A manifest-only snapshot holds nothing but its manifest: two
                # metadata calls instead of walking a thousand files.
                (entry / "manifest.json").unlink(missing_ok=True)
                entry.rmdir()
        except OSError:
            continue
        removed += 1
    return removed


def _verify_safe_path(root: Path, path_str: str) -> Path:
    target = (root / path_str).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"Path outside recorded root: {path_str}")
    return target


def capture(
    root: Path,
    directory: Path,
    *,
    run_id: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> Snapshot:
    """Copy every in-scope file under `directory` into the restore store.

    Scope is the directory plus the snapshot ignore rules, so node_modules and
    .solocode are never copied. The copy stops at max_bytes and marks the
    snapshot partial rather than filling the disk or running forever.
    """
    global LAST_PARTIAL_NOTE, LAST_STOPPED_PATH
    LAST_PARTIAL_NOTE = None
    LAST_STOPPED_PATH = None

    root_path = root if isinstance(root, pathlib.Path) else Path(root)
    dir_path = directory if isinstance(directory, pathlib.Path) else Path(directory)

    abs_root = root_path.resolve()
    abs_dir = (
        dir_path.resolve()
        if dir_path.is_absolute()
        else (root_path / dir_path).resolve()
    )

    if not abs_dir.is_relative_to(abs_root):
        raise ValueError(f"Directory {directory} is outside root {root}")
    if not abs_dir.exists():
        raise FileNotFoundError(f"Directory not found: {abs_dir}")

    if run_id is None:
        run_id = new_run_id()

    store = abs_root / RESTORE_DIR / run_id
    cache = workspace_snapshot.load_stat_cache(abs_root)
    cache_changed = False

    entries: list[Entry] = []
    total_bytes = 0
    partial = False

    for dirpath, dirnames, filenames in os.walk(abs_dir, followlinks=False):
        pruned_dirnames: list[str] = []
        for d in sorted(dirnames):
            sub_dir = Path(dirpath) / d
            rel_sub = sub_dir.relative_to(abs_root)
            # Judged against the captured directory, not the repository root: a
            # git worktree lives under .solocode, so a root-relative test would
            # call every path in it ignored and capture nothing.
            if workspace_snapshot.is_snapshot_ignored(sub_dir.relative_to(abs_dir)):
                continue
            if workspace_snapshot.is_reparse_point(sub_dir):
                rel_str = rel_sub.as_posix()
                st = sub_dir.lstat()
                entries.append(
                    Entry(
                        path=rel_str,
                        kind="link",
                        value=workspace_snapshot.read_reparse_target(sub_dir),
                        size=st.st_size,
                        mode=f"{stat.S_IMODE(st.st_mode):o}",
                    )
                )
                continue
            pruned_dirnames.append(d)
        dirnames[:] = pruned_dirnames

        for f in sorted(filenames):
            item_path = Path(dirpath) / f
            rel_item = item_path.relative_to(abs_root)
            if workspace_snapshot.is_snapshot_ignored(item_path.relative_to(abs_dir)):
                continue
            rel_str = rel_item.as_posix()
            if workspace_snapshot.is_reparse_point(item_path):
                st = item_path.lstat()
                entries.append(
                    Entry(
                        path=rel_str,
                        kind="link",
                        value=workspace_snapshot.read_reparse_target(item_path),
                        size=st.st_size,
                        mode=f"{stat.S_IMODE(st.st_mode):o}",
                    )
                )
            elif item_path.is_file():
                st = item_path.stat()
                file_size = st.st_size
                if total_bytes + file_size > max_bytes:
                    partial = True
                    LAST_STOPPED_PATH = rel_str
                    LAST_PARTIAL_NOTE = f"Stopped at {rel_str}: adding {file_size} bytes would exceed max_bytes ({max_bytes})"
                    break
                cached = cache.get(rel_str)
                digest = None
                if (
                    cached is not None
                    and cached[0] == st.st_mtime_ns
                    and cached[1] == st.st_ctime_ns
                    and cached[2] == file_size
                    and cached[3] == st.st_ino
                    and _existing_blob(abs_root, cached[4]) is not None
                ):
                    # The source stat is unchanged and the blob is already stored:
                    # no need to read the file again.
                    digest = cached[4]
                if digest is None:
                    digest = _store_blob(abs_root, item_path)
                    cache[rel_str] = (
                        st.st_mtime_ns,
                        st.st_ctime_ns,
                        file_size,
                        st.st_ino,
                        digest,
                    )
                    cache_changed = True
                total_bytes += file_size
                entries.append(
                    Entry(
                        path=rel_str,
                        kind="file",
                        value=digest,
                        size=file_size,
                        mode=f"{stat.S_IMODE(st.st_mode):o}",
                    )
                )
        if partial:
            break

    created_str = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if not entries:
        raise RestoreError(
            f"nothing to capture under {directory}: it is empty, or it sits "
            "inside a path the workspace snapshot ignores"
        )
    if cache_changed:
        workspace_snapshot.save_stat_cache(abs_root, cache)

    snapshot = Snapshot(
        run_id=run_id,
        root=root_path,
        directory=dir_path,
        created=created_str,
        partial=partial,
        entries=entries,
    )

    manifest_data = {
        "run_id": snapshot.run_id,
        "root": str(snapshot.root),
        "directory": str(snapshot.directory),
        "created": snapshot.created,
        "partial": snapshot.partial,
        "stopped_at": LAST_STOPPED_PATH,
        "entries": [dataclasses.asdict(e) for e in snapshot.entries],
    }

    store.mkdir(parents=True, exist_ok=True)
    manifest_file = store / "manifest.json"
    _common.write_text_atomically(manifest_file, json.dumps(manifest_data, indent=2))

    # Only now, with the new manifest on disk: it is the newest snapshot, so an
    # oldest-first prune cannot pick it by accident.
    try:
        _enforce_retention(abs_root / RESTORE_DIR)
    except OSError:
        # A snapshot that cannot be pruned is better than a capture that raises.
        pass
    except Exception:  # noqa: BLE001 - pruning must never fail a capture
        print(
            "restore: snapshot retention failed; the new snapshot is kept",
            file=sys.stderr,
        )

    return snapshot


def load(root: Path, run_id: str) -> Snapshot:
    root_path = root if isinstance(root, pathlib.Path) else Path(root)
    manifest_file = root_path / RESTORE_DIR / run_id / "manifest.json"
    if not manifest_file.is_file():
        raise FileNotFoundError(f"Snapshot manifest not found: {manifest_file}")
    with manifest_file.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    entries = [Entry(**e) for e in data["entries"]]
    return Snapshot(
        run_id=data["run_id"],
        root=Path(data.get("root", str(root_path))),
        directory=Path(data["directory"]),
        created=data["created"],
        partial=bool(data["partial"]),
        entries=entries,
    )


def list_snapshots(root: Path) -> list[str]:
    root_path = root if isinstance(root, pathlib.Path) else Path(root)
    restore_dir = root_path / RESTORE_DIR
    if not restore_dir.is_dir():
        return []
    snapshots: list[tuple[str, str]] = []
    for entry in restore_dir.iterdir():
        if not entry.is_dir():
            continue
        manifest_file = entry / "manifest.json"
        if not manifest_file.is_file():
            continue
        run_id = entry.name
        created_time = ""
        try:
            with manifest_file.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
                created_time = data.get("created", "")
        except (OSError, ValueError):
            # An unreadable manifest still names a directory worth listing; the
            # run id sorts it instead of its timestamp.
            created_time = ""
        sort_key = created_time or run_id
        snapshots.append((sort_key, run_id))
    snapshots.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [run_id for _, run_id in snapshots]


def plan(root: Path, snapshot: Snapshot) -> dict[str, list[str]]:
    """What apply would do, without writing.

    Keys: 'restore' (differs from the capture), 'create' (recorded but missing
    now), 'delete' (exists now, was not in the capture), 'unchanged'.
    """
    root_path = root if isinstance(root, pathlib.Path) else Path(root)
    abs_root = root_path.resolve()

    if snapshot.directory.is_absolute():
        abs_walk_dir = snapshot.directory.resolve()
    else:
        abs_walk_dir = (root_path / snapshot.directory).resolve()

    if not abs_walk_dir.is_relative_to(abs_root):
        raise ValueError(f"Directory {snapshot.directory} is outside root {root}")

    entries_by_path: dict[str, Entry] = {e.path: e for e in snapshot.entries}
    found_paths: set[str] = set()

    result: dict[str, list[str]] = {
        "restore": [],
        "create": [],
        "delete": [],
        "unchanged": [],
    }

    if abs_walk_dir.exists():
        for dirpath, dirnames, filenames in os.walk(abs_walk_dir, followlinks=False):
            pruned_dirnames: list[str] = []
            for d in sorted(dirnames):
                sub_dir = Path(dirpath) / d
                rel_sub = sub_dir.relative_to(abs_root)
                if workspace_snapshot.is_snapshot_ignored(
                    sub_dir.relative_to(abs_walk_dir)
                ):
                    continue
                if workspace_snapshot.is_reparse_point(sub_dir):
                    rel_str = rel_sub.as_posix()
                    found_paths.add(rel_str)
                    if rel_str in entries_by_path:
                        entry = entries_by_path[rel_str]
                        if (
                            entry.kind == "link"
                            and workspace_snapshot.read_reparse_target(sub_dir)
                            == entry.value
                        ):
                            result["unchanged"].append(rel_str)
                        else:
                            result["restore"].append(rel_str)
                    else:
                        result["delete"].append(rel_str)
                    continue
                pruned_dirnames.append(d)
            dirnames[:] = pruned_dirnames

            for f in sorted(filenames):
                item_path = Path(dirpath) / f
                rel_item = item_path.relative_to(abs_root)
                if workspace_snapshot.is_snapshot_ignored(
                    item_path.relative_to(abs_walk_dir)
                ):
                    continue
                rel_str = rel_item.as_posix()
                found_paths.add(rel_str)
                if rel_str in entries_by_path:
                    entry = entries_by_path[rel_str]
                    if workspace_snapshot.is_reparse_point(item_path):
                        if (
                            entry.kind == "link"
                            and workspace_snapshot.read_reparse_target(item_path)
                            == entry.value
                        ):
                            result["unchanged"].append(rel_str)
                        else:
                            result["restore"].append(rel_str)
                    elif item_path.is_file():
                        if entry.kind == "file":
                            current_hash = _sha256(item_path)
                            current_mode = f"{stat.S_IMODE(item_path.stat().st_mode):o}"
                            modes_match = int(current_mode, 8) == int(entry.mode, 8)
                            if current_hash == entry.value and modes_match:
                                result["unchanged"].append(rel_str)
                            else:
                                result["restore"].append(rel_str)
                        else:
                            result["restore"].append(rel_str)
                else:
                    result["delete"].append(rel_str)

    for entry in snapshot.entries:
        if entry.path not in found_paths:
            result["create"].append(entry.path)

    for key in result:
        result[key].sort()

    return result


def _has_reparse_component(root: Path, path_str: str) -> bool:
    rel = Path(path_str)
    if rel.is_absolute() or ".." in rel.parts:
        return False
    cur = root
    for part in rel.parts:
        cur = cur / part
        if os.path.lexists(cur) and workspace_snapshot.is_reparse_point(cur):
            return True
    return False


def apply(
    root: Path,
    snapshot: Snapshot,
    *,
    delete_new: bool = False,
) -> dict[str, int]:
    """Put the captured content back.

    Without delete_new, files the worker created are reported but kept: deleting
    is destructive and the operator opts into it by name.
    """
    root_path = root if isinstance(root, pathlib.Path) else Path(root)
    abs_root = root_path.resolve()

    store_files = abs_root / RESTORE_DIR / snapshot.run_id / "files"
    if (
        not store_files.is_dir()
        and (snapshot.root / RESTORE_DIR / snapshot.run_id / "files").is_dir()
    ):
        store_files = snapshot.root / RESTORE_DIR / snapshot.run_id / "files"
    legacy_store = store_files.is_dir()

    planned = plan(root_path, snapshot)
    entries_by_path: dict[str, Entry] = {e.path: e for e in snapshot.entries}

    write_ops = [("restore", path_str) for path_str in planned["restore"]] + [
        ("create", path_str) for path_str in planned["create"]
    ]
    for _, path_str in write_ops:
        if not _has_reparse_component(root_path, path_str):
            _verify_safe_path(root_path, path_str)
    if delete_new:
        for path_str in planned["delete"]:
            if not _has_reparse_component(root_path, path_str):
                _verify_safe_path(root_path, path_str)

    restored_count = 0
    created_count = 0
    skipped_count = 0

    for op_kind, path_str in write_ops:
        entry = entries_by_path[path_str]
        target = root_path / path_str
        if _has_reparse_component(root_path, path_str):
            print(f"[restore] refusing to write through a reparse point: {path_str}")
            skipped_count += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if entry.kind == "file":
            compressed_blob = False
            found = _existing_blob(abs_root, entry.value)
            if found is None:
                found = _existing_blob(snapshot.root.resolve(), entry.value)
            if found is not None:
                source, compressed_blob = found
            elif legacy_store:
                source = store_files / path_str
                if not source.is_file():
                    raise FileNotFoundError(f"Restore store file missing: {source}")
            else:
                raise FileNotFoundError(
                    "Restore blob missing: "
                    f"{_compressed_blob_path(abs_root, entry.value)}"
                )
            if target.is_symlink() or target.is_file():
                target.unlink(missing_ok=True)
            if compressed_blob:
                _write_decompressed_blob(source, target)
            else:
                shutil.copyfile(source, target)
            try:  # noqa: SIM105
                os.chmod(target, int(entry.mode, 8))
            except OSError:
                pass
        elif entry.kind == "link":
            if target.is_symlink() or target.is_file():
                target.unlink(missing_ok=True)
            os.symlink(entry.value, target)
        if op_kind == "restore":
            restored_count += 1
        else:
            created_count += 1

    deleted_count = 0
    if delete_new:
        for path_str in planned["delete"]:
            if _has_reparse_component(root_path, path_str):
                continue
            target = root_path / path_str
            if target.is_symlink() or target.is_file():
                target.unlink(missing_ok=True)
                deleted_count += 1

    return CountsDict(
        restore=restored_count,
        create=created_count,
        delete=deleted_count,
        unchanged=len(planned["unchanged"]),
        skipped=skipped_count,
    )


def prune(root: Path, keep: int = 5) -> list[str]:
    """Delete the oldest snapshots beyond `keep`; return what was removed. This is
    the only function here that deletes, and it only deletes inside RESTORE_DIR.
    """
    root_path = root if isinstance(root, pathlib.Path) else Path(root)
    restore_base = (root_path / RESTORE_DIR).resolve()
    if not restore_base.is_dir():
        return []
    snapshots = list_snapshots(root_path)
    if len(snapshots) <= keep:
        return []
    to_remove = snapshots[keep:]
    removed: list[str] = []
    for run_id in to_remove:
        target = (restore_base / run_id).resolve()
        if not target.is_relative_to(restore_base):
            continue
        if target.is_dir():
            shutil.rmtree(target)
            removed.append(run_id)
    return removed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="restore.py",
        description="Workspace capture and byte-for-byte restore.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_capture = subparsers.add_parser("capture", help="Capture files under directory")
    p_capture.add_argument(
        "--directory", required=True, type=Path, help="Directory to capture"
    )
    p_capture.add_argument(
        "--root", default=Path("."), type=Path, help="Workspace root"
    )
    p_capture.add_argument(
        "--max-bytes",
        default=DEFAULT_MAX_BYTES,
        type=int,
        help="Maximum bytes to capture",
    )

    p_list = subparsers.add_parser("list", help="List captured snapshots")
    p_list.add_argument("--root", default=Path("."), type=Path, help="Workspace root")

    p_show = subparsers.add_parser("show", help="Show snapshot details")
    p_show.add_argument("run_id", help="Snapshot run ID")
    p_show.add_argument("--root", default=Path("."), type=Path, help="Workspace root")

    p_apply = subparsers.add_parser("apply", help="Apply snapshot to workspace")
    p_apply.add_argument("run_id", help="Snapshot run ID")
    p_apply.add_argument("--root", default=Path("."), type=Path, help="Workspace root")
    p_apply.add_argument("--yes", action="store_true", help="Execute restore")
    p_apply.add_argument(
        "--delete-new",
        action="store_true",
        help="Delete new files created after capture",
    )

    p_prune = subparsers.add_parser("prune", help="Prune old snapshots")
    p_prune.add_argument("--root", default=Path("."), type=Path, help="Workspace root")
    p_prune.add_argument(
        "--keep", default=5, type=int, help="Number of snapshots to keep"
    )

    p_compress = subparsers.add_parser(
        "compress", help="Compress legacy raw blobs in place"
    )
    p_compress.add_argument(
        "--root", default=Path("."), type=Path, help="Workspace root"
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "capture":
        snap = capture(args.root, args.directory, max_bytes=args.max_bytes)
        print(
            f"Captured snapshot {snap.run_id} ({len(snap.entries)} entries, partial={snap.partial})"
        )
        return 0
    elif args.subcommand == "list":
        for snap_id in list_snapshots(args.root):
            print(snap_id)
        return 0
    elif args.subcommand == "show":
        snap = load(args.root, args.run_id)
        print(f"Run ID: {snap.run_id}")
        print(f"Root: {snap.root}")
        print(f"Directory: {snap.directory}")
        print(f"Created: {snap.created}")
        print(f"Partial: {snap.partial}")
        print(f"Entries ({len(snap.entries)}):")
        for entry in snap.entries:
            print(
                f"  [{entry.kind}] {entry.path} ({entry.size} bytes, mode {entry.mode})"
            )
        return 0
    elif args.subcommand == "apply":
        snap = load(args.root, args.run_id)
        p = plan(args.root, snap)
        if not args.yes:
            print(f"Plan for snapshot {snap.run_id}:")
            for key in ("restore", "create", "delete", "unchanged"):
                print(f"  {key} ({len(p[key])}):")
                for item in p[key]:
                    print(f"    {item}")
            return 0
        counts = apply(args.root, snap, delete_new=args.delete_new)
        print(f"Applied snapshot {snap.run_id}:")
        for key, val in counts.items():
            print(f"  {key}: {val}")
        return 0
    elif args.subcommand == "prune":
        removed = prune(args.root, keep=args.keep)
        print(f"Pruned {len(removed)} snapshots:")
        for r in removed:
            print(f"  {r}")
        return 0
    elif args.subcommand == "compress":
        try:
            result = compress_existing_blobs(args.root)
        except OSError as exc:
            print(f"compress failed: {exc}", file=sys.stderr)
            return 1
        print(
            f"Compressed {result['compressed']} blobs, "
            f"skipped {result['skipped']}, "
            f"mismatched {result['mismatched']} "
            f"({result['bytes_before']} -> {result['bytes_after']} bytes)"
        )
        for path in result["mismatched_paths"]:
            print(f"  mismatched blob skipped: {path}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
