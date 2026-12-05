#!/usr/bin/env python3
"""
control_paths.py — detect a worker that changed the harness fencing it.

A delegation wrapper drives a worker that the harness's own gates never see. Left
alone, "fix the failing test" can become "relax the guard, then fix the test": the
worker edits the very files that constrain it and reports success. This module
names those files so a wrapper can report the run instead of trusting it.

Pure text on purpose. The caller owns `git status --porcelain` and the filesystem;
here only the classification lives, so every rule below is testable without a
repository.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

#: A path listed here is only visible through `git status`, so an entry that git
#: ignores -- notably `.solocode/`, which holds the review receipts -- can never
#: fire from this module. tools/protected_state.py fingerprints those entries
#: instead, and both delegation wrappers run it alongside this check.
#: Repo-relative paths a worker has no business writing. A directory entry ends
#: with "/" and matches as a prefix; every other entry matches exactly, so a
#: stale `.harness.lock.bak` is not read as the lock file itself.
CONTROL_PATHS: tuple[str, ...] = (
    "tools/",
    ".github/scripts/",
    ".kilo/hooks/",
    ".claude/hooks/",
    ".opencode/",
    "opencode.json",
    ".solocode/",
    "AGENTS.md",
    "CLAUDE.md",
    ".mcp.json",
    ".harness.lock",
    ".harness-tier",
)

#: Present together, these mean the root IS this harness repo -- where editing a
#: control path is maintenance, not tampering.
HARNESS_REPO_MARKERS: tuple[str, ...] = (
    ".harness.lock",
    ".kilo/hooks/hooks.json",
    "tools/opencode_delegate.py",
)

#: Porcelain spells a rename as `<old> -> <new>` in the path column.
_RENAME_SEPARATOR = " -> "

#: The escapes git writes inside a quoted path (`quote_c_style`). Octal is
#: handled separately, because it spells a byte rather than one character.
_C_ESCAPES: dict[str, str] = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    '"': '"',
    "\\": "\\",
}


def is_harness_repo(root: Path) -> bool:
    """True when `root` holds every harness marker, False if any is missing."""
    return all((root / marker).exists() for marker in HARNESS_REPO_MARKERS)


def changed_paths(porcelain: str) -> list[str]:
    """Paths named by `git status --porcelain` output, in the order git printed them.

    A rename contributes BOTH names: moving a file out of a control path changes
    that path as surely as writing into it. Porcelain quotes a path holding a
    special character, and the quotes come off so a prefix test still sees
    `tools/` in front of it. The rename split runs BEFORE the quotes come off:
    a quoted name may itself hold the arrow sequence, and splitting the raw
    entry there cuts the name in half and loses the destination.
    """
    paths: list[str] = []
    for line in porcelain.splitlines():
        # Two status columns, one space, then the path.
        if len(line) < 4:
            continue
        paths.extend(_unquote(name) for name in _split_names(line[3:]))
    return paths


def violations_in(paths: list[str]) -> list[str]:
    """Sorted, de-duplicated control paths among already-parsed paths.

    agy reports a changed-path list rather than porcelain text, so the rule
    lives here once instead of being re-implemented per wrapper. A hit is
    reported in its normalised spelling, so `.`-slash and backslash spellings
    of one file come back as the single repo-relative path a wrapper prints.
    """
    return sorted({_normalise(path) for path in paths if _is_control_path(path)})


def violations(porcelain: str) -> list[str]:
    """Sorted, de-duplicated control paths the porcelain output touches."""
    return violations_in(changed_paths(porcelain))


def _split_names(entry: str) -> list[str]:
    """The one or two path tokens in the porcelain path column.

    The rename arrow separates the names only OUTSIDE double quotes, so a
    quoted name holding the arrow sequence stays one token. A quoted path is
    skipped whole and returned still quoted: the caller unquotes after the
    split, because unquoting first puts the arrow back into the text and
    re-creates the very bug this function exists to close.
    """
    names: list[str] = []
    start = 0
    index = 0
    while index < len(entry):
        char = entry[index]
        if char == '"':
            closing = _closing_quote(entry, index)
            if closing is None:
                # Unterminated, which git never emits: the rest is one name.
                break
            index = closing + 1
            continue
        if entry.startswith(_RENAME_SEPARATOR, index):
            names.append(entry[start:index])
            index += len(_RENAME_SEPARATOR)
            start = index
            continue
        index += 1
    names.append(entry[start:])
    return names


def _closing_quote(text: str, start: int) -> int | None:
    """Index of the quote closing the span opened at `start`, or None.

    A backslash escapes the character after it, so an escaped quote inside the
    span is content and not the end of the path.
    """
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return index
        index += 1
    return None


def _unquote(path: str) -> str:
    """Drop the quotes porcelain wraps around a path with special characters."""
    if len(path) > 1 and path[0] == '"' and path[-1] == '"':
        return _unescape(path[1:-1])
    return path


def _unescape(text: str) -> str:
    """Decode the C-style escapes git writes inside a quoted path.

    git spells a quote `\\"` and a backslash `\\\\`, so a name only reads
    correctly after this pass. An octal escape spells a byte with no
    printable form. Neither shape can begin a control path, so `chr` is
    enough of a decode for the comparison that follows.
    """
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "\\" or index + 1 >= len(text):
            out.append(char)
            index += 1
            continue
        digits = text[index + 1 : index + 4]
        if len(digits) == 3 and all(digit in "01234567" for digit in digits):
            out.append(chr(int(digits, 8)))
            index += 4
            continue
        escaped = text[index + 1]
        if escaped in _C_ESCAPES:
            out.append(_C_ESCAPES[escaped])
            index += 2
            continue
        # Not a sequence git emits: keep it verbatim rather than invent one.
        out.append(char)
        index += 1
    return "".join(out)


def _normalise(path: str) -> str:
    """The path as CONTROL_PATHS spells it: repo-relative and slash-separated.

    A leading `./` segment and a backslash separator carry no meaning in a
    repo-relative path, so both are dropped for the comparison and for the
    reported hit. `changed_paths` still hands back the caller's own string.
    """
    candidate = path.replace("\\", "/")
    if candidate.startswith("./"):
        candidate = candidate[2:]
    return candidate


def _is_control_path(path: str) -> bool:
    # Case-SENSITIVE on purpose, and this is the only place that decides. On a
    # case-sensitive filesystem a directory genuinely named `Tools` is not
    # `tools`, so folding case here would report a violation on a project that
    # never touched the harness. A false positive costs every run of that
    # project; a false negative is a shape git cannot report as `tools/` anyway.
    candidate = _normalise(path)
    for entry in CONTROL_PATHS:
        if entry.endswith("/"):
            if candidate.startswith(entry):
                return True
        elif candidate == entry:
            return True
    return False


def _content_digest(root: Path, path: str) -> str | None:
    """SHA-256 of a file's bytes, BOM and line endings normalised.

    ``None`` when the file is gone or unreadable: a control file that vanished between
    the two snapshots is a change in itself, and the caller reports it.
    """
    try:
        data = (root / path).read_bytes()
    except OSError:
        return None
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def content_digests(root: Path, paths: list[str]) -> dict[str, str | None]:
    """Digest every named control file, so a later call can prove it was rewritten."""
    return {path: _content_digest(root, path) for path in paths}


def new_violations(
    before: str,
    after: str,
    *,
    before_digests: dict[str, str | None] | None = None,
    root: Path | None = None,
) -> list[str]:
    """Control paths this run changed: new presence, or new content behind old presence.

    Pre-existing dirt belongs to the operator, so a wrapper that passed over a dirty tree
    must not fail the run it just observed. Presence alone cannot tell "still dirty,
    untouched" from "still dirty, rewritten", which is why ``before_digests`` exists: the
    caller captures ``content_digests(root, violations(before))`` before the run and passes
    it here. A file dirty on both sides whose digest moved is a violation.

    Without ``before_digests`` the presence-only rule applies, so every existing caller
    keeps its current behaviour.
    """
    appeared = set(violations(after)) - set(violations(before))
    if before_digests is None or root is None:
        return sorted(appeared)
    rewritten = {
        path
        for path, digest in before_digests.items()
        if _content_digest(root, path) != digest
    }
    return sorted(appeared | rewritten)
