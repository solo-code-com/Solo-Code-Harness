#!/usr/bin/env python3
"""
Mirror Manifest - detect a damaged or stale generated mirror
===========================================================

The engine mirrors are generated from .kilo/ and NOT tracked: only this manifest
is, and it records the sha256 of every file a generator OWNS plus the sha256 of
every source it reads, so a damaged or partially deleted mirror is detected and
rebuilt from .kilo/ without a human having to notice by hand.

Ownership is declared, never inferred
-------------------------------------
A generator reports the exact paths it is responsible for on this run, as a set
of absolute paths. The manifest is those paths and their digests, nothing else.

The first cut inferred ownership from a before/after snapshot of the disk
instead, and three review rounds found the same defect each time:

- a file written only in part (a .gemini skill's body, its frontmatter
  preserved) looked like a file the generator had not written, so a corrupted
  frontmatter was recorded as the truth;
- a file the generator PRUNED stayed in the record forever, so deleting one
  source left every later run reporting it as missing;
- a file that already existed when the generator first wrote it was called a
  stray, so a new skill could never enter the record.

Those are not missing rules. They are the question "who owns this path?"
answered by a delta, and a delta cannot answer it. A generator can.

What a run does
---------------
ensure() always runs the generator -- it is idempotent, so a clean tree is not
rewritten -- and then compares the pre-run disk state of every recorded path the
generator still declares against what was recorded. Damage is named on the run
that finds it even when the rebuild repaired it: silence there would leave no
trace that anything ever went wrong.

A recorded path the generator no longer declares is dropped. The source was
deleted and the engine pruned the mirror, which is the repair; keeping the entry
is what made F2 permanent. A file on disk under a mirror directory that nothing
declares is reported as unexpected, which is the backstop for a generator that
stops producing a file it should still produce.

Paths are read without following a symlink or an NTFS junction: hashing through
one records content from outside the repository as if it were generated.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess  # noqa: S404 - fixed git argv, no shell
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
for _entry in (str(TOOLS_DIR.parent), str(TOOLS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

try:
    from tools import workspace_snapshot
except ImportError:
    import workspace_snapshot

MANIFEST_PATH = Path(".kilo/mirror-manifest.json")

# Trees a generator writes from `.kilo/`, so this repo does not track them.
# `deploy.py` strips these rules when it merges .gitignore into a target (a
# target has no generator and must track what it receives), and
# `bench_garden.py` copies them into its throwaway tree because `git ls-files`
# cannot see them. One tuple, so the three uses cannot drift apart.
GENERATED_MIRROR_IGNORES = (
    ".agents/skills/",
    ".gemini/antigravity/agents/",
    ".gemini/antigravity/instruction/",
    ".gemini/antigravity/skills/",
    ".opencode/agents/",
    ".opencode/commands/",
    ".opencode/skills/",
    ".opencode/opencode.json",
)

SCHEMA = 3

# Four states, not two. Collapsing "absent" and "unreadable" into one is how a
# corrupt manifest becomes permission to forget every entry it held: the caller
# sees None, assumes a fresh clone, and adopts whatever is on disk.
STATE_OK = "ok"  # parsed, this schema, both maps well-formed
STATE_MISSING = "missing"  # no file at all: a clone that never built one
STATE_CORRUPT = "corrupt"  # present but unreadable, wrong shape, or wrong types
STATE_STALE = "stale"  # readable, another schema: re-record, never trust it

# The `.kilo/` subtrees a generator actually reads, so an edit under one of them
# can explain a mirror digest moving. The trees deliberately left out are
# memory, state, logs, hooks, plans, templates, mcp-configs and hookify: no
# generator reads them, so tracking them would report every memory or log write
# as a stale mirror.
SOURCES: tuple[str, ...] = (
    ".kilo/agents",
    ".kilo/command",
    ".kilo/instruction",
    ".kilo/skill",
    ".kilo/prompts",
    ".kilo/orchestrators",
    ".kilo/workflows",
)

# The directories that may only contain generated files. Stray detection walks
# these and nothing else. `.gemini/antigravity/handoff/` and `/knowledge/` hold a
# Gemini session's working files, and `.opencode/plugins/` is hand-written, so
# scanning a whole engine tree reported a normal delegation plan as damage.
MIRROR_DIRS: tuple[str, ...] = (
    ".opencode/agents",
    ".opencode/commands",
    ".opencode/skills",
    ".agents/skills",
    ".gemini/antigravity/agents",
    ".gemini/antigravity/instruction",
    ".gemini/antigravity/skills",
)

DAMAGE_PREFIXES: tuple[str, ...] = (
    "manifest corrupt: ",
    "changed: ",
    "missing: ",
    "unexpected: ",
)


def _digest(path: Path) -> str:
    """Return the sha256 hex digest of a file's bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel(root: Path, path: Path) -> str:
    """Return `path` as a root-relative POSIX string."""
    return Path(path).relative_to(root).as_posix()


def _owned_rels(root: Path, owned: Iterable[Path]) -> set[str]:
    """Return the root-relative form of every declared path that is under root."""
    rels: set[str] = set()
    for path in owned:
        try:
            rels.add(_rel(root, path))
        except ValueError:
            continue
    return rels


def _blocked(root: Path, path: Path) -> str | None:
    """Return the root-relative prefix that stops `path` being a real path.

    A junction anywhere on the way, or a plain file where a directory belongs,
    means nothing below it may be read: a junction resolves to content outside
    the root, and the record must never vouch for a file it cannot see.
    """
    try:
        parts = Path(path).relative_to(root).parts
    except ValueError:
        return Path(path).as_posix()
    current = Path(root)
    for index, part in enumerate(parts):
        current = current / part
        if workspace_snapshot.is_reparse_point(current):
            return _rel(root, current)
        if index < len(parts) - 1 and current.exists() and not current.is_dir():
            return _rel(root, current)
    return None


def _walk_files(base: Path) -> tuple[list[Path], list[Path]]:
    """Return (files, blocked) under `base`, never crossing a reparse point.

    `os.walk(followlinks=False)` does not stop at a Windows junction, which
    still looks like a directory to it, so every directory is checked as well.
    Measured, a junction under a mirror made a plain rglob hash the target and
    report "unexpected: .opencode/junc/secret.txt".
    """
    files: list[Path] = []
    blocked: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        here = Path(dirpath)
        walkable: list[str] = []
        for name in dirnames:
            sub = here / name
            if workspace_snapshot.is_reparse_point(sub):
                blocked.append(sub)
                continue
            walkable.append(name)
        dirnames[:] = walkable
        for name in filenames:
            path = here / name
            if workspace_snapshot.is_reparse_point(path):
                blocked.append(path)
                continue
            files.append(path)
    return files, blocked


def collect_sources(root: Path) -> dict[str, str]:
    """Hash every file under the tracked `.kilo/` subtrees, keyed root-relative.

    Keys are POSIX paths and the mapping is sorted. A subtree that does not
    exist contributes nothing; a project need not use every tree. A junction is
    never followed, because hashing through one records content from outside the
    repository as if it were a source.
    """
    root = Path(root)
    entries: dict[str, str] = {}
    for subtree in SOURCES:
        base = root / subtree
        if _blocked(root, base) is not None or not base.is_dir():
            continue
        found, _ = _walk_files(base)
        for path in found:
            entries[_rel(root, path)] = _digest(path)
    return dict(sorted(entries.items()))


def owned_hashes(root: Path, owned: Iterable[Path]) -> tuple[dict[str, str], list[str]]:
    """Return (digests of the declared files that exist, blocked prefixes).

    A path the generator declared but did not produce is absent from the map,
    and the caller reports it as missing: a declared file that is not there is
    the one thing the rebuild was supposed to prevent.
    """
    root = Path(root)
    digests: dict[str, str] = {}
    blocked: list[str] = []
    for path in sorted({Path(p) for p in owned}, key=lambda p: p.as_posix()):
        hit = _blocked(root, path)
        if hit is not None:
            blocked.append(hit)
            continue
        if path.is_file():
            digests[_rel(root, path)] = _digest(path)
    return dict(sorted(digests.items())), sorted(set(blocked))


def strays(root: Path, owned: set[str]) -> list[str]:
    """Return files under a mirror directory that no generator declared."""
    root = Path(root)
    found: list[str] = []
    for rel_dir in MIRROR_DIRS:
        base = root / rel_dir
        hit = _blocked(root, base)
        if hit is not None:
            found.append(hit)
            continue
        if not base.exists():
            continue
        if not base.is_dir():
            found.append(rel_dir)
            continue
        files, blocked = _walk_files(base)
        found.extend(_rel(root, path) for path in blocked)
        for path in files:
            rel = _rel(root, path)
            if rel not in owned:
                found.append(rel)
    return sorted(set(found))


def _manifest_state(root: Path) -> tuple[str, dict[str, dict[str, str]] | None]:
    """Return (state, maps) so callers can tell absent from corrupt.

    "missing" is a clone that never built a manifest; the generator's output is
    the only baseline that exists, so recording it is honest. "corrupt" is a
    manifest that exists and cannot be trusted: a bad merge, a truncated write,
    the wrong types. That must NOT become a fresh start, because a fresh start
    records whatever is on disk, including whatever damaged the tree.

    "stale" is a readable manifest written by another schema. Its entries are
    not comparable with this code, so they are re-recorded from a fresh run --
    but the envelope itself still proves the file was meant to be a manifest, so
    refusing forever (with `git checkout` restoring the same old schema) would
    be a dead end.
    """
    target = Path(root) / MANIFEST_PATH
    if not target.exists():
        return STATE_MISSING, None
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return STATE_CORRUPT, None
    try:
        data = json.loads(text)
    except ValueError:
        return STATE_CORRUPT, None
    if not isinstance(data, dict):
        return STATE_CORRUPT, None
    schema = data.get("schema")
    # `type(schema) is int` because True == 1 in Python: a manifest whose schema
    # is the bare `true` must not be read as schema 1.
    if type(schema) is not int:
        return STATE_CORRUPT, None
    if schema != SCHEMA:
        return STATE_STALE, None
    maps: dict[str, dict[str, str]] = {}
    for key in ("sources", "files"):
        value = data.get(key)
        if not isinstance(value, dict):
            return STATE_CORRUPT, None
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            return STATE_CORRUPT, None
        maps[key] = dict(value)
    return STATE_OK, maps


def _read_manifest(root: Path) -> dict[str, dict[str, str]] | None:
    """Return both maps, or None for absent, corrupt or stale.

    Kept for callers that only need "is there something to compare against";
    callers that write must use _manifest_state() instead, because they have to
    treat corrupt differently from absent.
    """
    return _manifest_state(root)[1]


def read(root: Path) -> dict[str, str] | None:
    """Return the recorded mirror digests, or None when the manifest is unusable.

    A manifest this code cannot trust must behave like a missing one, so the
    caller regenerates instead of believing it.
    """
    maps = _read_manifest(root)
    return None if maps is None else maps["files"]


def manifest_state(root: Path) -> str:
    """Return the STATE_* constant for this tree's manifest."""
    return _manifest_state(root)[0]


def _git_quiet(root: Path, *args: str) -> bool:
    """True when `git <args>` exits 0; False on any failure, never raises."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed git argv, no shell
            ["git", *args],  # noqa: S607 - "git" from PATH is intended
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, ValueError):
        return False
    return completed.returncode == 0


def _manifest_is_tracked(root: Path) -> bool:
    """True when git knows the manifest, so an absent one was deleted.

    A repo that tracks the manifest always has it after a clone. If it is gone
    anyway it was deleted or replaced, and treating that as a first run records
    whatever is on disk, including the file that replaced it. A project that
    never committed a manifest is untracked, and that one is a genuine first run.

    Both the index and HEAD are asked: `git ls-files` sees only the index, so a
    staged `git rm` made a tracked manifest look like a manifest nobody had ever
    committed -- exactly the case that must be refused.
    """
    rel = MANIFEST_PATH.as_posix()
    return _git_quiet(root, "ls-files", "--error-unmatch", "--", rel) or _git_quiet(
        root, "cat-file", "-e", f"HEAD:{rel}"
    )


def write(
    root: Path, files: dict[str, str], sources: dict[str, str] | None = None
) -> int:
    """Write the manifest atomically, with sorted keys and a trailing newline.

    Both maps are written, so a caller that only rewrites the mirror digests
    still records the current source state. Returns 0, or 1 when the write
    failed: a PermissionError must not escape and take down the wrapper that
    called ensure().
    """
    target = root / MANIFEST_PATH
    if sources is None:
        sources = collect_sources(root)
    payload = (
        json.dumps(
            {
                "schema": SCHEMA,
                "sources": dict(sorted(sources.items())),
                "files": dict(sorted(files.items())),
            },
            indent=2,
        )
        + "\n"
    )
    tmp: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # newline="\n": .gitattributes requires eol=lf, and the default Windows
        # translation would write CRLF and leave the manifest dirty.
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=".mirror-manifest-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            tmp = Path(handle.name)
        os.replace(tmp, target)
        tmp = None
        return 0
    except OSError as exc:
        reason = exc.strerror or str(exc)
        print(f"[WARN] could not write {target}: {reason}", file=sys.stderr)
        return 1
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


def _damage(lines: list[str]) -> list[str]:
    """Keep only the lines that mean damage, including a corrupt manifest.

    A manifest that exists and cannot be read is damage like any other: diff()
    answers "is this tree trustworthy", and a manifest nobody can parse cannot
    answer yes. Dropping the line made diff() return [] for a corrupt manifest.
    """
    return [
        line
        for line in lines
        if line == "manifest missing" or line.startswith(DAMAGE_PREFIXES)
    ]


def _pre_snapshot(root: Path, recorded: dict[str, str]) -> dict[str, str | None]:
    """Digest every recorded path as it is BEFORE the generator runs.

    The pair (recorded digest, pre-run digest) is the only evidence that a file
    was damaged and this run repaired it. It is never used to decide ownership:
    the generator declares that, and a delta cannot answer it.
    """
    snapshot: dict[str, str | None] = {}
    for rel in recorded:
        path = Path(root) / rel
        if _blocked(root, path) is not None or not path.is_file():
            snapshot[rel] = None
        else:
            snapshot[rel] = _digest(path)
    return snapshot


def _under(rel: str, prefix: str) -> bool:
    """True when `rel` is `prefix` or lives inside it."""
    return rel == prefix or rel.startswith(prefix + "/")


def _diagnose(root: Path, owned: Iterable[Path], recorded: dict[str, str]) -> list[str]:
    """Return one line per reason the declared files do not match the record."""
    root = Path(root)
    owned_paths = sorted({Path(p) for p in owned}, key=lambda p: p.as_posix())
    digests, blocked = owned_hashes(root, owned_paths)
    lines: list[str] = []
    for rel in sorted(_owned_rels(root, owned_paths)):
        if any(_under(rel, prefix) for prefix in blocked):
            continue
        if rel not in digests:
            lines.append(f"missing: {rel}")
            continue
        if recorded.get(rel) not in (None, digests[rel]):
            lines.append(f"changed: {rel}")
    lines.extend(
        f"unexpected: {rel}" for rel in strays(root, _owned_rels(root, owned_paths))
    )
    return lines


def staleness(root: Path, owned: Iterable[Path]) -> list[str]:
    """Return one sorted line per reason the mirrors cannot be trusted.

        "manifest missing"          no manifest at all (a clone that never built one)
        "manifest corrupt: <path>"  a manifest that exists and cannot be parsed
        "manifest schema: <path>"   a manifest written by another schema
        "source changed: <path>"    a tracked source moved or disappeared
        "missing: <path>"           a declared mirror file is not on disk
        "changed: <path>"           a declared mirror file's digest moved
        "unexpected: <path>"        a path under a mirror that nothing declared

    Damage is reported even when a source also changed: a legitimate edit leaves
    the mirror untouched until a generator runs, so it cannot make "changed"
    fire, and an earlier cut that suppressed both lines whenever any source moved
    hid a deleted mirror file completely.
    """
    root = Path(root)
    state, manifest = _manifest_state(root)
    if state == STATE_MISSING:
        return ["manifest missing"]
    if state == STATE_STALE:
        return [f"manifest schema: {MANIFEST_PATH.as_posix()}"]
    if state == STATE_CORRUPT or manifest is None:
        return [f"manifest corrupt: {MANIFEST_PATH.as_posix()}"]

    recorded = manifest["sources"]
    sources = collect_sources(root)
    lines = [
        f"source changed: {rel}"
        for rel in sorted(set(recorded) | set(sources))
        if recorded.get(rel) != sources.get(rel)
    ]
    lines.extend(_diagnose(root, owned, manifest["files"]))
    return sorted(lines)


def diff(root: Path, owned: Iterable[Path]) -> list[str]:
    """Return only the damage staleness() found, never a moved source."""
    return _damage(staleness(root, owned))


def ensure(root: Path, regenerate: Callable[[], int], owned: set[Path]) -> int:
    """Regenerate, then report and record what this run found.

    Returns 0 and prints nothing when nothing was wrong: this runs on every
    wrapper start. The generator always runs -- it is idempotent, so a clean tree
    is not rewritten -- because the owned set is what it declares, and asking it
    is cheaper and more honest than inferring ownership from the disk.

    A recorded path the generator still declares and this run had to repair is
    damage: it is named on the run that found it, even though the tree is clean
    afterwards. A recorded path the generator no longer declares is dropped
    silently: the source was deleted and the engine pruned the mirror.

    A corrupt manifest is refused rather than replaced: replacing it records
    whatever is on disk, including the damage that broke the tree in the first
    place. A manifest git tracks but the tree does not hold is the same case --
    it was deleted, not never created -- so it is refused too. Neither an absent
    nor an older-schema manifest is refused, because both are re-recorded from a
    fresh run rather than from anything the old file claimed.
    """
    root = Path(root)
    state, manifest = _manifest_state(root)
    if state == STATE_CORRUPT:
        print(
            f"[WARN] {MANIFEST_PATH.as_posix()} exists but cannot be read; "
            "restore it with `git checkout -- "
            f"{MANIFEST_PATH.as_posix()}` and run again. Not regenerating.",
            file=sys.stderr,
        )
        return 1
    if state == STATE_MISSING and _manifest_is_tracked(root):
        print(
            f"[WARN] {MANIFEST_PATH.as_posix()} is tracked by git but missing from "
            "this tree; restore it with `git checkout -- "
            f"{MANIFEST_PATH.as_posix()}` and run again. Not regenerating.",
            file=sys.stderr,
        )
        return 1

    recorded = manifest["files"] if manifest is not None else {}
    before = _pre_snapshot(root, recorded)

    owned.clear()
    rc = regenerate()
    if rc:
        print(f"[WARN] Mirrors are incomplete: regenerate exited {rc}", file=sys.stderr)
        return rc

    owned_paths = sorted({Path(p) for p in owned}, key=lambda p: p.as_posix())
    owned_rels = _owned_rels(root, owned_paths)
    digests, blocked = owned_hashes(root, owned_paths)

    damage: list[str] = []
    if manifest is not None:
        for rel in sorted(recorded):
            if rel not in owned_rels:
                # No generator declares this path any more: the source was
                # deleted and the engine pruned the mirror. Dropping the entry IS
                # the repair; keeping it made every later run fail forever.
                continue
            seen = before[rel]
            if seen is None:
                damage.append(f"missing: {rel}")
            elif seen != recorded[rel]:
                damage.append(f"changed: {rel}")
    damage.extend(f"unexpected: {rel}" for rel in blocked)
    for rel in strays(root, owned_rels):
        if rel not in blocked:
            damage.append(f"unexpected: {rel}")

    code = write(root, digests, collect_sources(root))
    if manifest is None:
        if state == STATE_STALE:
            print(
                f"[WARN] {MANIFEST_PATH.as_posix()} uses another schema: rebuilt it "
                "from this run.",
                file=sys.stderr,
            )
        else:
            print(
                "[WARN] No mirror manifest existed: created one from the "
                "regenerated tree.",
                file=sys.stderr,
            )
    for problem in sorted(set(damage)):
        print(f"[WARN] {problem}", file=sys.stderr)
    remaining = _damage(staleness(root, owned_paths))
    for problem in remaining:
        print(f"[WARN] still {problem}", file=sys.stderr)
    if code:
        return code
    if damage or remaining or manifest is None:
        return 1
    return 0
