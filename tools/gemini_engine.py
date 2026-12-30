#!/usr/bin/env python3
"""
Gemini Engine — Antigravity Mirror & Command Generator
=======================================================
Generates `.gemini/antigravity/` mirrors from canonical `.kilo/` sources:
  - agents/       (.kilo/agents/*.md -> .gemini/antigravity/agents/*.md)
  - instruction/  (.kilo/instruction/*.md -> .gemini/antigravity/instruction/*.md)
  - skills/       (.kilo/skill/* -> .gemini/antigravity/skills/*)
  - commands/     (.kilo/command/*.md -> .gemini/antigravity/commands/*.md,
                   respecting documented exceptions and hand-authored commands)

Stdlib-only (P2). Never modifies `.gemini/antigravity/knowledge/` or
`.gemini/antigravity/handoff/`.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent

HAND_AUTHORED_COMMANDS: frozenset[str] = frozenset({"remember", "code-review"})
MISSING_IN_GEMINI_COMMANDS: frozenset[str] = frozenset({"review", "ship"})
EXTRA_IN_GEMINI_COMMANDS: frozenset[str] = frozenset({"code-review"})


def _load_skills_engine():
    """Import sibling skills_engine module (tools/ may not be on sys.path)."""
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import skills_engine

    return skills_engine


def _reparse(path: Path) -> bool:
    """True when `path` is a reparse point (junction/symlink), never followed."""
    return _load_skills_engine().workspace_snapshot.is_reparse_point(path)


def _rmtree(path: Path) -> None:
    """Remove a generated tree, refusing anything that is not a plain directory."""
    if _reparse(path) or not path.is_dir():
        return
    shutil.rmtree(path)


def _sync_md_dir(
    src_dir: Path,
    dst_dir: Path,
    root: Path,
    owned: set[Path] | None = None,
    *,
    skip_stems: frozenset[str] = frozenset(),
    preserve_stems: frozenset[str] = frozenset(),
    record_owned: bool = True,
) -> int:
    """Copy `src_dir/*.md` into `dst_dir` with LF line endings, pruning stale files."""
    if not src_dir.is_dir():
        return 0
    if not dst_dir.is_dir():
        dst_dir.mkdir(parents=True, exist_ok=True)
    label = dst_dir.relative_to(root).as_posix()
    synced = 0
    sources = sorted(src for src in src_dir.glob("*.md") if src.stem not in skip_stems)
    for src in sources:
        if src.stem in preserve_stems:
            continue
        dst = dst_dir / src.name
        if owned is not None and record_owned:
            owned.add(dst)
        src_text = src.read_text(encoding="utf-8")
        if dst.is_file() and dst.read_text(encoding="utf-8") == src_text:
            continue
        dst.write_text(src_text, encoding="utf-8", newline="\n")
        print(f"  [SYNC] {label}/{src.name}")
        synced += 1

    expected = {src.name for src in sources} | {f"{s}.md" for s in preserve_stems}
    for stale in sorted(dst_dir.glob("*.md")):
        if stale.name in expected or not stale.is_file():
            continue
        stale.unlink()
        print(f"  [PRUNE] {label}/{stale.name} (no source)")
    return synced


def generate_agents(kilo_root: Path, root: Path, owned: set[Path] | None = None) -> int:
    """Copy `.kilo/agents/*.md` into `.gemini/antigravity/agents/`."""
    synced = _sync_md_dir(
        kilo_root / "agents",
        root / ".gemini" / "antigravity" / "agents",
        root,
        owned,
    )
    print(f"Agent mirrors synced: {synced}")
    return synced


def generate_instructions(
    kilo_root: Path, root: Path, owned: set[Path] | None = None
) -> int:
    """Copy `.kilo/instruction/*.md` into `.gemini/antigravity/instruction/`."""
    synced = _sync_md_dir(
        kilo_root / "instruction",
        root / ".gemini" / "antigravity" / "instruction",
        root,
        owned,
    )
    print(f"Instruction mirrors synced: {synced}")
    return synced


def generate_skills(
    kilo_root: Path,
    root: Path,
    owned: set[Path] | None = None,
    *,
    is_reparse=None,
    rmtree_fn=None,
) -> int:
    """Mirror every `.kilo/skill/<name>/` tree into `.gemini/antigravity/skills/`."""
    src_dir = kilo_root / "skill"
    dst_dir = root / ".gemini" / "antigravity" / "skills"
    if not src_dir.is_dir():
        return 0
    if not dst_dir.is_dir():
        dst_dir.mkdir(parents=True, exist_ok=True)
    reparse_fn = is_reparse or _reparse
    remove_tree = rmtree_fn or _rmtree
    mirrored = 0
    expected: set[str] = set()
    skills_engine = _load_skills_engine()
    for skill_dir in sorted(p for p in src_dir.iterdir() if p.is_dir()):
        expected.add(skill_dir.name)
        paths = skills_engine.copy_tree_if_changed(skill_dir, dst_dir / skill_dir.name)
        if owned is not None:
            owned.update(paths)
        mirrored += 1

    for existing in sorted(p for p in dst_dir.iterdir() if p.is_dir()):
        if existing.name in expected:
            continue
        if reparse_fn(existing):
            print(f"  [SKIP] {existing.name}/ (reparse point, not removing)")
            continue
        remove_tree(existing)
        print(f"  [PRUNE] skills/{existing.name}/ (no source skill)")
    print(f"Skill mirrors synced: {mirrored}")
    return mirrored


def generate_commands(
    kilo_root: Path, root: Path, owned: set[Path] | None = None
) -> int:
    """Sync `.kilo/command/*.md` into `.gemini/antigravity/commands/` safely.

    Respects `MISSING_IN_GEMINI_COMMANDS` (`review`, `ship`) and preserves
    `HAND_AUTHORED_COMMANDS` (`remember`, `code-review`). Commands are tracked
    in git and not added to `owned` (mirror manifest tracks only pure mirrors).
    """
    preserve = HAND_AUTHORED_COMMANDS | EXTRA_IN_GEMINI_COMMANDS
    synced = _sync_md_dir(
        kilo_root / "command",
        root / ".gemini" / "antigravity" / "commands",
        root,
        owned,
        skip_stems=MISSING_IN_GEMINI_COMMANDS,
        preserve_stems=preserve,
        record_owned=False,
    )
    print(f"Command mirrors synced: {synced}")
    return synced


def generate_all(kilo_root: Path, root: Path, owned: set[Path] | None = None) -> int:
    """Sync all `.gemini/antigravity/` targets from `.kilo/`."""
    print("\n--- Agent mirrors (.gemini) ---")
    generate_agents(kilo_root, root, owned)
    print("\n--- Instruction mirrors (.gemini) ---")
    generate_instructions(kilo_root, root, owned)
    print("\n--- Skill mirrors (.gemini) ---")
    generate_skills(kilo_root, root, owned)
    print("\n--- Command mirrors (.gemini) ---")
    generate_commands(kilo_root, root, owned)
    return 0
