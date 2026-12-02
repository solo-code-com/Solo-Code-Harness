#!/usr/bin/env python3
"""skills_engine.py - publish the .kilo/skill library to a vendor-neutral tree.

Why: the library used to ship only as `.claude/skills/`, an engine-shaped path
that disappears when that engine does. `.agents/skills/` is the location
OpenCode reads and no single CLI owns.

Text files are normalised to exactly one trailing newline: the repository''s own
end-of-file hook rejects anything else, so a verbatim copy would turn every
regeneration into a hook failure.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import workspace_snapshot  # noqa: E402

TEXT_SUFFIXES = frozenset(
    {".md", ".txt", ".py", ".json", ".yml", ".yaml", ".sh", ".ps1", ".js", ".ts"}
)


def _normalized(rel: Path, data: bytes) -> bytes:
    """Bytes as the repository''s hooks expect them."""
    if rel.suffix.lower() in TEXT_SUFFIXES:
        return data.rstrip(b"\n") + b"\n"
    return data


def _blocked(dst: Path) -> bool:
    """True when `dst` or an ancestor is a reparse point, or a file where a dir belongs.

    A junction resolves to content outside the repository: writing through it
    publishes generated files to a directory this repository does not own, and
    `shutil.rmtree` on one raises `OSError: Cannot call rmtree on a symbolic
    link`, which took down the whole `--if-stale` run with a traceback instead of
    reporting the junction.
    """
    current = dst
    ancestry = [current, *current.parents]
    for path in ancestry:
        if workspace_snapshot.is_reparse_point(path):
            return True
    return dst.exists() and not dst.is_dir() and not dst.is_symlink()


def copy_tree_if_changed(src: Path, dst: Path) -> list[Path]:
    """Synchronize a directory without rewriting an identical tree.

    Returns every destination file the mirror owns, whether or not this
    call had to write it: ownership is what the generator is responsible
    for, not what it happened to change.

    Nothing is written when `dst` is behind a junction: the files return as
    owned so the caller can still see what it is responsible for, and the
    manifest reports the junction as blocked rather than vouching for content
    it cannot see.
    """
    if _blocked(dst):
        print(f"  [SKIP] {dst.name}/ (reparse point or file, not a writable dir)")
        # Declare the paths without resolving them: resolving would walk the
        # junction, which is the whole thing being refused.
        return [
            dst / path.relative_to(src) for path in src.rglob("*") if path.is_file()
        ]
    source_paths = {path.relative_to(src) for path in src.rglob("*")}
    source_files = {
        path.relative_to(src): _normalized(path.relative_to(src), path.read_bytes())
        for path in src.rglob("*")
        if path.is_file()
    }
    owned = [dst / rel for rel in sorted(source_files)]
    if dst.is_dir():
        destination_paths = {path.relative_to(dst) for path in dst.rglob("*")}
        destination_files = {
            path.relative_to(dst): path.read_bytes()
            for path in dst.rglob("*")
            if path.is_file()
        }
        if destination_paths == source_paths and destination_files == source_files:
            return owned
    if dst.exists():
        if dst.is_dir():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    dst.mkdir(parents=True, exist_ok=True)
    for rel, data in source_files.items():
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return owned


def generate(
    kilo_root: Path,
    dst_root: Path,
    *,
    skip_names: set[str] | None = None,
    owned: set[Path] | None = None,
) -> int:
    """Copy .kilo/skill/* into ``dst_root/skills`` and report the count.

    `owned` receives every mirrored file, so the caller can record what
    this run is responsible for instead of guessing from the disk.

    A mirrored skill whose source is gone is PRUNED. Leaving it behind made an
    ordinary `rm -rf .kilo/skill/<name>` permanently poison every later run: the
    manifest dropped the entry because nothing declared it, `strays()` then found
    the leftover file under a mirror directory, and `--if-stale` exited 1 with no
    way to clear it short of deleting the file by hand.
    """
    src_dir = kilo_root / "skill"
    dst_dir = dst_root / "skills"
    if not src_dir.is_dir():
        print(f"[ERROR] Source skill directory not found: {src_dir}")
        return 1
    skip_names = skip_names or set()
    dst_dir.mkdir(parents=True, exist_ok=True)
    expected = {
        p.name for p in src_dir.iterdir() if p.is_dir() and (p / "SKILL.md").is_file()
    }
    copied = 0
    for skill_dir in sorted(p for p in src_dir.iterdir() if p.is_dir()):
        name = skill_dir.name
        if name in skip_names:
            print(f"  [SKIP] skills/{name} (skip list)")
            continue
        if not (skill_dir / "SKILL.md").is_file():
            print(f"  [SKIP] skills/{name} (no SKILL.md)")
            continue
        mirrored = copy_tree_if_changed(skill_dir, dst_dir / name)
        if owned is not None:
            owned.update(mirrored)
        copied += 1
    for existing in sorted(p for p in dst_dir.iterdir() if p.is_dir()):
        if existing.name in expected or _blocked(existing):
            continue
        shutil.rmtree(existing)
        print(f"  [PRUNE] skills/{existing.name}/ (no source skill)")
    print(f"Skills generated at {dst_dir}: {copied}")
    return 0
