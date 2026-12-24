#!/usr/bin/env python3
"""
Solo-Code Harness Generator — Kilo source, OpenCode and Gemini engines

Reads .kilo/ (source of truth) and regenerates the .opencode/ engine (agents,
commands, instruction-derived skills, opencode.json), the .gemini/antigravity/
instruction and skill body mirrors, and the .agents/skills library. OpenCode
gets no mirror of .kilo/skill/ -- it loads .agents/skills natively, so a second
copy would register every skill twice -- but tools/opencode_engine.py emits the
.kilo/instruction/ files as on-demand skills under .opencode/skills/<id>/SKILL.md.

History: .opencode/ was deprecated in v3.7.0 (100% content-parity mirror of
.kilo/, zero unique capability) and physically removed in v4.0.0. It is
reintroduced (2026-08) as a first-class primary engine alongside Claude Code:
OpenCode v1.18+ has a stable native format that Kilo's frontmatter already
follows, so the transform (tools/opencode_engine.py) is near-identity.

.gemini/ instruction files, agents and skill trees used to be "manually kept in
parity with .kilo/ and verified by tools/garden.py". That left garden printing
"Run 'python tools/generate_harness.py --harness all' to fix" for drifts this
script could not actually fix. All three are byte-for-byte copies now, so they
are synced here and garden's advice holds true.

Usage:
    python tools/generate_harness.py --harness opencode
    python tools/generate_harness.py --harness all
    python tools/generate_harness.py --harness all --include-all
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
SKIP_FILE = (
    TOOLS_DIR / "opencode-skip-skills.txt"
)  # legacy name, still the skill skip-list
KILO_DIR = ROOT_DIR / ".kilo"
MIRROR_ENGINES = ("opencode", "gemini", "agents")


def _load_skills_engine():
    """Import the sibling skills_engine module (tools/ may not be on sys.path)."""
    # Resolve from this file, not ROOT_DIR: tests patch ROOT_DIR to a temp tree.
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import skills_engine

    return skills_engine


def _load_opencode_engine():
    """Import the sibling opencode_engine module (tools/ may not be on sys.path)."""
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import opencode_engine

    return opencode_engine


def _load_mirror_manifest():
    """Import the sibling mirror_manifest module (tools/ may not be on sys.path)."""
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import mirror_manifest

    return mirror_manifest


def _load_skill_index():
    """Import the sibling skill_index module (tools/ may not be on sys.path)."""
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import skill_index

    return skill_index


def load_skip_list(skip_file: Path) -> set[str]:
    """Read skill names to skip (one per line). Returns empty set on error."""
    if not skip_file.is_file():
        print(f"[WARN] Skip file not found: {skip_file}")
        print("[WARN]  -> All skills will be copied.")
        return set()
    names = {
        line.strip()
        for line in skip_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    print(f"[INFO] Loaded {len(names)} skip entries from {skip_file.name}")
    for n in sorted(names):
        print(f"       - {n}")
    return names


def _parse_engines(value: str) -> set[str]:
    """Parse the comma list accepted by --engines."""
    selected = {part.strip() for part in value.split(",") if part.strip()}
    unknown = sorted(selected - set(MIRROR_ENGINES))
    if not selected or unknown:
        bad = ", ".join(unknown) if unknown else "(empty)"
        raise argparse.ArgumentTypeError(
            f"unknown engine(s): {bad}; choose from {', '.join(MIRROR_ENGINES)}"
        )
    return selected


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate the OpenCode engine and the shared skill/instruction mirrors from .kilo/ source.",
    )
    parser.add_argument(
        "--harness",
        choices=["all", "opencode"],
        default="all",
        help="Which engine to generate. 'all' emits the OpenCode engine; the "
        ".gemini instruction, agent and skill mirrors are synced on every run, "
        "for any --harness value.",
    )
    parser.add_argument(
        "--engines",
        type=_parse_engines,
        default=None,
        metavar="LIST",
        help="Comma list of mirrors to sync: opencode, gemini, agents. "
        "Omit to sync all three (default). A subset run leaves "
        ".kilo/mirror-manifest.json untouched.",
    )
    parser.add_argument(
        "--include-all",
        action="store_true",
        default=False,
        help="Copy even skills in the skip list.",
    )
    parser.add_argument(
        "--kilo-root",
        type=str,
        default=None,
        help="Override .kilo/ root directory (default: project .kilo/).",
    )
    parser.add_argument(
        "--if-stale",
        action="store_true",
        default=False,
        help="Run the generator, then repair and re-record only when the mirror "
        "manifest does not match what the generator owns. Prints nothing and "
        "exits 0 when the tree is clean; exits 1 when it found (and repaired) "
        "damage, or when a declared file is still missing.",
    )
    parser.add_argument(
        "--no-manifest",
        action="store_true",
        default=False,
        help="Skip rewriting .kilo/mirror-manifest.json after a normal run.",
    )
    return parser


def _mirror_damage(root: Path) -> int:
    """Count declared mirrors that are missing or no longer match the manifest.

    This is the 57 ms probe, measured on this tree, that keeps a healthy checkout
    almost free: it reads the tracked manifest and hashes the files it declares,
    without importing an engine or running a generator. A clone has no mirrors at
    all, so the count is the whole set and the caller regenerates.
    """
    manifest = _load_mirror_manifest().read(root)
    if manifest is None:
        return 1
    damaged = 0
    for rel, want in manifest.items():
        path = root / rel
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != want:
            damaged += 1
    return damaged


def ensure_mirrors_if_stale(root: Path = ROOT_DIR) -> int:
    """Repair the generated mirrors when a gate is about to read a missing tree.

    The mirror trees are build output: .gitignore keeps them out of the index, so a
    fresh clone or `git worktree add` has none of them. Measured on such a worktree,
    every test still passed and only `tools/garden.py` failed - and garden is both a
    checklist gate and the `garden-drift` pre-commit hook, so a clone could not make
    its first commit.

    The probe decides. A healthy tree costs the manifest read plus one hash per
    declared file (57 ms measured), and nothing is written. A damaged tree reaches
    the generator (1.9 s), which repairs only .gitignore'd paths: measured,
    `git status --porcelain` stays empty and `.kilo/mirror-manifest.json` stays
    byte-identical, because a repair rewrites the same bytes.

    A project that carries no `.kilo/` is not this repository: it may be a deployed
    target, where the mirrors are tracked and there is no generator to run. Return 0
    without touching anything.

    `root` must be this checkout. `main()` writes ROOT_DIR, so a call naming another
    tree would probe one checkout and regenerate this one; such a call returns 0
    without doing either.
    """
    root = Path(root)
    if not (root / ".kilo").is_dir():
        return 0
    if root.resolve() != ROOT_DIR.resolve():
        # main() writes ROOT_DIR, so probing another tree and regenerating this one
        # would repair the wrong checkout while reporting on a different one.
        return 0
    if _mirror_damage(root) == 0:
        return 0
    return main(["--harness", "all", "--if-stale"])


def _reparse(path: Path) -> bool:
    """True when `path` is a reparse point (junction/symlink), never followed.

    `shutil.rmtree` on one raises `OSError: Cannot call rmtree on a symbolic
    link`, which took the whole run down with a traceback instead of reporting
    the junction the manifest already flags as blocked.
    """
    return _load_skills_engine().workspace_snapshot.is_reparse_point(path)


def _rmtree(path: Path) -> None:
    """Remove a generated tree, refusing anything that is not a plain directory."""
    if _reparse(path) or not path.is_dir():
        return
    import shutil

    shutil.rmtree(path)


def _sync_mirror_dir(
    src_dir: Path, mirrors: list[Path], root: Path, owned: set[Path] | None = None
) -> int:
    """Copy src_dir/*.md into each mirror, creating a missing mirror file.

    A mirror file is a full copy of its source. An earlier cut only updated files
    the mirror already carried, because engines were assumed to carry different
    subsets; measured, .gemini/antigravity/instruction carries exactly the 10
    files .kilo/instruction does, so requiring a human to seed a new one turns a
    copy into a chore. `owned` receives every mirror path, so the manifest
    records what this run is responsible for.
    """
    if not src_dir.is_dir():
        return 0
    synced = 0
    sources = sorted(src_dir.glob("*.md"))
    for dst_dir in mirrors:
        # A missing mirror directory is rebuilt, not skipped. Skipping it added
        # nothing to `owned`, so ensure() read every recorded entry as pruned,
        # rewrote the manifest without them and exited 0: deleting
        # .gemini/antigravity/instruction/ erased 10 tracked entries and was
        # completely silent. `mirrors` is a closed list owned by this repo, so
        # `mkdir` cannot create a directory nobody asked for.
        if not dst_dir.is_dir():
            dst_dir.mkdir(parents=True, exist_ok=True)
        label = dst_dir.relative_to(root).as_posix()
        for src in sources:
            dst = dst_dir / src.name
            if owned is not None:
                owned.add(dst)
            src_text = src.read_text(encoding="utf-8")
            if dst.is_file() and dst.read_text(encoding="utf-8") == src_text:
                continue
            # newline="\n": .gitattributes requires eol=lf, but Python's default
            # newline translation writes CRLF on Windows and leaves the generated
            # mirror dirty until Git renormalises it.
            dst.write_text(src_text, encoding="utf-8", newline="\n")
            print(f"  [SYNC] {label}/{src.name}")
            synced += 1
        # Mirrors whose source was deleted are pruned; leaving them behind made
        # an ordinary source deletion a permanent "unexpected:" exit 1.
        expected = {src.name for src in sources}
        for stale in sorted(dst_dir.glob("*.md")):
            if stale.name in expected or not stale.is_file():
                continue
            stale.unlink()
            print(f"  [PRUNE] {label}/{stale.name} (no source)")
    return synced


def sync_instruction_mirrors(
    kilo_root: Path, root: Path, owned: set[Path] | None = None
) -> int:
    """Copy .kilo/instruction/*.md to the .gemini/ mirror."""
    synced = _sync_mirror_dir(
        kilo_root / "instruction",
        [
            root / ".gemini" / "antigravity" / "instruction",
        ],
        root,
        owned,
    )
    print(f"Instruction mirrors synced: {synced}")
    return synced


def sync_skill_mirrors(
    kilo_root: Path, root: Path, owned: set[Path] | None = None
) -> int:
    """Mirror every .kilo/skill/<name>/ tree into .gemini/antigravity/skills/.

    A full copy, not a body splice. Gemini reads the same `name` and
    `description` frontmatter Kilo does, and measured on 2026-12-01, 52 of the 54
    .gemini skill files were already byte-identical to .kilo/. The two that were
    not carried stale metadata -- one still named a retired model -- so
    preserving the destination frontmatter preserved drift, and left the manifest
    unable to check the frontmatter at all.
    """
    src_dir = kilo_root / "skill"
    dst_dir = root / ".gemini" / "antigravity" / "skills"
    if not src_dir.is_dir():
        return 0
    if not dst_dir.is_dir():
        dst_dir.mkdir(parents=True, exist_ok=True)
    mirrored = 0
    expected: set[str] = set()
    for skill_dir in sorted(p for p in src_dir.iterdir() if p.is_dir()):
        expected.add(skill_dir.name)
        paths = _load_skills_engine().copy_tree_if_changed(
            skill_dir, dst_dir / skill_dir.name
        )
        if owned is not None:
            owned.update(paths)
        mirrored += 1
    # A mirrored skill whose source was deleted is pruned, exactly as in
    # skills_engine.generate: the manifest drops an entry no generator declares,
    # and `strays()` then reported the leftover file on every run.
    for existing in sorted(p for p in dst_dir.iterdir() if p.is_dir()):
        if existing.name in expected:
            continue
        if _reparse(existing):
            print(f"  [SKIP] {existing.name}/ (reparse point, not removing)")
            continue
        _rmtree(existing)
        print(f"  [PRUNE] skills/{existing.name}/ (no source skill)")
    print(f"Skill mirrors synced: {mirrored}")
    return mirrored


def sync_agent_mirrors(
    kilo_root: Path, root: Path, owned: set[Path] | None = None
) -> int:
    """Copy .kilo/agents/*.md into the .gemini/ mirror."""
    src_dir = kilo_root / "agents"
    if not src_dir.is_dir():
        return 0
    mirrors = [
        root / ".gemini" / "antigravity" / "agents",
    ]
    synced = 0
    sources = sorted(src_dir.glob("*.md"))
    for dst_dir in mirrors:
        if not dst_dir.is_dir():
            dst_dir.mkdir(parents=True, exist_ok=True)
        label = dst_dir.relative_to(root).as_posix()
        for src in sources:
            dst = dst_dir / src.name
            if owned is not None:
                owned.add(dst)
            src_text = src.read_text(encoding="utf-8")
            if dst.is_file() and dst.read_text(encoding="utf-8") == src_text:
                continue
            dst.write_text(src_text, encoding="utf-8", newline="\n")
            print(f"  [SYNC] {label}/{src.name}")
            synced += 1
        expected = {src.name for src in sources}
        for stale in sorted(dst_dir.glob("*.md")):
            if stale.name in expected or not stale.is_file():
                continue
            stale.unlink()
            print(f"  [PRUNE] {label}/{stale.name} (no source)")
    print(f"Agent mirrors synced: {synced}")
    return synced


def _generate(
    harness: str,
    kilo_root: Path,
    skip_names: set[str],
    root: Path = ROOT_DIR,
    owned: set[Path] | None = None,
    engines: set[str] | None = None,
) -> int:
    """Run every generator once against `root` and return the combined status.

    `owned` collects the absolute path of every file this run is responsible
    for. The manifest is built from that set, so ownership is declared by the
    code that writes instead of inferred from a disk snapshot.

    `engines` limits which mirror trees are written; None keeps the default of
    syncing all three.
    """
    selected = set(MIRROR_ENGINES) if engines is None else set(engines)
    rc = 0

    if harness in ("all", "opencode") and "opencode" in selected:
        print("\n--- OpenCode engine ---")
        oc_rc = _load_opencode_engine().generate_all(
            kilo_root, root / ".opencode", root, skip_names=skip_names, owned=owned
        )
        rc = rc or oc_rc

    # Committed, not a mirror: the router reads this index, so a SKILL.md edit
    # that never regenerates it leaves the router scoring stale text.
    print("\n--- Skill index (.kilo/skill-index.json) ---")
    index_count = _load_skill_index().write(root)
    print(f"Skill index written: {index_count} skills")

    if "agents" in selected:
        # `.agents/skills/` is the vendor-neutral copy OpenCode reads; no single CLI
        # owns this path.
        print("\n--- Agent skills (.agents/skills) ---")
        ag_rc = _load_skills_engine().generate(
            kilo_root, root / ".agents", skip_names=skip_names, owned=owned
        )
        rc = rc or ag_rc

    if "gemini" in selected:
        print("\n--- Agent mirrors (.gemini) ---")
        sync_agent_mirrors(kilo_root, root, owned)
        print("\n--- Instruction mirrors (.gemini) ---")
        sync_instruction_mirrors(kilo_root, root, owned)
        print("\n--- Skill mirrors (.gemini) ---")
        sync_skill_mirrors(kilo_root, root, owned)
    return rc


def record_after_generation(root: Path, owned: set[Path]) -> int:
    """Record what the generator declared it owns, then verify the record.

    A normal run always regenerates, so this records rather than repairs. The set
    is the generator's own declaration, which is the point: an earlier cut
    compared a before/after snapshot of the disk and kept guessing, so a partly
    written file, a pruned source and an already-existing file were each
    misjudged in turn.

    The write is verified instead of trusted: reading the tree back through the
    same comparison a later --if-stale run uses is the only check that proves the
    record matches what is on disk.
    """
    manifest = _load_mirror_manifest()
    state = manifest.manifest_state(root)
    if state == manifest.STATE_CORRUPT:
        print(
            f"[WARN] {manifest.MANIFEST_PATH.as_posix()} exists but cannot be read; "
            "restore it with `git checkout -- "
            f"{manifest.MANIFEST_PATH.as_posix()}` and run again. Not recording.",
            file=sys.stderr,
        )
        return 1
    if state == manifest.STATE_MISSING and manifest._manifest_is_tracked(root):
        print(
            f"[WARN] {manifest.MANIFEST_PATH.as_posix()} is tracked by git but "
            "missing from this tree; restore it with `git checkout -- "
            f"{manifest.MANIFEST_PATH.as_posix()}` and run again. Not recording.",
            file=sys.stderr,
        )
        return 1

    files, _ = manifest.owned_hashes(root, owned)
    sources = manifest.collect_sources(root)
    code = manifest.write(root, files, sources)
    if state == manifest.STATE_STALE:
        print(
            f"[WARN] {manifest.MANIFEST_PATH.as_posix()} uses another schema: "
            "rebuilt it from this run.",
            file=sys.stderr,
        )
    elif state == manifest.STATE_MISSING:
        print(
            "[WARN] No mirror manifest existed: created one from the regenerated tree.",
            file=sys.stderr,
        )
    remaining = manifest._damage(manifest.staleness(root, owned))
    for problem in remaining:
        print(f"[WARN] still {problem}", file=sys.stderr)
    if code:
        return code
    if remaining:
        return 1
    return 1 if state in (manifest.STATE_MISSING, manifest.STATE_STALE) else 0


def main(argv: list[str] | None = None) -> int:
    """Regenerate every engine mirror.

    `argv` is exposed so `deploy.py` can run a generation in-process before it
    copies the tree. Spawning this file instead would need a subprocess call
    whose only purpose is to re-enter the same interpreter.
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    kilo_root = Path(args.kilo_root) if args.kilo_root else ROOT_DIR / ".kilo"
    # The manifest pairs .kilo/ sources with the mirrors they produced, so it
    # describes THIS checkout. A foreign --kilo-root breaks that pairing, and the
    # manifest is then neither consulted nor written.
    owns_manifest = (
        args.kilo_root is None or kilo_root.resolve() == (ROOT_DIR / ".kilo").resolve()
    )
    owned: set[Path] = set()

    def regenerate(sink: io.StringIO | None = None) -> int:
        owned.clear()
        # The generator narrates every file it touches, and load_skip_list()
        # narrates the list it loaded. On the hot path (every wrapper start) that
        # is noise unless something is wrong, so the sink has to wrap both --
        # buffering only _generate() still printed on a clean --if-stale run.
        with contextlib.ExitStack() as stack:
            if sink is not None:
                stack.enter_context(contextlib.redirect_stdout(sink))
            skip_names = set() if args.include_all else load_skip_list(SKIP_FILE)
            if args.engines is None:
                return _generate(args.harness, kilo_root, skip_names, ROOT_DIR, owned)
            return _generate(
                args.harness,
                kilo_root,
                skip_names,
                ROOT_DIR,
                owned,
                engines=args.engines,
            )

    if args.if_stale:
        if args.no_manifest or not owns_manifest or args.engines is not None:
            if not owns_manifest:
                print(
                    "[WARN] --kilo-root points outside this checkout: the "
                    "manifest describes this tree only, so it is not used.",
                    file=sys.stderr,
                )
            return regenerate()
        # Same functions a normal run uses, not a subprocess: re-invoking this
        # script would re-enter the flag logic.
        sink = io.StringIO()
        rc = _load_mirror_manifest().ensure(ROOT_DIR, lambda: regenerate(sink), owned)
        if rc:
            sys.stderr.write(sink.getvalue())
        return rc

    # A subset run must not rewrite the complete manifest with only the
    # selected entries, so only the default (all mirrors) tracks it.
    tracking = not args.no_manifest and owns_manifest and args.engines is None
    rc = regenerate()
    # Only record a tree that generated cleanly: hashing a half-built tree would
    # hide the damage from the next --if-stale run.
    if rc == 0 and tracking:
        rc = record_after_generation(ROOT_DIR, owned)
    return rc


if __name__ == "__main__":
    sys.exit(main())
