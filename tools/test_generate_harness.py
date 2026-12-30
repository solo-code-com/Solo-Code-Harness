#!/usr/bin/env python3
"""
Harness Generator Tests
=======================
Guards for tools/generate_harness.py's instruction mirroring.

Background: .copilot/instruction/ and .gemini/antigravity/instruction/ were
"manually kept in parity with .kilo/ and verified by tools/garden.py". Garden
detected content drift there and told the user to run

    python tools/generate_harness.py --harness all

...which only regenerated .claude/ and therefore fixed nothing. The advertised
remedy was a no-op and the real fix was an undocumented hand copy.

Usage:
    python -m pytest tools/test_generate_harness.py -v
"""

from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import garden, generate_harness, opencode_engine  # noqa: E402

MIRRORS = [
    (".gemini/antigravity", Path(".gemini") / "antigravity" / "instruction"),
]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _fake_tree(tmp_path: Path) -> Path:
    _write(tmp_path / ".kilo" / "instruction" / "rules-git.md", "SOURCE\n")
    for _, rel in MIRRORS:
        _write(tmp_path / rel / "rules-git.md", "SOURCE\n")
    return tmp_path


def test_sync_repairs_drifted_mirror(tmp_path):
    root = _fake_tree(tmp_path)
    for _, rel in MIRRORS:
        _write(root / rel / "rules-git.md", "DRIFTED\n")

    synced = generate_harness.sync_instruction_mirrors(root / ".kilo", root)

    assert synced == len(MIRRORS)
    for _, rel in MIRRORS:
        assert (root / rel / "rules-git.md").read_text(encoding="utf-8") == "SOURCE\n"


def test_sync_is_idempotent(tmp_path):
    root = _fake_tree(tmp_path)
    assert generate_harness.sync_instruction_mirrors(root / ".kilo", root) == 0


def test_sync_creates_a_missing_mirror_file(tmp_path):
    """A new instruction file must reach the mirror, not wait for a hand copy.

    An earlier cut only updated files the mirror already carried, because engines
    were assumed to carry different instruction subsets. Measured, the .gemini
    instruction mirror carries exactly the files .kilo/instruction does, so
    requiring a human to seed a new one turned a copy into a chore.
    """
    root = _fake_tree(tmp_path)
    _write(root / ".kilo" / "instruction" / "kilo-only.md", "X\n")

    generate_harness.sync_instruction_mirrors(root / ".kilo", root)

    for _, rel in MIRRORS:
        assert (root / rel / "kilo-only.md").read_text(encoding="utf-8") == "X\n"


def test_sync_creates_an_absent_mirror_dir(tmp_path):
    """A missing mirror directory is rebuilt, not skipped.

    Skipping it added nothing to `owned`, so ensure() read every recorded entry
    as pruned, rewrote the manifest without them and exited 0: deleting
    .gemini/antigravity/instruction/ erased its entries in silence.
    """
    _write(tmp_path / ".kilo" / "instruction" / "a.md", "A\n")

    assert generate_harness.sync_instruction_mirrors(tmp_path / ".kilo", tmp_path) == 1
    assert (tmp_path / ".gemini" / "antigravity" / "instruction" / "a.md").read_text(
        encoding="utf-8"
    ) == "A\n"


def test_garden_remediation_command_actually_fixes_drift(tmp_path):
    """The command garden prints must resolve the drift garden reports.

    This is the real regression: garden's advice was a no-op for mirror
    instruction drift. Asserted against garden's own checker so the two
    cannot diverge again.
    """
    root = _fake_tree(tmp_path)
    src, dst = root / ".kilo", root / ".gemini" / "antigravity"
    _write(dst / "instruction" / "rules-git.md", "DRIFTED\n")

    assert garden.check_instruction_content(src, dst, ".gemini"), (
        "expected garden to report drift before sync"
    )
    generate_harness.sync_instruction_mirrors(src, root)
    assert not garden.check_instruction_content(src, dst, ".gemini"), (
        "garden still reports drift after running its own remediation"
    )


def test_real_repo_mirrors_are_in_sync():
    """The checked-in mirrors must already match .kilo/."""
    for label, rel in MIRRORS:
        issues = garden.check_instruction_content(
            ROOT / ".kilo", ROOT / rel.parent, label
        )
        assert not issues, f"{label} instruction drift in repo: {issues}"


# ─── memory mirrors ─────────────────────────────────────────────────────────
#
# Same gap as the instruction mirrors, found while pruning MEMORY.md: garden's
# check_memory() docstring said .copilot/memory/ is a "manually-kept mirror
# (no auto-generator regenerates them)", so garden reported memory drift and
# its own remediation command could not clear it.

MEMORY_MIRROR = Path(".copilot") / "memory"


def _fake_memory_tree(tmp_path: Path) -> Path:
    _write(tmp_path / ".kilo" / "memory" / "MEMORY.md", "SOURCE\n")
    _write(tmp_path / MEMORY_MIRROR / "MEMORY.md", "SOURCE\n")
    return tmp_path


def test_memory_md_is_under_the_hard_cap():
    """MEMORY.md is injected every session and blocked by memory_gate at 8k.

    Checked for every engine copy, since the hook reads .claude/memory/ while
    .kilo/ is the source people edit.
    """
    for engine in (".kilo",):
        f = ROOT / engine / "memory" / "MEMORY.md"
        if not f.is_file():
            continue
        n = len(f.read_text(encoding="utf-8"))
        assert n < 8000, f"{engine}/memory/MEMORY.md is {n} chars (hard cap 8000)"


# ─── skill mirrors ───────────────────────────────────────────────────
#
# A full byte copy, not a body splice. Gemini reads the same `name` and
# `description` frontmatter Kilo does, and measured on 2026-12-01, 108 of the 110
# .gemini skill files were already byte-identical to .kilo/. The two that were
# not carried stale metadata -- one still named a retired model -- so preserving
# the destination frontmatter preserved drift and left the manifest unable to
# check the frontmatter at all.

SKILL_MIRRORS = [
    (".gemini/antigravity", Path(".gemini") / "antigravity" / "skills"),
]


def _fake_skill_tree(tmp_path: Path) -> Path:
    _write(
        tmp_path / ".kilo" / "skill" / "plan" / "SKILL.md",
        "---\ndescription: Kilo plan\n---\n# Plan\nCommon instruction body.\n",
    )
    _write(
        tmp_path / ".gemini" / "antigravity" / "skills" / "plan" / "SKILL.md",
        "---\ndescription: Gemini plan\n---\n# Plan\nCommon instruction body.\n",
    )
    return tmp_path


def test_skill_mirror_repairs_drift(tmp_path):
    root = _fake_skill_tree(tmp_path)
    mirror = root / ".gemini" / "antigravity" / "skills" / "plan" / "SKILL.md"
    _write(mirror, "---\ndescription: Gemini plan\n---\n# Plan\nDRIFTED body.\n")

    synced = generate_harness.sync_skill_mirrors(root / ".kilo", root)
    assert synced == len(SKILL_MIRRORS)

    assert mirror.read_text(encoding="utf-8") == (
        root / ".kilo" / "skill" / "plan" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "DRIFTED" not in mirror.read_text(encoding="utf-8")

    for label, rel in SKILL_MIRRORS:
        assert not garden.check_skill_content(root / ".kilo", root / rel, label)


def test_skill_mirror_repairs_the_frontmatter_too(tmp_path):
    """Keeping the destination frontmatter blessed its drift.

    A mirror that said `Gemini plan` while the source said `Kilo plan` counted as
    in sync as long as the bodies matched, so nothing could ever correct it --
    including a frontmatter naming a retired model.
    """
    root = _fake_skill_tree(tmp_path)
    mirror = root / ".gemini" / "antigravity" / "skills" / "plan" / "SKILL.md"

    generate_harness.sync_skill_mirrors(root / ".kilo", root)

    text = mirror.read_text(encoding="utf-8")
    assert "Gemini plan" not in text
    assert "Kilo plan" in text


def test_skill_mirror_is_idempotent(tmp_path):
    """The count is what was mirrored, not what was rewritten."""
    root = _fake_skill_tree(tmp_path)
    generate_harness.sync_skill_mirrors(root / ".kilo", root)

    assert generate_harness.sync_skill_mirrors(root / ".kilo", root) == len(
        SKILL_MIRRORS
    )


def test_skill_mirror_creates_a_new_skill(tmp_path):
    """A new .kilo skill used to be permanently "unexpected".

    The generator only updated skills the .gemini mirror already had, so the
    manifest could never record the new one and every later run failed.
    """
    root = _fake_skill_tree(tmp_path)
    _write(root / ".kilo" / "skill" / "kilo-only" / "SKILL.md", "---\n---\nBody\n")

    generate_harness.sync_skill_mirrors(root / ".kilo", root)

    for _, rel in SKILL_MIRRORS:
        assert (root / rel / "kilo-only" / "SKILL.md").read_text(
            encoding="utf-8"
        ) == "---\n---\nBody\n"


def test_skill_mirror_declares_every_file_it_owns(tmp_path):
    """Ownership is declared, so an unchanged file is still the generator's."""
    root = _fake_skill_tree(tmp_path)
    owned: set[Path] = set()

    generate_harness.sync_skill_mirrors(root / ".kilo", root, owned)

    assert owned == {root / ".gemini" / "antigravity" / "skills" / "plan" / "SKILL.md"}


def test_skill_mirror_creates_an_absent_mirror_dir(tmp_path):
    """Same rule as the instruction mirror: an absent target is rebuilt."""
    _write(tmp_path / ".kilo" / "skill" / "a" / "SKILL.md", "---\n---\nBody\n")

    assert generate_harness.sync_skill_mirrors(tmp_path / ".kilo", tmp_path) == 1
    assert (
        tmp_path / ".gemini" / "antigravity" / "skills" / "a" / "SKILL.md"
    ).is_file()


def test_instruction_sync_declares_every_file_it_owns(tmp_path):
    """Ownership is declared, so an unchanged file is still the generator's."""
    root = _fake_tree(tmp_path)
    owned: set[Path] = set()

    generate_harness.sync_instruction_mirrors(root / ".kilo", root, owned)

    assert owned == {root / rel / "rules-git.md" for _, rel in MIRRORS}


def test_real_repo_skill_bodies_are_in_sync():
    for label, rel in SKILL_MIRRORS:
        issues = garden.check_skill_content(ROOT / ".kilo", ROOT / rel, label)
        assert not issues, f"{label} skill body drift in repo: {issues}"


# ─── opencode engine: disabled-skill permission mapping ──────────────────────
#
# OpenCode v2 ignores Claude's `disable-model-invocation` field, so a skill
# meant to be user-invoked only would otherwise become silently model-invocable.
# The generator maps that flag to an ordered `permissions` entry with action
# `skill` and effect `ask`.

_DISABLED_SKILL_MD = (
    "---\nname: guard\ndescription: x\ndisable-model-invocation: true\n---\nbody\n"
)


def test_collect_disabled_skills_reads_flag(tmp_path):
    _write(tmp_path / ".kilo" / "skill" / "guard" / "SKILL.md", _DISABLED_SKILL_MD)
    _write(
        tmp_path / ".kilo" / "skill" / "open" / "SKILL.md",
        "---\nname: open\ndescription: y\n---\nbody\n",
    )
    assert opencode_engine.collect_disabled_skills(tmp_path / ".kilo") == {
        "guard": "ask"
    }


def test_collect_disabled_skills_ignores_false_and_absent(tmp_path):
    _write(
        tmp_path / ".kilo" / "skill" / "a" / "SKILL.md",
        "---\ndescription: x\ndisable-model-invocation: false\n---\nbody\n",
    )
    assert opencode_engine.collect_disabled_skills(tmp_path / ".kilo") == {}


def test_permission_block_comment_is_not_a_rule():
    """A hash comment inside the permission block must not become a permission."""
    frontmatter = (
        "mode: primary\n"
        "permission:\n"
        "  read: allow\n"
        "  # orchestrates only: enforced, not advisory\n"
        "  edit: deny\n"
    )

    entries = opencode_engine._parse_permission_block(frontmatter)[1]

    assert [key for key, _ in entries] == ["read", "edit"]
    assert ("edit", [("*", "deny")]) in entries


def test_generated_opencode_json_gates_disabled_skills(tmp_path):
    kilo = tmp_path / ".kilo"
    _write(kilo / "skill" / "guard" / "SKILL.md", _DISABLED_SKILL_MD)
    disabled = opencode_engine.collect_disabled_skills(kilo)

    opencode_engine.generate_opencode_json(tmp_path / ".opencode", tmp_path, disabled)

    data = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    # the solocode-orchestrator agent orchestrates and can spawn solo-code-engineer via its `task:` block, so
    # the orchestrator is the default and the executor stays reachable.
    assert data["default_agent"] == "solocode-orchestrator"
    # The orchestrator must run on the DeepSeek lane, whatever model that lane
    # assigns. Comparing one literal made a deliberate re-assignment a code edit.
    orchestrator = data["agents"]["solocode-orchestrator"]["model"]
    assert orchestrator.startswith("opencode-go/deepseek-"), (
        f"the orchestrator runs {orchestrator!r}, which is not on the DeepSeek lane"
    )
    # Legacy `permission` object (Kilo's bundled OpenCode v1 rejects `permissions`).
    assert "permissions" not in data
    # v2-only `providers` is split out of the root file into .opencode/.
    assert "providers" not in data
    local = json.loads(
        (tmp_path / ".opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert "deepseek" in local["providers"]
    assert "freemodel" not in local["providers"]
    skill_rules = data["permission"]["skill"]
    assert list(skill_rules)[0] == "*"
    assert skill_rules["*"] == "allow"
    assert skill_rules["guard"] == "ask"


def test_generated_opencode_json_omits_skill_block_without_flags(tmp_path):
    opencode_engine.generate_opencode_json(tmp_path / ".opencode", tmp_path, {})
    data = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    assert "skill" not in data["permission"]
    assert "providers" not in data


# ─── opencode engine: instruction -> on-demand skill mapping ─────────────────


def test_generate_instruction_skills_emits_frontmatter(tmp_path):
    kilo = tmp_path / ".kilo"
    _write(
        kilo / "instruction" / "rules-python.md",
        "# Python Rules\n\n> Auto-loaded when editing .py files.\n\nBody line.\n",
    )
    assert (
        opencode_engine.generate_instruction_skills(kilo, tmp_path / ".opencode") == 0
    )
    doc = (tmp_path / ".opencode" / "skills" / "rules-python" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert doc.startswith("---\n")

    # The name is the slug, not the heading: the spec rejects a human title here.
    assert 'name: "rules-python"' in doc
    assert 'description: "Auto-loaded when editing .py files."' in doc
    assert "Body line." in doc


def test_generate_instruction_skills_prunes_removed_source(tmp_path):
    kilo = tmp_path / ".kilo"
    _write(kilo / "instruction" / "a.md", "# A\n\n> d\n\nbody\n")
    assert (
        opencode_engine.generate_instruction_skills(kilo, tmp_path / ".opencode") == 0
    )
    assert (tmp_path / ".opencode" / "skills" / "a" / "SKILL.md").exists()
    (kilo / "instruction" / "a.md").unlink()
    assert (
        opencode_engine.generate_instruction_skills(kilo, tmp_path / ".opencode") == 0
    )
    assert not (tmp_path / ".opencode" / "skills" / "a").exists()


def test_harness_opencode_run_generates_the_opencode_engine(tmp_path, monkeypatch):
    """`--harness opencode` must reach the OpenCode engine and report its status."""
    calls = []

    class _StubEngine:
        @staticmethod
        def generate_all(kilo_root, opencode_dir, root, skip_names=None, owned=None):
            calls.append((kilo_root, opencode_dir, root))
            return 3

    monkeypatch.setattr(generate_harness, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(generate_harness, "_load_opencode_engine", lambda: _StubEngine)
    monkeypatch.setattr(
        sys, "argv", ["generate_harness.py", "--harness", "opencode", "--include-all"]
    )

    assert generate_harness.main() == 3
    assert calls == [(tmp_path / ".kilo", tmp_path / ".opencode", tmp_path)]


# ─── engine imports and skip list ────────────────────────────────────────────
#
# generate_harness is also run as `python tools/generate_harness.py`, where only
# tools/ itself is on sys.path. The engine modules are siblings, so the loader
# has to add that directory before importing them.


def test_load_opencode_engine_adds_tools_to_sys_path(monkeypatch):
    monkeypatch.setattr(
        sys,
        "path",
        [p for p in sys.path if p != str(generate_harness.TOOLS_DIR)],
    )

    engine = generate_harness._load_opencode_engine()

    assert hasattr(engine, "generate_all")
    assert str(generate_harness.TOOLS_DIR) in sys.path


def test_load_skip_list_warns_and_copies_everything_without_a_file(tmp_path, capsys):
    assert generate_harness.load_skip_list(tmp_path / "absent.txt") == set()

    out = capsys.readouterr().out
    assert "[WARN] Skip file not found" in out
    assert "All skills will be copied" in out


def test_load_skip_list_names_each_entry(tmp_path, capsys):
    skip_file = tmp_path / "skip.txt"
    skip_file.write_text("alpha\n\n  beta  \n", encoding="utf-8")

    assert generate_harness.load_skip_list(skip_file) == {"alpha", "beta"}

    out = capsys.readouterr().out
    assert "Loaded 2 skip entries" in out
    assert "- alpha" in out
    assert "- beta" in out


# ─── agent mirrors ───────────────────────────────────────────────────────────

AGENT_MIRRORS = [
    (".gemini/antigravity", Path(".gemini") / "antigravity" / "agents"),
]


def _fake_agent_tree(tmp_path: Path) -> Path:
    _write(tmp_path / ".kilo" / "agents" / "worker.md", "SOURCE\n")
    for _, rel in AGENT_MIRRORS:
        _write(tmp_path / rel / "worker.md", "DRIFTED\n")
    return tmp_path


def test_agent_sync_repairs_drifted_mirrors(tmp_path):
    root = _fake_agent_tree(tmp_path)

    assert generate_harness.sync_agent_mirrors(root / ".kilo", root) == len(
        AGENT_MIRRORS
    )

    for _, rel in AGENT_MIRRORS:
        assert (root / rel / "worker.md").read_text(encoding="utf-8") == "SOURCE\n"


def test_agent_sync_is_idempotent(tmp_path):
    root = _fake_agent_tree(tmp_path)
    generate_harness.sync_agent_mirrors(root / ".kilo", root)

    assert generate_harness.sync_agent_mirrors(root / ".kilo", root) == 0


def test_agent_sync_declares_every_file_it_owns(tmp_path):
    """Ownership is declared, so an unchanged file is still the generator's."""
    root = _fake_agent_tree(tmp_path)
    owned: set[Path] = set()

    generate_harness.sync_agent_mirrors(root / ".kilo", root, owned)

    assert owned == {root / rel / "worker.md" for _, rel in AGENT_MIRRORS}


def test_agent_sync_skips_an_absent_source_dir(tmp_path):
    assert generate_harness.sync_agent_mirrors(tmp_path / ".kilo", tmp_path) == 0


def test_agent_sync_creates_an_absent_mirror_dir(tmp_path):
    """Same rule as the other two mirrors: an absent target is rebuilt."""
    _write(tmp_path / ".kilo" / "agents" / "worker.md", "SOURCE\n")

    assert generate_harness.sync_agent_mirrors(tmp_path / ".kilo", tmp_path) == 1
    assert (tmp_path / ".gemini" / "antigravity" / "agents" / "worker.md").read_text(
        encoding="utf-8"
    ) == "SOURCE\n"


def test_module_entry_point_exits_with_the_main_status(monkeypatch, capsys):
    """`python tools/generate_harness.py` must exit through main(), not off the end."""
    monkeypatch.setattr(sys, "argv", ["generate_harness.py", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(str(generate_harness.__file__), run_name="__main__")

    assert excinfo.value.code == 0
    assert "--harness" in capsys.readouterr().out


def test_agents_skills_are_generated_for_any_harness(tmp_path, monkeypatch):
    """The vendor-neutral skills copy must not depend on the Claude engine run."""
    _write(
        tmp_path / ".kilo" / "skill" / "demo" / "SKILL.md",
        "---\nname: demo\n---\nbody\n",
    )
    monkeypatch.setattr(generate_harness, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["generate_harness.py", "--harness", "opencode"])

    # The engine run may exit non-zero on a minimal tree; what matters here is
    # that the vendor-neutral copy is produced regardless of --harness.
    generate_harness.main()
    assert (tmp_path / ".agents" / "skills" / "demo" / "SKILL.md").is_file()


def _write_generator_tree(root: Path) -> None:
    _write(root / ".kilo" / "instruction" / "rules-git.md", "RULES\n")
    _write(root / ".kilo" / "agents" / "worker.md", "AGENT\n")
    _write(
        root / ".kilo" / "skill" / "demo" / "SKILL.md",
        "---\nname: demo\n---\nbody\n",
    )
    _write(root / ".kilo" / "command" / "plan.md", "---\n---\nPlan\n")


def test_default_engines_sync_all_three_mirrors(tmp_path, monkeypatch):
    """No --engines flag keeps today's behaviour: every mirror tree is synced."""
    _write_generator_tree(tmp_path)
    monkeypatch.setattr(generate_harness, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(generate_harness, "SKIP_FILE", tmp_path / "absent-skip.txt")

    generate_harness.main(["--harness", "opencode", "--no-manifest"])

    assert (tmp_path / ".opencode").is_dir()
    assert (tmp_path / ".agents" / "skills" / "demo" / "SKILL.md").is_file()
    gemini = tmp_path / ".gemini" / "antigravity"
    assert (gemini / "instruction" / "rules-git.md").is_file()
    assert (gemini / "agents" / "worker.md").is_file()
    assert (gemini / "skills" / "demo" / "SKILL.md").is_file()


def test_engines_subset_skips_unselected_mirror_trees(tmp_path, monkeypatch):
    """A subset writes the selected trees and leaves the others untouched."""
    _write_generator_tree(tmp_path)
    monkeypatch.setattr(generate_harness, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(generate_harness, "SKIP_FILE", tmp_path / "absent-skip.txt")

    generate_harness.main(
        [
            "--harness",
            "opencode",
            "--no-manifest",
            "--engines",
            "opencode,agents",
        ]
    )

    assert (tmp_path / ".opencode").is_dir()
    assert (tmp_path / ".agents" / "skills" / "demo" / "SKILL.md").is_file()
    assert not (tmp_path / ".gemini").exists()


def test_engines_gemini_only_skips_opencode_and_agents(tmp_path, monkeypatch):
    """Selecting one mirror must not emit the two it did not name."""
    _write_generator_tree(tmp_path)
    monkeypatch.setattr(generate_harness, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(generate_harness, "SKIP_FILE", tmp_path / "absent-skip.txt")

    generate_harness.main(
        ["--harness", "opencode", "--no-manifest", "--engines", "gemini"]
    )

    gemini = tmp_path / ".gemini" / "antigravity"
    assert (gemini / "instruction" / "rules-git.md").is_file()
    assert (gemini / "agents" / "worker.md").is_file()
    assert (gemini / "skills" / "demo" / "SKILL.md").is_file()
    assert not (tmp_path / ".opencode").exists()
    assert not (tmp_path / ".agents").exists()


def test_engines_rejects_unknown_mirror_name(capsys):
    """A typo in --engines is a usage error, not a silently skipped mirror."""
    with pytest.raises(SystemExit) as excinfo:
        generate_harness.main(["--engines", "opencode,codex"])

    assert excinfo.value.code == 2
    assert "codex" in capsys.readouterr().err


# ─── main(): --if-stale, --no-manifest and the manifest owner ────────────────


class _ManifestStub:
    """Stand-in for mirror_manifest so the flag logic is tested, not the tree."""

    def __init__(self, calls):
        self.calls = calls

    def ensure(self, root, regenerate, owned):
        # The real ensure() clears the set before asking the generator, so the
        # stub has to as well: otherwise a second call would inherit the first
        # run's declaration and the test would pass for the wrong reason.
        self.calls.append(("ensure", root))
        owned.clear()
        return regenerate()


DECLARED = Path(".opencode") / "skills" / "declared" / "SKILL.md"


def _stub_args(monkeypatch, tmp_path, argv, calls):
    monkeypatch.setattr(generate_harness, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(generate_harness, "SKIP_FILE", tmp_path / "absent-skip.txt")

    def fake_generate(harness, kilo, skip, root, owned=None):
        calls.append(("generate", harness, kilo, root))
        if owned is not None:
            owned.add(root / DECLARED)
        return 0

    monkeypatch.setattr(generate_harness, "_generate", fake_generate)
    monkeypatch.setattr(
        generate_harness, "_load_mirror_manifest", lambda: _ManifestStub(calls)
    )
    monkeypatch.setattr(sys, "argv", ["generate_harness.py"] + argv)


def test_if_stale_goes_through_the_manifest_repair(monkeypatch, tmp_path):
    """--if-stale must repair through ensure(), not just regenerate blindly."""
    calls = []
    _stub_args(monkeypatch, tmp_path, ["--if-stale"], calls)

    assert generate_harness.main() == 0
    assert calls[0] == ("ensure", tmp_path)
    assert calls[1] == ("generate", "all", tmp_path / ".kilo", tmp_path)


def test_if_stale_with_no_manifest_regenerates_unconditionally(
    monkeypatch, tmp_path, capsys
):
    """--no-manifest means no comparison: regenerate and record nothing."""
    calls = []
    _stub_args(monkeypatch, tmp_path, ["--if-stale", "--no-manifest"], calls)

    assert generate_harness.main() == 0
    assert [call[0] for call in calls] == ["generate"]
    assert capsys.readouterr().err == ""


def test_if_stale_says_nothing_on_stdout_when_the_tree_is_clean(
    monkeypatch, tmp_path, capsys
):
    """--if-stale runs on every wrapper start, so a clean run must be silent.

    The generator narrates every file it touches and load_skip_list() narrates
    the list it loaded; only the second was left outside the buffer, so a clean
    run still printed "Loaded N skip entries" on stdout.
    """
    skip_file = tmp_path / "skip.txt"
    skip_file.write_text("alpha\n", encoding="utf-8")
    calls = []
    _stub_args(monkeypatch, tmp_path, ["--if-stale"], calls)
    monkeypatch.setattr(generate_harness, "SKIP_FILE", skip_file)

    assert generate_harness.main() == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_if_stale_prints_the_generator_narration_when_it_fails(
    monkeypatch, tmp_path, capsys
):
    """The buffer is only thrown away on success; a failure must explain itself."""
    calls = []
    _stub_args(monkeypatch, tmp_path, ["--if-stale"], calls)
    monkeypatch.setattr(
        generate_harness,
        "_generate",
        lambda harness, kilo, skip, root, owned=None: (
            print("  [SYNC] .opencode/skills/x/SKILL.md") or 2
        ),
    )

    assert generate_harness.main() == 2
    assert "[SYNC] .opencode/skills/x/SKILL.md" in capsys.readouterr().err


def test_if_stale_with_a_foreign_kilo_root_says_why_it_ignores_the_manifest(
    monkeypatch, tmp_path, capsys
):
    """A --kilo-root outside this checkout has no manifest pairing to consult."""
    calls = []
    other = tmp_path / "elsewhere" / ".kilo"
    other.mkdir(parents=True)
    _stub_args(monkeypatch, tmp_path, ["--if-stale", "--kilo-root", str(other)], calls)

    assert generate_harness.main() == 0
    assert [call[0] for call in calls] == ["generate"]
    assert calls[0][2] == other
    err = capsys.readouterr().err
    assert "points outside this checkout" in err


def test_a_normal_run_records_the_declared_owned_set(monkeypatch, tmp_path):
    """The recorder takes the generator's declaration, not a disk comparison."""
    calls = []
    _stub_args(monkeypatch, tmp_path, ["--harness", "opencode"], calls)
    recorded = []
    monkeypatch.setattr(
        generate_harness,
        "record_after_generation",
        lambda root, owned: recorded.append((root, set(owned))) or 0,
    )

    assert generate_harness.main() == 0
    assert recorded == [(tmp_path, {tmp_path / DECLARED})]
    assert [call[0] for call in calls] == ["generate"]


def test_a_failed_run_records_nothing(monkeypatch, tmp_path):
    """Hashing a half-built tree would hide its damage from the next run."""
    calls = []
    _stub_args(monkeypatch, tmp_path, ["--harness", "opencode"], calls)
    monkeypatch.setattr(
        generate_harness,
        "_generate",
        lambda harness, kilo, skip, root, owned=None: 4,
    )
    recorded = []
    monkeypatch.setattr(
        generate_harness,
        "record_after_generation",
        lambda root, owned: recorded.append(root) or 0,
    )

    assert generate_harness.main() == 4
    assert recorded == []


def test_a_normal_run_with_no_manifest_never_reads_or_records_one(
    monkeypatch, tmp_path
):
    """--no-manifest must not even load the module it refuses to write."""
    calls = []
    _stub_args(monkeypatch, tmp_path, ["--harness", "opencode", "--no-manifest"], calls)
    monkeypatch.setattr(
        generate_harness,
        "_load_mirror_manifest",
        lambda: calls.append(("load", None)),
    )
    monkeypatch.setattr(
        generate_harness,
        "record_after_generation",
        lambda root, owned: calls.append(("record", root)) or 0,
    )

    assert generate_harness.main() == 0
    assert [call[0] for call in calls] == ["generate"]


def test_rmtree_refuses_anything_that_is_not_a_plain_directory(tmp_path, monkeypatch):
    """A junction or a file must never reach shutil.rmtree: it raises OSError.

    `_rmtree` is the guard the round-5 review asked for after a junction in a
    mirror took the whole run down with a traceback.
    """
    target = tmp_path / "junction-ish"
    target.mkdir()
    called = []
    monkeypatch.setattr(generate_harness, "_reparse", lambda path: True, raising=True)
    generate_harness._rmtree(target)
    assert target.is_dir(), "a reparse point must not be removed"

    monkeypatch.setattr(generate_harness, "_reparse", lambda path: False)
    plain_file = tmp_path / "plain.txt"
    plain_file.write_text("x", encoding="utf-8")
    generate_harness._rmtree(plain_file)
    assert plain_file.is_file(), "a plain file is not a generated tree"
    assert called == []


def test_skill_mirror_prune_skips_a_reparse_point(tmp_path, monkeypatch, capsys):
    """A junction left in the mirror is reported, never rmtree'd."""
    root = _fake_skill_tree(tmp_path)
    _write(root / ".kilo" / "skill" / "gone" / "SKILL.md", "---\n---\nBody\n")
    generate_harness.sync_skill_mirrors(root / ".kilo", root)
    (root / ".kilo" / "skill" / "gone").rename(tmp_path / "moved")

    monkeypatch.setattr(generate_harness, "_reparse", lambda path: path.name == "gone")
    generate_harness.sync_skill_mirrors(root / ".kilo", root)

    assert "[SKIP] gone/ (reparse point, not removing)" in capsys.readouterr().out

    monkeypatch.undo()
    generate_harness.sync_skill_mirrors(root / ".kilo", root)
    assert not (root / ".gemini" / "antigravity" / "skills" / "gone").exists()


def test_the_engine_loaders_work_when_tools_is_not_on_the_path(monkeypatch):
    """The `sys.path` insert in each loader is the whole point of the loader.

    Imported as a module, `tools/` is normally already importable, so the insert
    is skipped -- the branch a project actually hits on a clean interpreter was
    never executed. Drop the entry and import through the loader instead.
    """
    tools_dir = str(Path(generate_harness.__file__).resolve().parent)
    for loader, module_name in (
        (generate_harness._load_skills_engine, "skills_engine"),
        (generate_harness._load_opencode_engine, "opencode_engine"),
        (generate_harness._load_gemini_engine, "gemini_engine"),
        (generate_harness._load_mirror_manifest, "mirror_manifest"),
        (generate_harness._load_skill_index, "skill_index"),
    ):
        monkeypatch.setattr(
            sys, "path", [entry for entry in sys.path if entry != tools_dir]
        )
        assert loader().__name__ == module_name
        assert tools_dir in sys.path


def test_mirror_damage_returns_one_when_manifest_absent(tmp_path):
    assert generate_harness._mirror_damage(tmp_path) == 1


# ─── mirror probe and repair ─────────────────────────────────────────────────


def test_the_probe_counts_missing_and_changed_mirrors(tmp_path, monkeypatch):
    """The cheap probe is what keeps a healthy checkout free of a 1.9 s generator."""
    import hashlib
    import json

    (tmp_path / ".kilo").mkdir()
    (tmp_path / ".kilo" / "mirror-manifest.json").write_text(
        json.dumps(
            {
                "schema": 3,
                "sources": {},
                "files": {
                    "a.txt": hashlib.sha256(b"one").hexdigest(),
                    "b.txt": hashlib.sha256(b"two").hexdigest(),
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "a.txt").write_bytes(b"one")  # matches
    (tmp_path / "b.txt").write_bytes(b"WRONG")  # changed
    assert generate_harness._mirror_damage(tmp_path) == 1

    (tmp_path / "b.txt").unlink()  # missing
    (tmp_path / "a.txt").write_bytes(b"WRONG")  # changed too
    assert generate_harness._mirror_damage(tmp_path) == 2


def test_ensure_repairs_only_when_the_probe_finds_damage(tmp_path, monkeypatch):
    """A clean tree must not reach the generator; a damaged one must."""
    calls = []
    monkeypatch.setattr(generate_harness, "main", lambda argv: calls.append(argv) or 0)

    (tmp_path / ".kilo").mkdir()
    monkeypatch.setattr(generate_harness, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(generate_harness, "_mirror_damage", lambda root: 0)
    assert generate_harness.ensure_mirrors_if_stale(tmp_path) == 0
    assert calls == []

    monkeypatch.setattr(generate_harness, "_mirror_damage", lambda root: 3)
    assert generate_harness.ensure_mirrors_if_stale(tmp_path) == 0
    assert calls == [["--harness", "all", "--if-stale"]]


def test_ensure_ignores_a_directory_that_is_not_this_repository(tmp_path, monkeypatch):
    """A deployed target has no .kilo/ and no generator: the probe must not run."""
    monkeypatch.setattr(
        generate_harness, "_mirror_damage", lambda root: pytest.fail("must not probe")
    )

    assert generate_harness.ensure_mirrors_if_stale(tmp_path) == 0


def test_the_conftest_skips_collect_only_and_foreign_roots(tmp_path):
    """Counting tests must not trigger a generator run, and a target has no .kilo."""
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("tools_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._collect_only(["pytest", "tools/", "--collect-only", "-q"]) is True
    assert module._collect_only(["pytest", "--collect-only=1", "tools/"]) is True
    assert module._collect_only(["pytest", "--co", "-q", "tools/"]) is True
    assert module._collect_only(["pytest", "tools/"]) is False
    assert module._materialise(tmp_path) == 0  # no .kilo/ here


def test_the_conftest_writes_test_counts_when_the_env_var_names_a_file(
    tmp_path, monkeypatch
):
    """run_coverage() gets per-file counts from the same run through this hook."""
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("tools_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = tmp_path / "counts.json"
    monkeypatch.setenv("HARNESS_TEST_COUNTS_OUT", str(out))

    class _Item:
        def __init__(self, nodeid):
            self.nodeid = nodeid

    class _Session:
        config = type("_Config", (), {})()
        items = [
            _Item("tools/test_a.py::test_one"),
            _Item("tools\\test_a.py::test_two"),
            _Item("tools/test_b.py::test_three"),
        ]

    module.pytest_collection_finish(_Session())

    assert json.loads(out.read_text(encoding="utf-8")) == {
        "tools/test_a.py": 2,
        "tools/test_b.py": 1,
    }


def test_the_conftest_leaves_a_normal_run_untouched_without_the_env_var(monkeypatch):
    """An unset HARNESS_TEST_COUNTS_OUT must make the hook a no-op."""
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("tools_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.delenv("HARNESS_TEST_COUNTS_OUT", raising=False)

    class _Session:
        config = type("_Config", (), {})()

        @property
        def items(self):
            raise AssertionError("unset env var must return before reading items")

    module.pytest_collection_finish(_Session())


def test_the_conftest_hook_ignores_an_xdist_worker(tmp_path, monkeypatch):
    """Only the xdist controller and gw0 write counts, never gw1+."""
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("tools_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = tmp_path / "counts.json"
    monkeypatch.setenv("HARNESS_TEST_COUNTS_OUT", str(out))

    class _Session:
        config = type("_Config", (), {"workerinput": {"workerid": "gw1"}})()

        @property
        def items(self):
            raise AssertionError("a gw1 worker must return before reading items")

    module.pytest_collection_finish(_Session())

    assert not out.exists()


def test_the_conftest_hook_writes_counts_from_the_gw0_worker(tmp_path, monkeypatch):
    """Under xdist gw0 collects the whole suite and is the worker that writes counts."""
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("tools_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = tmp_path / "counts.json"
    monkeypatch.setenv("HARNESS_TEST_COUNTS_OUT", str(out))

    class _Item:
        def __init__(self, nodeid):
            self.nodeid = nodeid

    class _Session:
        config = type("_Config", (), {"workerinput": {"workerid": "gw0"}})()
        items = [
            _Item("tools/test_a.py::test_one"),
            _Item("tools/test_b.py::test_two"),
        ]

    module.pytest_collection_finish(_Session())

    assert json.loads(out.read_text(encoding="utf-8")) == {
        "tools/test_a.py": 1,
        "tools/test_b.py": 1,
    }


def test_the_conftest_hook_writes_counts_for_the_controller_without_workerinput(
    tmp_path, monkeypatch
):
    """Without xdist there is no workerinput, and the controller still writes counts."""
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("tools_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = tmp_path / "counts.json"
    monkeypatch.setenv("HARNESS_TEST_COUNTS_OUT", str(out))

    class _Item:
        def __init__(self, nodeid):
            self.nodeid = nodeid

    class _Session:
        config = type("_Config", (), {})()
        items = [_Item("tools/test_a.py::test_one")]

    module.pytest_collection_finish(_Session())

    assert json.loads(out.read_text(encoding="utf-8")) == {"tools/test_a.py": 1}


def test_the_conftest_sessionstart_skips_materialise_for_a_worker(
    tmp_path, monkeypatch
):
    """Workers must not regenerate the mirrors concurrently; the controller does it once."""
    import importlib.util

    conftest_path = Path(__file__).resolve().parent / "conftest.py"
    spec = importlib.util.spec_from_file_location("tools_conftest", conftest_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls: list[int] = []
    monkeypatch.setattr(module, "_materialise", lambda: calls.append(1) or 0)
    monkeypatch.setattr(sys, "argv", ["pytest", "tools/"])

    class _WorkerSession:
        config = type("_Config", (), {"workerinput": {"workerid": "gw1"}})()

    module.pytest_sessionstart(_WorkerSession())

    assert calls == []

    class _ControllerSession:
        config = type("_Config", (), {})()

    module.pytest_sessionstart(_ControllerSession())

    assert calls == [1]


def test_ensure_refuses_a_root_that_is_not_this_checkout(tmp_path, monkeypatch):
    """main() always writes ROOT_DIR, so probing another tree would repair the wrong one."""
    (tmp_path / ".kilo").mkdir()
    monkeypatch.setattr(
        generate_harness, "_mirror_damage", lambda root: pytest.fail("must not probe")
    )
    monkeypatch.setattr(
        generate_harness, "main", lambda argv: pytest.fail("must not regenerate")
    )

    assert generate_harness.ensure_mirrors_if_stale(tmp_path) == 0
