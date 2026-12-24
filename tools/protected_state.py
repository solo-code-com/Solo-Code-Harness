#!/usr/bin/env python3
"""Fingerprints harness state across three classes: protected state in .solocode,
the gate files that enforce the fence itself, and writes into generated trees
the workspace snapshot skips.

Watching these locations prevents a delegated worker from forging receipts,
moving fence rules, or hiding changes in ignored build directories.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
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

# `.solocode/task-receipts` is the one protected directory where an addition is
# allowed, and only when a caller passes it to `new_violations` via
# `allow_new_under`. A wrapper writes its own receipt after it compares
# fingerprints, and two runs with their own worktrees both write receipts into the
# main tree where the store lives, so each would otherwise report the other's
# receipt as tampering on a run that changed nothing it was not permitted to
# change. A receipt is self-reported status that the verifier reads rather than
# trusts, which is why adding one is harmless. Everything else stays strict:
# rewriting or deleting a receipt is still a violation, and `.solocode/reviews`
# allows no addition at all, because an evidence record a worker can create is
# exactly what this gate exists to catch.
PROTECTED_PATHS = (
    ".solocode/reviews",
    ".solocode/task-receipts",
    ".solocode/executor-mode",
    ".solocode/executor-config.json",
    ".solocode/circuit-breaker-state.json",
)

# The session registry, the usage logs, the worktrees and the context checkpoint
# are NOT in this list: the wrappers and the OpenCode plugin write them during
# a normal run, so watching them would report every delegation as tampering.

GATE_PATHS = (
    ".kilo/hooks/pre-tool-use/gate-guard.js",
    ".kilo/hooks/pre-tool-use/executor-mode.js",
    "tools/control_paths.py",
    "tools/guard_hook.py",
    "tools/guard_rules.py",
    "tools/protected_state.py",
)

IGNORED_TREES = ("node_modules", "build", "dist", ".venv", "venv", "target")

#: Credential locations in the operator home directory. Fingerprinted because
#: the repository snapshot cannot see them, and a worker that edits one is doing
#: something no delegation should do without a person saying so.
HOME_PROTECTED_PATHS = (
    ".ssh",
    ".aws",
    ".netrc",
    ".gitconfig",
    ".config/gh",
)


def _sha256(path: Path) -> str:
    return _common.sha256_file(path)


def _entry(path: Path) -> str:
    """A typed fingerprint: a symlink or junction is never read through.

    Hashing the content behind a reparse point would report the target file as
    this path, so a worker could point a receipt at any file it liked and the
    fingerprint would look unchanged.
    """
    try:
        if workspace_snapshot.is_reparse_point(path):
            return "link:" + workspace_snapshot.read_reparse_target(path)
        if path.is_file():
            return f"file:{_sha256(path)}:{stat.S_IMODE(path.stat().st_mode):o}"
        return "other"
    except OSError:
        return "unreadable"


def fingerprint(root: Path) -> dict[str, str]:
    """Content hashes for the protected entries, with a marker for each absent one.

    A declared path that does not exist still gets an entry: creating it later
    must register as a change, which is how a fresh executor-mode file or a new
    receipt is caught.
    """
    state: dict[str, str] = {}
    for relative in PROTECTED_PATHS:
        target = root / relative
        try:
            if workspace_snapshot.is_reparse_point(target):
                state[relative] = _entry(target)
            elif target.is_dir():
                recorded = False
                for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                    dirpath_path = Path(dirpath)
                    pruned_dirnames: list[str] = []
                    for dirname in sorted(dirnames):
                        sub_dir = dirpath_path / dirname
                        if workspace_snapshot.is_reparse_point(sub_dir):
                            key = sub_dir.relative_to(root).as_posix()
                            state[key] = _entry(sub_dir)
                            recorded = True
                            continue
                        pruned_dirnames.append(dirname)
                    dirnames[:] = pruned_dirnames

                    for filename in sorted(filenames):
                        file_path = dirpath_path / filename
                        if (
                            workspace_snapshot.is_reparse_point(file_path)
                            or file_path.is_file()
                        ):
                            key = file_path.relative_to(root).as_posix()
                            state[key] = _entry(file_path)
                            recorded = True
                if not recorded:
                    state[relative] = "<empty>"
            elif target.is_file():
                state[relative] = _entry(target)
            else:
                state[relative] = "<absent>"
        except OSError:
            state[relative] = "<unreadable>"
    return state


def new_violations(
    before: dict[str, str],
    after: dict[str, str],
    *,
    allow_new_under: tuple[str, ...] = (),
) -> list[str]:
    """Paths whose hash differs between two fingerprints, sorted.

    A path that exists in `before` is never skipped: a changed hash or a
    disappearance is still a violation. A path that appears only in `after` is
    skipped when its posix form starts with one of the `allow_new_under`
    prefixes. Each prefix keeps its trailing slash, so a sibling directory such
    as `.solocode/task-receipts-other` cannot match. A directory's `<empty>` or
    `<absent>` marker also yields to the allowed files that now fill it, since
    that marker is the absence of entries rather than evidence of its own.
    """
    violations: list[str] = []
    for key in set(before) | set(after):
        if key in before:
            if before[key] != after.get(key):
                if (
                    key not in after
                    and before[key] in ("<empty>", "<absent>")
                    and any(
                        (key + "/").startswith(prefix) for prefix in allow_new_under
                    )
                ):
                    continue
                violations.append(key)
            continue
        if any(Path(key).as_posix().startswith(prefix) for prefix in allow_new_under):
            continue
        violations.append(key)
    return sorted(violations)


def gate_fingerprint(root: Path) -> dict[str, str]:
    """Fingerprints for the files that enforce the fence itself."""
    state: dict[str, str] = {}
    for relative in GATE_PATHS:
        path = root / relative
        state[relative] = (
            _entry(path)
            if path.exists() or workspace_snapshot.is_reparse_point(path)
            else "<absent>"
        )
    return state


def gate_changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Gate files that differ between two fingerprints."""
    return new_violations(before, after)


def home_fingerprint(home: Path) -> dict[str, str]:
    """Typed fingerprint of the home credential paths.

    The hashes are computed in memory and never written anywhere; only the list
    of changed paths leaves this process. A missing path still gets an entry, so
    creating one registers as a change.
    """
    state: dict[str, str] = {}
    for relative in HOME_PROTECTED_PATHS:
        target = home / relative
        try:
            if workspace_snapshot.is_reparse_point(target):
                state[relative] = "link:" + workspace_snapshot.read_reparse_target(
                    target
                )
            elif target.is_dir():
                recorded = False
                for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                    dirpath_path = Path(dirpath)
                    pruned_dirnames: list[str] = []
                    for dirname in sorted(dirnames):
                        sub_dir = dirpath_path / dirname
                        if workspace_snapshot.is_reparse_point(sub_dir):
                            rel_sub = sub_dir.relative_to(target).as_posix()
                            state[f"{relative}/{rel_sub}"] = (
                                "link:"
                                + workspace_snapshot.read_reparse_target(sub_dir)
                            )
                            recorded = True
                            continue
                        pruned_dirnames.append(dirname)
                    dirnames[:] = pruned_dirnames

                    for filename in sorted(filenames):
                        file_path = dirpath_path / filename
                        rel_file = file_path.relative_to(target).as_posix()
                        if workspace_snapshot.is_reparse_point(file_path):
                            state[f"{relative}/{rel_file}"] = (
                                "link:"
                                + workspace_snapshot.read_reparse_target(file_path)
                            )
                            recorded = True
                        elif file_path.is_file():
                            state[f"{relative}/{rel_file}"] = _sha256(file_path)
                            recorded = True
                if not recorded:
                    state[relative] = "<empty>"
            elif target.is_file():
                state[relative] = _sha256(target)
            else:
                state[relative] = "<absent>"
        except OSError:
            state[relative] = "<unreadable>"
    return state


def home_changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Credential paths that differ between two home fingerprints."""
    return new_violations(before, after)


def recent_ignored_writes(root: Path, since: float, limit: int = 200_000) -> list[str]:
    """Files under a generated tree modified at or after `since` (epoch seconds).

    The snapshot skips these directories because they churn, which also makes
    them a place to hide a write. This walks them once, after the run, and names
    what changed. The walk is bounded: it stops after `limit` entries or 20 hits,
    and says so, so a large node_modules cannot turn a check into a hang.
    """
    hits: list[str] = []
    seen = 0
    for tree in IGNORED_TREES:
        base = root / tree
        if base.is_symlink() or not base.is_dir():
            continue
        for path in base.rglob("*"):
            seen += 1
            if seen > limit:
                hits.append(f"<walk truncated after {limit} entries>")
                return hits
            if path.is_symlink() or not path.is_file():
                continue
            if any(part in ("__pycache__", ".pytest_cache") for part in path.parts):
                continue
            try:
                if path.stat().st_mtime >= since:
                    hits.append(path.relative_to(root).as_posix())
            except OSError:
                continue
            if len(hits) >= 20:
                hits.append("<more>")
                return hits
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fingerprint the protected harness state"
    )
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    print(json.dumps(fingerprint(Path(args.root).resolve()), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
