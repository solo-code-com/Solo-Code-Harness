#!/usr/bin/env python3
"""context_pack.py — a compact, delta-state handoff for a model boundary.

The old `.solocode/context-checkpoint.json` is 96 bytes describing nothing but a
branch, a sha and a message count, and nothing reads it. Structural columns in
`session_log` are empty on almost every row because an earlier mechanism wrote
everything into `summary`. This module replaces that with a schema-2 pack that
names the files a task touches, the guards that constrain it, the decisions that
already settled adjacent questions, and the command that proves the change.

Design rules that the callers (and the tests) rely on:

  * `pack` fills `guards` itself when the caller omits it, reading `.harness-tier`
    and `.solocode/executor-mode` and the file entries of `CONTROL_PATHS` and
    `GATE_PATHS`. An import failure must never crash a pack, so it is swallowed.
  * `trim` only ever removes the cheapest information first (decisions, then
    line ranges, then extra targets) and never a guard.
  * `read` always hands back the same keys, mapping the legacy v1 shape to
    schema 1 with empty targets so a caller can branch on `schema`.
  * `staleness` is what stops a checkpoint from another branch or commit being
    injected as if it described the current tree.

Usage:
    from tools import context_pack

    packed = context_pack.pack(
        branch="main",
        sha="6016988",
        targets=[{"path": "tools/context_pack.py", "lines": [1, 40], "intent": "handoff"}],
    )
    context_pack.write(packed)
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TOOLS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

try:
    from tools import _common
except ImportError:
    import _common  # noqa: F401

#: Serialised size cap for `write`, in characters of the compact JSON encoding.
DEFAULT_MAX_CHARS = 1200

#: How many decisions a pack may carry, per the handoff design.
MAX_DECISIONS = 3

#: Truncation width for one decision, including the trailing ellipsis.
DECISION_CHARS = 160

#: Cheap words that never identify a target, so they are not decision anchors.
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "was",
        "are",
        "but",
        "not",
        "with",
        "this",
        "that",
        "from",
        "into",
        "has",
        "had",
        "its",
        "all",
        "any",
        "can",
        "when",
        "they",
        "then",
        "than",
        "out",
        "one",
        "per",
        "via",
        "use",
        "used",
        "will",
        "must",
        "may",
        "now",
        "new",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_text(path: Path, default: str) -> str:
    """Read a small text file and strip it, falling back to `default`."""
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return default
    return value or default


def _load_guard_modules():
    """Import control_paths and protected_state, or return (None, None).

    The two siblings are loaded through the shared loader, and any import
    failure is swallowed: guards are an asset, never a reason for a pack to
    raise.
    """
    try:
        control_paths = _common.load_sibling("control_paths", TOOLS_DIR)
        protected_state = _common.load_sibling("protected_state", TOOLS_DIR)
    except ImportError:
        return None, None
    return control_paths, protected_state


def _default_locked_paths() -> list[str]:
    """The file-shaped control and gate entries whose parent dir already exists."""
    control_paths, protected_state = _load_guard_modules()
    if control_paths is None or protected_state is None:
        return []
    candidates = [
        entry for entry in control_paths.CONTROL_PATHS if not entry.endswith("/")
    ]
    candidates.extend(protected_state.GATE_PATHS)
    present = sorted({entry for entry in candidates if (ROOT / entry).parent.is_dir()})
    return present[:8]


def _build_guards(
    tier: str | None,
    executor_mode: str | None,
    locked_paths: list[str] | None,
) -> dict:
    """Fill the guards block, defaulting each field the caller omitted."""
    if tier is None:
        tier = _read_text(ROOT / ".harness-tier", "client")
    if executor_mode is None:
        executor_mode = _read_text(ROOT / ".solocode" / "executor-mode", "on")
    if locked_paths is None:
        locked_paths = _default_locked_paths()
    return {
        "tier": tier,
        "executor_mode": executor_mode,
        "locked_paths": list(locked_paths),
    }


def _tokens(text: str) -> set[str]:
    """Significant lowercase tokens, used to anchor decisions to targets."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {word for word in words if len(word) >= 3 and word not in _STOPWORDS}


def _decisions_section(lines: list[str]) -> list[str]:
    """Only the lines under the `## Decisions` heading."""
    section: list[str] = []
    inside = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            inside = stripped[3:].strip().lower().startswith("decisions")
            continue
        if inside:
            section.append(line)
    return section


def _parse_entries(lines: list[str]) -> list[str]:
    """Bullet entries, joining indented continuation lines into one string."""
    entries: list[str] = []
    current: str | None = None
    for line in lines:
        if line.startswith(("- ", "* ")):
            if current is not None:
                entries.append(current)
            current = line[2:].strip()
        elif current is not None and line.strip():
            current += " " + line.strip()
        elif current is not None:
            entries.append(current)
            current = None
    if current is not None:
        entries.append(current)
    return entries


def _entry_date(text: str) -> str | None:
    match = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    return match.group(1) if match else None


def _apply_supersedes(matched: list[str]) -> list[str]:
    """Drop matched decisions an explicit "supersedes" entry has replaced."""
    superseders = [entry for entry in matched if "supersede" in entry.lower()]
    if not superseders:
        return matched
    dated = [(date, entry) for entry in superseders if (date := _entry_date(entry))]
    if dated:
        newest = max(date for date, _ in dated)
        return [entry for entry in matched if (_entry_date(entry) or "9999") >= newest]
    # No dates: entries are newest-first, so the first superseder wins.
    return matched[matched.index(superseders[0]) :]


def _truncate(text: str, limit: int = DECISION_CHARS) -> str:
    """Cap `text` on a word boundary, ending with an ellipsis when it is cut."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "..."


def _select_decisions(
    root: Path, targets: list[dict], limit: int = MAX_DECISIONS
) -> list[str]:
    """The MEMORY decisions that share a significant token with the targets."""
    try:
        text = (Path(root) / ".kilo" / "memory" / "MEMORY.md").read_text(
            encoding="utf-8"
        )
    except (OSError, UnicodeDecodeError):
        return []
    entries = _parse_entries(_decisions_section(text.splitlines()))
    if not entries:
        return []
    anchor: set[str] = set()
    for target in targets:
        anchor |= _tokens(str(target.get("path", "")))
        anchor |= _tokens(str(target.get("intent", "")))
    if not anchor:
        return []
    matched = [entry for entry in entries if _tokens(entry) & anchor]
    if not matched:
        return []
    matched = _apply_supersedes(matched)
    limit = max(0, limit)
    return [_truncate(entry) for entry in matched[:limit]]


def _affected_tests(targets: list[dict]) -> list[str]:
    """Run the reverse-dependency selector for the target paths."""
    paths = [str(target["path"]) for target in targets if target.get("path")]
    if not paths:
        return ["python .github/scripts/checklist.py . --affected"]
    try:
        affected_tests = _common.load_sibling("affected_tests", TOOLS_DIR)
    except ImportError:
        return ["python .github/scripts/checklist.py . --affected"]
    selected = affected_tests.select(paths)
    if isinstance(selected, tuple):
        selected = selected[0]
    if selected:
        return ["python -m pytest " + " ".join(selected) + " -q"][:2]
    return ["python .github/scripts/checklist.py . --affected"]


def _default_verify(targets: list[dict]) -> list[str]:
    """The command that proves the change, derived from the affected tests."""
    if not targets:
        return []
    return _affected_tests(targets)


def _prune(pack: dict) -> dict:
    """Drop optional keys whose value is empty; schema/at/branch/sha stay."""
    for key in ("targets", "decisions", "verify"):
        if not pack.get(key):
            pack.pop(key, None)
    return pack


def pack(
    *,
    branch: str,
    sha: str,
    targets: list[dict],
    decisions: list[str] | None = None,
    verify: list[str] | None = None,
    at: str | None = None,
    tier: str | None = None,
    executor_mode: str | None = None,
    locked_paths: list[str] | None = None,
    max_decisions: int | None = None,
) -> dict:
    """Build a schema-2 handoff pack from the task's targets and guards.

    `decisions` and `verify` are derived from MEMORY and the affected-tests
    selector when omitted; every guard field falls back to the live repo state.
    """
    target_list = [dict(target) for target in (targets or [])]
    decision_limit = MAX_DECISIONS if max_decisions is None else max_decisions
    resolved_decisions = (
        _select_decisions(ROOT, target_list, decision_limit)
        if decisions is None
        else list(decisions)
    )
    resolved_verify = _default_verify(target_list) if verify is None else list(verify)
    built = {
        "schema": 2,
        "at": at or _now_iso(),
        "branch": branch,
        "sha": sha,
        "targets": target_list,
        "guards": _build_guards(tier, executor_mode, locked_paths),
        "decisions": resolved_decisions,
        "verify": resolved_verify,
    }
    return _prune(built)


def _size(value: dict) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def _as_list(value: object) -> list:
    """A JSON field as a list, or [] when it is not one (matches the JS Array.isArray)."""
    return value if isinstance(value, list) else []


def trim(pack: dict, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """Shrink a pack to `max_chars`, dropping the cheapest data first.

    Order is fixed so a caller can predict the loss: decisions (last first),
    then every target's line range, then targets down to 3, 2 and 1. Guards are
    never touched; when they alone exceed the cap the pack carries a `trim_note`
    instead of silently losing one.
    """
    result = copy.deepcopy(pack)
    # A mistyped field is dropped, not passed through: `render_handoff` coerces
    # with `_as_list` and skips a non-dict target, so `trim` keeps the same shape.
    for key in ("targets", "decisions", "verify"):
        if key in result and not isinstance(result[key], list):
            result.pop(key)
    if isinstance(result.get("targets"), list):
        result["targets"] = [
            target for target in result["targets"] if isinstance(target, dict)
        ]
    if _size(result) <= max_chars:
        return result

    decisions = _as_list(result.get("decisions"))
    while decisions:
        decisions.pop()
        if not decisions:
            result.pop("decisions", None)
        if _size(result) <= max_chars:
            return result

    targets = _as_list(result.get("targets"))
    for target in targets:
        target.pop("lines", None)
    if _size(result) <= max_chars:
        return result

    for limit in (3, 2, 1):
        if result.get("targets"):
            result["targets"] = result["targets"][:limit]
        if _size(result) <= max_chars:
            return result

    if _size(result) > max_chars:
        if _size(result.get("guards", {})) > max_chars:
            result["trim_note"] = "guards alone exceed cap"
        else:
            result["trim_note"] = "still exceeds cap after trimming"
    return result


def _checkpoint_path(root: Path) -> Path:
    return Path(root) / ".solocode" / "context-checkpoint.json"


def _write_file(pack: dict, path: Path, max_chars: int = DEFAULT_MAX_CHARS) -> int:
    """Trim, serialise compactly and write `pack` to `path`; return bytes written."""
    trimmed = trim(pack, max_chars=max_chars)
    text = json.dumps(trimmed, separators=(",", ":")) + "\n"
    path = Path(path)
    _common.write_text_atomically(path, text)
    return len(text.encode("utf-8"))


def write(pack: dict, root: Path = ROOT, max_chars: int = DEFAULT_MAX_CHARS) -> int:
    """Trim, serialise compactly and write the checkpoint; return bytes written."""
    return _write_file(pack, _checkpoint_path(root), max_chars=max_chars)


def read_path(path: Path) -> dict:
    """Read a pack from any path, with the same fail-safe rules as `read`."""
    return _read_file(Path(path))


def read(root: Path = ROOT) -> dict:
    """Read the checkpoint, normalising the legacy v1 shape to schema 1."""
    return _read_file(_checkpoint_path(root))


def _read_file(path: Path) -> dict:
    """Decode a checkpoint file, normalising the legacy v1 shape to schema 1."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    if "schema" not in data:
        return {
            "schema": 1,
            "at": data.get("at"),
            "branch": data.get("branch"),
            "sha": data.get("sha"),
            "targets": [],
            "guards": {},
            "decisions": [],
            "verify": [],
        }
    return data


def _read_ref(git_dir: Path, ref: str) -> str | None:
    """Short sha for a ref, reading the loose file then packed-refs."""
    try:
        value = (git_dir / ref).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        value = ""
    if value:
        return value[:7]
    try:
        packed = (git_dir / "packed-refs").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    for line in packed.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "^")):
            continue
        sha, _, name = line.partition(" ")
        if name.strip() == ref:
            return sha[:7]
    return None


def _git_state(root: Path) -> tuple[str | None, str | None]:
    """Current branch name and short HEAD sha, or (None, None) when unreadable."""
    git_dir = Path(root) / ".git"
    if git_dir.is_file():
        try:
            pointer = git_dir.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None, None
        if not pointer.startswith("gitdir:"):
            return None, None
        target = Path(pointer.split(":", 1)[1].strip())
        git_dir = target if target.is_absolute() else (Path(root) / target).resolve()
    if not git_dir.is_dir():
        return None, None
    ref_dir = git_dir
    common = _read_text(git_dir / "commondir", "")
    if common:
        common_dir = Path(common)
        ref_dir = (
            common_dir if common_dir.is_absolute() else (git_dir / common_dir).resolve()
        )
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None, None
    if head.startswith("ref:"):
        ref = head.split(":", 1)[1].strip()
        if ref.startswith("refs/heads/"):
            branch = ref.removeprefix("refs/heads/")
        else:
            branch = ref.rsplit("/", 1)[-1]
        return branch, _read_ref(ref_dir, ref)
    return None, head[:7] or None


def staleness(pack: dict, root: Path = ROOT) -> str | None:
    """Why a pack does not describe the current tree, or None when it does."""
    branch, sha = _git_state(root)
    if branch is not None and pack.get("branch") != branch:
        return "branch differs"
    if sha is not None and pack.get("sha") != sha:
        return "sha differs"
    return None


def to_db_row(pack: dict) -> dict:
    """The session_log columns a handoff writes, as JSON strings."""
    targets = [dict(t) for t in _as_list(pack.get("targets")) if isinstance(t, dict)]
    first = targets[0] if targets else {}
    path = str(first.get("path", ""))
    intent = str(first.get("intent", ""))
    if path and intent:
        summary = f"{path} - {intent}"
    elif path:
        summary = path
    else:
        summary = str(pack.get("branch", "handoff")) or "handoff"
    summary = summary.replace("\n", " ").strip()[:120]
    files = sorted(
        {str(target.get("path", "")) for target in targets if target.get("path")}
    )
    sha = pack.get("sha")
    return {
        "summary": summary,
        "features_touched": json.dumps(targets),
        "files_changed": json.dumps(files),
        "commits": json.dumps([sha] if sha else []),
        "verification": json.dumps(pack.get("verify", [])),
    }


def _flat(value: object) -> str:
    """Flatten a value onto one line and remove its angle brackets.

    Every whitespace run collapses to one space, then every `<` and `>` is
    dropped, so a field can neither break a line nor emit a closing tag: the
    block delimiters stay the only angle brackets in the rendered text.
    """
    text = " ".join(str(value).split())
    return text.replace("<", "").replace(">", "")


def _render_target(target: dict) -> str:
    """One target as `path[:start-end][ intent]`, or "" for a non-dict entry."""
    if not isinstance(target, dict):
        return ""
    text = _flat(target.get("path") or "")
    lines = target.get("lines")
    if isinstance(lines, list) and len(lines) == 2:
        text += f":{lines[0]}-{lines[1]}"
    intent = _flat(target.get("intent") or "")
    if intent:
        text += " " + intent
    return text


def render_handoff(pack: dict, *, compact: bool = False) -> str:
    """Render a pack as the deterministic text block a model boundary reads.

    Empty sections are omitted entirely, every field is flattened onto one
    line, and there is no trailing newline, so a JS port can match it byte for
    byte. When `compact=True`, emits a minimal prompt-token version that keeps
    branch/sha, targets, tier/executor, and a shortened verify hint.
    """
    header = "<handoff"
    for key in ("branch", "sha"):
        value = _flat(pack.get(key) or "")
        if value:
            header += f" {key}={value}"
    out = [header + ">"]

    targets = [_render_target(target) for target in _as_list(pack.get("targets"))]
    if targets:
        label = "t: " if compact else "targets: "
        out.append(label + " ; ".join(targets))

    guards = pack.get("guards")
    if isinstance(guards, dict) and guards:
        if compact:
            line = (
                "g: tier="
                + _flat(guards.get("tier") or "")
                + " exec="
                + _flat(guards.get("executor_mode") or "")
            )
        else:
            line = "guards: tier=" + _flat(guards.get("tier") or "")
            line += " executor=" + _flat(guards.get("executor_mode") or "")
            locked = [_flat(path) for path in _as_list(guards.get("locked_paths"))]
            if locked:
                line += " locked=" + ",".join(locked)
        out.append(line)

    if not compact:
        decisions = [_flat(entry) for entry in _as_list(pack.get("decisions"))]
        if decisions:
            out.append("decisions: " + " | ".join(decisions))

    verify = [_flat(entry) for entry in _as_list(pack.get("verify"))]
    if verify:
        if compact:
            short_verify = []
            for entry in verify[:2]:
                if len(entry) > 120:
                    parts = entry.split()
                    if len(parts) > 8:
                        entry = " ".join(parts[:6]) + f" (+{len(parts) - 7} more) -q"
                    else:
                        entry = entry[:117] + "..."
                short_verify.append(entry)
            out.append("v: " + " ; ".join(short_verify))
        else:
            out.append("verify: " + " ; ".join(verify))

    out.append("</handoff>")
    return "\n".join(out)


def handoff_prefix(path: Path | None = None, root: Path = ROOT) -> str:
    """The rendered handoff block plus a blank line, or "" when none is usable."""
    try:
        target = Path(path) if path else _checkpoint_path(root)
        packed = read_path(target)
        if not _renderable(packed, root):
            return ""
        return render_handoff(packed) + "\n\n"
    except Exception:  # noqa: BLE001 — a handoff must never break a delegation
        return ""


def _renderable(pack: dict, root: Path) -> bool:
    """True only when the pack is schema-tagged, complete, and provably fresh.

    Unreadable git state fails closed: `staleness` reports None both for a pack
    that matches and for a tree git cannot describe, so the state is checked
    here before it is trusted.
    """
    if not pack or "schema" not in pack or not pack.get("targets"):
        return False
    if not pack.get("branch") or not pack.get("sha"):
        return False
    current_branch, current_sha = _git_state(root)
    if current_branch is None or current_sha is None:
        return False
    return staleness(pack, root) is None


def _changed_paths(root: Path) -> list[str]:
    """The working-tree paths a stamp covers: modified plus untracked, capped at 8.

    Derived from git rather than from a hook, so an operator stamp costs two short
    subprocess calls. A failed call is not an error: it yields no paths, and the
    caller reports "nothing changed".
    """
    commands = (
        ("diff", "--name-only", "HEAD"),
        ("ls-files", "--others", "--exclude-standard"),
    )
    paths: set[str] = set()
    for args in commands:
        try:
            result = _common.git_run(root, *args, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        paths.update(
            line.strip() for line in result.stdout.splitlines() if line.strip()
        )
    return sorted(paths)[:8]


def _stamp(args: argparse.Namespace, root: Path) -> int:
    """Write a pack for the current changes. Operator-invoked, never hooked."""
    branch, sha = _git_state(root)
    if not branch or not sha:
        print("--stamp needs a readable git branch and sha", file=sys.stderr)
        return 1
    if args.targets:
        paths = [value.strip() for value in args.targets if value.strip()]
    else:
        paths = _changed_paths(root)
    if not paths:
        print("nothing changed", file=sys.stderr)
        return 0
    try:
        built = pack(
            branch=branch,
            sha=sha,
            targets=[{"path": p} for p in paths],
            max_decisions=args.decisions,
        )
        write(built, root, max_chars=args.max_chars)
        print(json.dumps(read(root)))
    except (OSError, TypeError, ValueError):
        print("cannot write pack", file=sys.stderr)
        return 1
    return 0


DEFAULT_PREFLIGHT_MAX_TOKENS = 150

_PREFLIGHT_FIELD_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*([^*:\n]+):\*\*(.*)$",
    re.MULTILINE,
)


def _find_doc(root: Path, name: str) -> Path | None:
    for cand in (root / name, root / "docs" / name):
        if cand.is_file():
            return cand
    return None


def _preflight_verdicts(root: Path, target_tokens: set[str]) -> list[dict[str, str]]:
    """Return up to 2 reject/adapt research notes matching target tokens."""
    if not target_tokens:
        return []
    matches: list[tuple[int, str, dict[str, str]]] = []
    for folder in (root / "docs" / "research", root / "research"):
        if not folder.is_dir():
            continue
        for note in sorted(folder.glob("*.md"), reverse=True):
            try:
                text = note.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            verdict = ""
            for key, val in _PREFLIGHT_FIELD_RE.findall(text):
                if key == "Verdict":
                    verdict = val.strip().lower()
                    break
            if verdict not in ("reject", "adapt"):
                continue
            overlap = len(target_tokens & _tokens(text))
            if overlap <= 0:
                continue
            title = note.stem
            for line in text.splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()
                    break
            reason = ""
            in_verdict_sec = False
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("## "):
                    in_verdict_sec = stripped[3:].strip().lower().startswith("verdict")
                    continue
                if in_verdict_sec and stripped and not stripped.startswith("#"):
                    reason = stripped
                    break
            if not reason:
                for line in text.splitlines():
                    s = line.strip()
                    if (
                        s
                        and not s.startswith("#")
                        and "**Verdict:**" not in s
                        and not _PREFLIGHT_FIELD_RE.match(s)
                    ):
                        reason = s
                        break
            matches.append(
                (
                    overlap,
                    note.name,
                    {
                        "title": title,
                        "verdict": verdict,
                        "reason": _truncate(reason, 120),
                    },
                )
            )
    matches.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in matches[:2]]


def _preflight_principles_and_goals(
    root: Path, target_tokens: set[str]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Return up to 2 principles and 1 goal (+guardrail) matching target tokens."""
    principles: list[dict[str, str]] = []
    p_path = _find_doc(root, "PRINCIPLES.md")
    if p_path is not None and target_tokens:
        try:
            text = p_path.read_text(encoding="utf-8", errors="replace")
            scored_p: list[tuple[int, int, dict[str, str]]] = []
            parts = re.split(r"^## +(P\d+[^\n]*)$", text, flags=re.MULTILINE)
            for idx, i in enumerate(range(1, len(parts), 2)):
                head = parts[i].strip()
                body = parts[i + 1] if i + 1 < len(parts) else ""
                overlap = len(target_tokens & _tokens(head + " " + body))
                if overlap > 0:
                    pid = head.split()[0]
                    rule = ""
                    for key, val in _PREFLIGHT_FIELD_RE.findall(body):
                        if key == "Rule":
                            rule = val.strip()
                            break
                    scored_p.append(
                        (
                            overlap,
                            idx,
                            {"id": pid, "head": head, "rule": _truncate(rule, 120)},
                        )
                    )
            scored_p.sort(key=lambda item: (-item[0], item[1]))
            principles = [item[2] for item in scored_p[:2]]
        except OSError:
            pass

    goals: list[dict[str, str]] = []
    g_path = _find_doc(root, "GOALS.md")
    if g_path is not None and target_tokens:
        try:
            text = g_path.read_text(encoding="utf-8", errors="replace")
            scored_g: list[tuple[int, int, dict[str, str]]] = []
            parts = re.split(r"^### +(G\d+[^\n]*)$", text, flags=re.MULTILINE)
            for idx, i in enumerate(range(1, len(parts), 2)):
                head = parts[i].strip()
                body = parts[i + 1] if i + 1 < len(parts) else ""
                overlap = len(target_tokens & _tokens(head + " " + body))
                if overlap > 0:
                    gid = head.split()[0]
                    clean_head = (
                        re.sub(rf"^{re.escape(gid)}\s*(?:[—\-:]\s*)?", "", head).strip()
                        or head
                    )
                    guardrail = ""
                    for key, val in _PREFLIGHT_FIELD_RE.findall(body):
                        if key == "Guardrail":
                            guardrail = val.strip()
                            break
                    scored_g.append(
                        (
                            overlap,
                            idx,
                            {
                                "id": gid,
                                "head": clean_head,
                                "guardrail": _truncate(guardrail, 100),
                            },
                        )
                    )
            scored_g.sort(key=lambda item: (-item[0], item[1]))
            goals = [item[2] for item in scored_g[:1]]
        except OSError:
            pass

    return principles, goals


def _preflight_failures(
    root: Path, targets: list[str], target_tokens: set[str]
) -> list[str]:
    """Return up to 2 recent failure signatures mentioning target files or tokens."""
    if not target_tokens and not targets:
        return []
    needles = {Path(t).stem.lower() for t in targets if t} | target_tokens
    seen: list[str] = []

    def _record(sig: str) -> None:
        clean = _truncate(" ".join(sig.split()), 100)
        if clean and clean not in seen:
            seen.append(clean)

    def _is_recovery_hint(line: str) -> bool:
        low = line.lower()
        return "circuit_breaker.py reset" in low or low.startswith(
            ("`python ", "python tools/", "reset ")
        )

    report = root / ".solocode" / "TASK_FAILURE_REPORT.md"
    if report.is_file():
        try:
            for line in reversed(
                report.read_text(encoding="utf-8", errors="replace").splitlines()
            ):
                s = line.strip()
                if (
                    s
                    and not s.startswith("#")
                    and not _is_recovery_hint(s.lstrip("-* "))
                    and (needles & _tokens(s))
                ):
                    _record(s.lstrip("-* "))
                    if len(seen) >= 2:
                        return seen
        except OSError:
            pass

    solocode_dir = root / ".solocode"
    if solocode_dir.is_dir():
        for path in sorted(solocode_dir.glob("*-usage.jsonl"), reverse=True):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                err = row.get("error") or row.get("error_signature") or ""
                if not isinstance(err, str) or not err.strip():
                    continue
                if needles & _tokens(err + " " + str(row.get("target") or "")):
                    _record(err)
                    if len(seen) >= 2:
                        return seen
    return seen


def build_preflight(
    root: Path, targets: list[str], max_tokens: int = DEFAULT_PREFLIGHT_MAX_TOKENS
) -> dict[str, Any]:
    """Build a read-only preflight brief cross-referencing verdicts, P/G, and failures."""
    clean_targets = [t.strip() for t in targets if isinstance(t, str) and t.strip()]
    target_tokens = _tokens(" ".join(clean_targets))
    verdicts = _preflight_verdicts(root, target_tokens)
    principles, goals = _preflight_principles_and_goals(root, target_tokens)
    failures = _preflight_failures(root, clean_targets, target_tokens)
    return {
        "targets": clean_targets,
        "max_tokens": max(1, int(max_tokens)),
        "verdicts": verdicts,
        "principles": principles,
        "goals": goals,
        "failures": failures,
    }


def render_preflight(
    brief: dict[str, Any], max_tokens: int = DEFAULT_PREFLIGHT_MAX_TOKENS
) -> str:
    """Render a compact <preflight-brief> block capped at max_tokens * 4 chars."""
    verdicts = brief.get("verdicts") or []
    principles = brief.get("principles") or []
    goals = brief.get("goals") or []
    failures = brief.get("failures") or []
    if not (verdicts or principles or goals or failures):
        return ""

    char_cap = max(32, int(max_tokens) * 4)
    targets_attr = ",".join(str(t) for t in (brief.get("targets") or [])[:4])
    header = f'<preflight-brief targets="{targets_attr}">'
    footer = "</preflight-brief>"

    lines: list[str] = []
    for v in verdicts:
        lines.append(f"verdict[{v['verdict']}]: {v['title']} — {v['reason']}")
    for p in principles:
        lines.append(f"{p['id']}: {p['rule'] or p['head']}")
    for g in goals:
        guard = f" (guardrail: {g['guardrail']})" if g.get("guardrail") else ""
        lines.append(f"{g['id']}: {g['head']}{guard}")
    for f in failures:
        lines.append(f"failure: {f}")

    body = "\n".join(lines)
    full = f"{header}\n{body}\n{footer}"
    if len(full) <= char_cap:
        return full

    budget = max(0, char_cap - len(header) - len(footer) - 2)
    clipped = _truncate(body, budget)
    return f"{header}\n{clipped}\n{footer}"[:char_cap]


def _cli_parser() -> argparse.ArgumentParser:
    """The argument parser for the render/read/write/stamp CLI."""
    parser = argparse.ArgumentParser(
        prog="context_pack",
        description="Render, read, write or stamp a context handoff pack.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--render", action="store_true", help="print the text block for a fresh pack"
    )
    mode.add_argument("--read", action="store_true", help="print the pack as JSON")
    mode.add_argument(
        "--write", action="store_true", help="write a pack built from --spec"
    )
    mode.add_argument(
        "--stamp",
        action="store_true",
        help="write a pack for the changed files (repeat --targets to name them)",
    )
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="print a compact preflight brief for --targets (or changed files)",
    )
    parser.add_argument(
        "path", nargs="?", default=None, help="input path (default: the checkpoint)"
    )
    parser.add_argument(
        "--root",
        default=str(ROOT if ROOT.is_dir() else Path.cwd()),
        help="repo root used for git state",
    )
    parser.add_argument("--spec", default=None, help="JSON spec for --write")
    parser.add_argument("--path", dest="out_path", default=None, help="output path")
    parser.add_argument(
        "--targets",
        action="append",
        default=None,
        metavar="PATH",
        help="target path for --stamp; repeat the flag for more than one",
    )
    parser.add_argument(
        "--decisions",
        type=int,
        default=None,
        metavar="N",
        help="decision cap for --stamp (default: 3)",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        metavar="N",
        help="serialised size cap in characters (default: 1200)",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="render a minimal token-saving handoff block with --render",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_PREFLIGHT_MAX_TOKENS,
        metavar="N",
        help="token budget for --preflight (default: 150)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI; a handoff render never raises and never breaks a session."""
    args = _cli_parser().parse_args(argv)
    if args.decisions is not None and args.decisions < 0:
        print("--decisions must be >= 0", file=sys.stderr)
        return 1
    if args.max_chars < 1:
        print("--max-chars must be >= 1", file=sys.stderr)
        return 1
    if args.max_tokens < 1:
        print("--max-tokens must be >= 1", file=sys.stderr)
        return 1
    root = Path(args.root)
    if args.preflight:
        try:
            targets = (
                [v.strip() for v in args.targets if v.strip()]
                if args.targets
                else _changed_paths(root)
            )
            brief = build_preflight(root, targets, max_tokens=args.max_tokens)
            rendered = render_preflight(brief, max_tokens=args.max_tokens)
            if rendered:
                print(rendered)
        except Exception:  # noqa: BLE001 — preflight must never break a session
            return 0
        return 0
    if args.render:
        path = Path(args.path) if args.path else _checkpoint_path(root)
        try:
            loaded = read_path(path)
            if not _renderable(loaded, root):
                return 0
            print(render_handoff(loaded, compact=args.compact))
        except Exception:  # noqa: BLE001 — a handoff must never break a session
            return 0
        return 0
    if args.read:
        path = Path(args.path) if args.path else _checkpoint_path(root)
        print(json.dumps(read_path(path)))
        return 0
    if args.stamp:
        return _stamp(args, root)
    if not args.spec:
        print("--write needs --spec FILE", file=sys.stderr)
        return 1
    try:
        spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        print(f"cannot read spec: {args.spec}", file=sys.stderr)
        return 1
    if not isinstance(spec, dict) or not isinstance(spec.get("targets"), list):
        print("spec must be a JSON object with a targets list", file=sys.stderr)
        return 1
    branch, sha = _git_state(root)
    out = Path(args.out_path) if args.out_path else _checkpoint_path(root)
    try:
        built = pack(
            branch=spec.get("branch") or branch,
            sha=spec.get("sha") or sha,
            targets=spec["targets"],
            decisions=spec.get("decisions"),
            verify=spec.get("verify"),
        )
        written = _write_file(built, out, max_chars=args.max_chars)
    except (OSError, TypeError, ValueError):
        print("cannot write pack", file=sys.stderr)
        return 1
    print(written)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
