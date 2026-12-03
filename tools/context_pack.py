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

import copy
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent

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

    The two module paths are set up the way the rest of the repo does it, and any
    import failure is swallowed: guards are an asset, never a reason for a pack
    to raise.
    """
    for entry in (str(ROOT), str(TOOLS_DIR)):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    try:
        from tools import control_paths, protected_state
    except ImportError:
        try:
            import control_paths  # type: ignore[no-redef]
            import protected_state  # type: ignore[no-redef]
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


def _select_decisions(root: Path, targets: list[dict]) -> list[str]:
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
    return [_truncate(entry) for entry in matched[:MAX_DECISIONS]]


def _affected_tests(targets: list[dict]) -> list[str]:
    """Run the reverse-dependency selector for the target paths."""
    paths = [str(target["path"]) for target in targets if target.get("path")]
    if not paths:
        return ["python .github/scripts/checklist.py . --affected"]
    try:
        from tools import affected_tests
    except ImportError:
        try:
            import affected_tests  # type: ignore[no-redef]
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
) -> dict:
    """Build a schema-2 handoff pack from the task's targets and guards.

    `decisions` and `verify` are derived from MEMORY and the affected-tests
    selector when omitted; every guard field falls back to the live repo state.
    """
    target_list = [dict(target) for target in (targets or [])]
    resolved_decisions = (
        _select_decisions(ROOT, target_list) if decisions is None else list(decisions)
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


def trim(pack: dict, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """Shrink a pack to `max_chars`, dropping the cheapest data first.

    Order is fixed so a caller can predict the loss: decisions (last first),
    then every target's line range, then targets down to 3, 2 and 1. Guards are
    never touched; when they alone exceed the cap the pack carries a `trim_note`
    instead of silently losing one.
    """
    result = copy.deepcopy(pack)
    if _size(result) <= max_chars:
        return result

    decisions = result.get("decisions")
    while decisions:
        decisions.pop()
        if not decisions:
            result.pop("decisions", None)
        if _size(result) <= max_chars:
            return result

    for target in result.get("targets", []):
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


def write(pack: dict, root: Path = ROOT) -> int:
    """Trim, serialise compactly and write the checkpoint; return bytes written."""
    trimmed = trim(pack)
    text = json.dumps(trimmed, separators=(",", ":")) + "\n"
    path = _checkpoint_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return len(text.encode("utf-8"))


def read(root: Path = ROOT) -> dict:
    """Read the checkpoint, normalising the legacy v1 shape to schema 1."""
    path = _checkpoint_path(root)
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
    targets = [dict(target) for target in pack.get("targets", [])]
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
