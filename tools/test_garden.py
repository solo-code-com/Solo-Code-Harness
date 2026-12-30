#!/usr/bin/env python3
"""
Garden Drift-Detection Tests
============================
Unit tests for tools/garden.py's content-level drift checks. Filename-only
parity (a file exists in both .kilo/ and a mirror engine) previously let
real content drift (e.g. .claude/memory/MEMORY.md 19 lines behind source,
or .copilot/.gemini skill bodies silently missing whole sections) go
undetected for a long time. These tests guard the fix: check_memory(),
check_instruction_content(), and check_skill_content() must diff actual
file content, not just names.

Usage:
    python -m pytest tools/test_garden.py -v
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import garden, skill_index  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ─── check_memory (content diff) ────────────────────────────────────────────


# ─── check_instruction_content ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("src_text", "dst_text", "expected_drift"),
    [
        pytest.param(
            "line one\nline two\n",
            "line one\nline TWO (different)\n",
            True,
            id="detects-drift",
        ),
        pytest.param("same text\n", "same text\n", None, id="clean-when-identical"),
        pytest.param(None, None, None, id="missing-dirs-silent"),
    ],
)
def test_check_instruction_content(tmp_path, src_text, dst_text, expected_drift):
    src, dst = tmp_path / "src", tmp_path / "dst"
    if src_text is not None:
        _write(src / "instruction" / "rules-git.md", src_text)
        _write(dst / "instruction" / "rules-git.md", dst_text)
    issues = garden.check_instruction_content(src, dst, ".example")
    if expected_drift:
        assert any("rules-git.md" in i and "Content drift" in i for i in issues)
    else:
        assert issues == []


# ─── check_skill_content (frontmatter-agnostic) ─────────────────────────────


def test_check_skill_content_ignores_frontmatter_differences(tmp_path):
    """Copilot legitimately uses a different frontmatter schema (quoted
    description + license field) -- that alone must NOT be flagged."""
    src, dst = tmp_path / "src", tmp_path / "dst_skill"
    _write(
        src / "skill" / "plan" / "SKILL.md",
        "---\ndescription: Plan mode.\ndisable-model-invocation: true\n---\n"
        "# Plan\nBody text.\n",
    )
    _write(
        dst / "plan" / "SKILL.md",
        '---\ndescription: "Plan mode."\nlicense: MIT\n---\n# Plan\nBody text.\n',
    )
    assert garden.check_skill_content(src, dst, ".copilot") == []


def test_check_skill_content_detects_body_drift(tmp_path):
    """A real body difference (missing section) must be flagged even though
    frontmatter matches exactly."""
    src, dst = tmp_path / "src", tmp_path / "dst_skill"
    _write(
        src / "skill" / "code-review-expert" / "SKILL.md",
        "---\ndescription: x\n---\n# Title\nParagraph one.\n## Extra Section\nDetail.\n",
    )
    _write(
        dst / "code-review-expert" / "SKILL.md",
        "---\ndescription: x\n---\n# Title\nParagraph one.\n",
    )
    issues = garden.check_skill_content(src, dst, ".copilot")
    assert any("code-review-expert" in i and "Content drift" in i for i in issues)


def test_check_skill_content_missing_dirs_is_silent(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst_skill"
    assert garden.check_skill_content(src, dst, ".copilot") == []


def test_check_skill_content_skips_skills_missing_on_either_side(tmp_path):
    """A skill that only exists on one side is skill-parity's job, not
    content drift's -- must not raise or false-flag here."""
    src, dst = tmp_path / "src", tmp_path / "dst_skill"
    _write(src / "skill" / "only-in-src" / "SKILL.md", "---\n---\nbody\n")
    dst.mkdir(parents=True)
    assert garden.check_skill_content(src, dst, ".copilot") == []


def test_check_skill_content_reports_the_real_destination_dirname(tmp_path):
    """The reported path must name the directory actually checked.

    The Gemini engine mirrors skills into `skills/` (plural) while Copilot
    uses `skill/`. The message hardcoded "/skill/", so every Gemini drift
    pointed at a path that does not exist on disk -- following it led
    nowhere. Every other test here passed a dst named `dst_skill`, so none
    of them could catch it.
    """
    src = tmp_path / "src"
    _write(src / "skill" / "wayfinder" / "SKILL.md", "---\n---\nbody A\n")

    plural = tmp_path / "antigravity" / "skills"
    _write(plural / "wayfinder" / "SKILL.md", "---\n---\nbody B\n")
    issue = garden.check_skill_content(src, plural, ".gemini/antigravity")[0]
    assert ".gemini/antigravity/skills/wayfinder/SKILL.md" in issue

    singular = tmp_path / "copilot" / "skill"
    _write(singular / "wayfinder" / "SKILL.md", "---\n---\nbody B\n")
    issue = garden.check_skill_content(src, singular, ".copilot")[0]
    assert ".copilot/skill/wayfinder/SKILL.md" in issue


@pytest.mark.parametrize(
    ("src_extra", "dst_extra", "expected_parts"),
    [
        pytest.param(
            {"shared/models.md": "current content\n"},
            {"shared/models.md": "stale content\n"},
            ("shared/models.md", "Content drift"),
            id="detects-subdirectory-drift",
        ),
        pytest.param(
            {"shared/new-file.md": "content\n"},
            {"shared/new-file.md": None},
            ("shared/new-file.md", "is missing"),
            id="detects-missing-subdirectory-file",
        ),
        pytest.param(
            {},
            {"shared/leftover.md": "stale\n"},
            ("shared/leftover.md", "no counterpart"),
            id="detects-extra-stale-subdirectory-file",
        ),
        pytest.param(
            {"shared/models.md": "same\n"},
            {"shared/models.md": "same\n"},
            None,
            id="ignores-matching-subdirectory-files",
        ),
    ],
)
def test_check_skill_content_subdirectory_files(
    tmp_path, src_extra, dst_extra, expected_parts
):
    """A stale shared/*.md file must be flagged; a matching one must not."""
    src, dst = tmp_path / "src", tmp_path / "dst_skill"
    _write(src / "skill" / "claude-api" / "SKILL.md", "---\n---\nbody\n")
    _write(dst / "claude-api" / "SKILL.md", "---\n---\nbody\n")
    for rel, text in src_extra.items():
        _write(src / "skill" / "claude-api" / rel, text)
    for rel, text in dst_extra.items():
        path = dst / "claude-api" / rel
        if text is None:
            path.parent.mkdir(parents=True, exist_ok=True)
        else:
            _write(path, text)
    issues = garden.check_skill_content(src, dst, ".copilot")
    if expected_parts is None:
        assert issues == []
    else:
        needle, phrase = expected_parts
        assert any(needle in i and phrase in i for i in issues)


# ─── _split_frontmatter ──────────────────────────────────────────────────────


def test_split_frontmatter_with_delimiters():
    text = "---\nkey: value\n---\nBody line.\n"
    fm, body = garden._split_frontmatter(text)
    assert fm == "---\nkey: value\n---\n"
    assert body == "Body line.\n"


def test_split_frontmatter_without_delimiters():
    text = "No frontmatter here.\n"
    fm, body = garden._split_frontmatter(text)
    assert fm == ""
    assert body == text


# ─── Live repo regression guard ─────────────────────────────────────────────


def test_live_repo_has_zero_skill_content_drift():
    kilo = ROOT / ".kilo"
    assert (
        garden.check_skill_content(kilo, ROOT / ".copilot" / "skill", ".copilot") == []
    )
    assert (
        garden.check_skill_content(
            kilo, ROOT / ".gemini" / "antigravity" / "skills", ".gemini/antigravity"
        )
        == []
    )


def test_live_repo_has_zero_instruction_content_drift():
    kilo = ROOT / ".kilo"
    assert garden.check_instruction_content(kilo, ROOT / ".copilot", ".copilot") == []
    assert (
        garden.check_instruction_content(
            kilo, ROOT / ".gemini" / "antigravity", ".gemini/antigravity"
        )
        == []
    )


def _normalise_dashes(text: str) -> str:
    """AGENTS.md uses an em dash where the CLAUDE.md template uses two hyphens."""
    return text.replace("\u2014", "--")


def test_check_doc_counts_detects_wrong_count(tmp_path):
    # Set up .kilo/ structure
    kilo = tmp_path / ".kilo"
    (kilo / "skill" / "skill-a").mkdir(parents=True)
    (kilo / "agents").mkdir(parents=True)
    (kilo / "agents" / "agent-a.md").write_text("body", encoding="utf-8")
    (kilo / "command").mkdir(parents=True)
    (kilo / "command" / "command-a.md").write_text("body", encoding="utf-8")
    (kilo / "instruction").mkdir(parents=True)
    (kilo / "instruction" / "instruction-a.md").write_text("body", encoding="utf-8")

    # Write a test file with a wrong count
    (tmp_path / "AGENTS.md").write_text(
        "Solo-Code Harness active: 2 skills, 1 agent.", encoding="utf-8"
    )

    issues = garden.check_doc_counts(root=tmp_path)
    assert len(issues) > 0
    assert any("claimed 2 skills, but ground truth is 1" in i for i in issues)


def test_check_doc_counts_clean_when_correct(tmp_path):
    # Set up .kilo/ structure
    kilo = tmp_path / ".kilo"
    (kilo / "skill" / "skill-a").mkdir(parents=True)
    (kilo / "agents").mkdir(parents=True)
    (kilo / "agents" / "agent-a.md").write_text("body", encoding="utf-8")
    (kilo / "command").mkdir(parents=True)
    (kilo / "command" / "command-a.md").write_text("body", encoding="utf-8")
    (kilo / "instruction").mkdir(parents=True)
    (kilo / "instruction" / "instruction-a.md").write_text("body", encoding="utf-8")

    # Write a test file with correct count
    (tmp_path / "AGENTS.md").write_text(
        "Solo-Code Harness active: 1 skill, 1 agent.", encoding="utf-8"
    )

    issues = garden.check_doc_counts(root=tmp_path)
    assert issues == []


def _make_engines(tmp_path, *, gemini_commands: int = 2):
    """Build a minimal multi-engine tree.

    .kilo/ gets 1 skill + 1 agent + 1 command + 1 instruction;
    .gemini/antigravity/ gets the same but a configurable command count, so a
    genuine per-engine divergence can be exercised.
    """
    kilo = tmp_path / ".kilo"
    (kilo / "skill" / "skill-a").mkdir(parents=True)
    for sub, name in (
        ("agents", "agent-a.md"),
        ("command", "command-a.md"),
        ("instruction", "instruction-a.md"),
    ):
        (kilo / sub).mkdir(parents=True, exist_ok=True)
        (kilo / sub / name).write_text("body", encoding="utf-8")

    gem = tmp_path / ".gemini" / "antigravity"
    (gem / "skills" / "skill-a").mkdir(parents=True)
    (gem / "agents").mkdir(parents=True)
    (gem / "agents" / "agent-a.md").write_text("body", encoding="utf-8")
    (gem / "commands").mkdir(parents=True)
    for i in range(gemini_commands):
        (gem / "commands" / f"cmd-{i}.md").write_text("body", encoding="utf-8")
    return kilo, gem


def test_check_doc_counts_respects_engine_divergence(tmp_path):
    """A line describing `.gemini/` is measured against .gemini/, not .kilo/.

    Engines legitimately differ — .gemini/ ships fewer commands than .kilo/ —
    so comparing every number to the source of truth reports false drift.
    """
    _make_engines(tmp_path, gemini_commands=2)

    (tmp_path / "README.md").write_text(
        "| `.gemini/` | Gemini: skills (1), commands (2) |\n", encoding="utf-8"
    )

    assert garden.check_doc_counts(root=tmp_path) == []


def test_check_doc_counts_flags_wrong_count_for_named_engine(tmp_path):
    """Per-engine resolution must still catch a count that is wrong *for that engine*."""
    _make_engines(tmp_path, gemini_commands=2)

    (tmp_path / "README.md").write_text(
        "| `.gemini/` | Gemini: skills (1), commands (7) |\n", encoding="utf-8"
    )

    issues = garden.check_doc_counts(root=tmp_path)
    assert any(
        "claimed 7 commands" in i and "ground truth is 2" in i and ".gemini/" in i
        for i in issues
    ), issues


def test_check_doc_counts_unnamed_line_falls_back_to_kilo(tmp_path):
    """A line naming no engine is checked against .kilo/, the source of truth."""
    _make_engines(tmp_path, gemini_commands=2)

    (tmp_path / "AGENTS.md").write_text(
        "Harness active: 1 skill, 2 commands.", encoding="utf-8"
    )

    issues = garden.check_doc_counts(root=tmp_path)
    assert any("claimed 2 commands, but ground truth is 1" in i for i in issues), issues


def test_check_doc_counts_reports_an_unreadable_doc_file(tmp_path, monkeypatch):
    """An unreadable doc file is one issue naming it, never a traceback."""
    _make_engines(tmp_path)
    agents = tmp_path / "AGENTS.md"
    agents.write_text("Harness active: 1 skill.", encoding="utf-8")
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == agents:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    issues = garden.check_doc_counts(root=tmp_path)

    assert len(issues) == 1, issues
    assert "Could not read file AGENTS.md" in issues[0]


def test_count_pattern_reads_a_thousands_separator():
    r"""`1,000 agents` is one count of 1000, not a claim about zero agents.

    The ungrouped (\d+) capture started at "000", so a doc line stating the
    runtime's own agent cap was reported as claiming 0 agents against 16.
    """
    match = re.search(
        garden._COUNT_PATTERN + r"\s+agents?\b", "capped at 1,000 agents per run"
    )
    assert match is not None
    assert int(match.group(1).replace(",", "")) == 1000


# ── check_doc_paths ──────────────────────────────────────────────────────


def _doc_paths_fixture(tmp_path):
    """Minimal repo: one real tool + a docs file citing paths."""
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "real.py").write_text("x", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("files", "dirs", "expected_parts"),
    [
        pytest.param(
            {"AGENTS.md": "Run `tools/ghost.py` before shipping.\n"},
            (),
            ("tools/ghost.py", "AGENTS.md:1"),
            id="detects-missing-path",
        ),
        pytest.param(
            {"AGENTS.md": "Run `tools/real.py`.\n"},
            (),
            None,
            id="clean-when-path-exists",
        ),
        pytest.param(
            {
                "AGENTS.md": "For example, edit `src/models/user.py` or `path/to/file.json`.\n"
            },
            (),
            None,
            id="ignores-generic-examples",
        ),
        pytest.param(
            {"AGENTS.md": "The rulebook is at ROOT, not `tools/old_location.py`.\n"},
            (),
            None,
            id="respects-negation-marker",
        ),
        pytest.param(
            {"AGENTS.md": "Checkpoints land in `.solocode/context-checkpoint.json`.\n"},
            (".solocode",),
            None,
            id="skips-runtime-generated",
        ),
        pytest.param(
            {"AGENTS.md": "Session logs live in `.kilo/logs/session.json`.\n"},
            (".kilo",),
            None,
            id="skips-runtime-prefix-inside-a-top-level-dir",
        ),
        pytest.param(
            {
                "decisions-archive.md": "We removed `tools/gone.py`.\n",
                "plans/old.md": "Touch `tools/gone.py`.\n",
            },
            ("plans",),
            None,
            id="skips-archives-and-plans",
        ),
    ],
)
def test_check_doc_paths(tmp_path, files, dirs, expected_parts):
    root = _doc_paths_fixture(tmp_path)
    for rel in dirs:
        (root / rel).mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        _write(root / rel, text)
    issues = garden.check_doc_paths(root=root)
    if expected_parts is None:
        assert issues == []
    else:
        for needle in expected_parts:
            assert any(needle in i for i in issues), issues


# ── _TreeIndex (one pruned walk) ─────────────────────────────────────────


def test_tree_index_prunes_skipped_directories(tmp_path):
    """A pruned directory never reaches the index, so nothing scans it.

    `root.rglob("*.md")` paid for .solocode/restore/'s 1089 snapshots before
    the per-file skip filter ran -- 129s to find the same 683 documents a
    directory-level prune finds in 0.05s.
    """
    root = _doc_paths_fixture(tmp_path)
    _write(root / ".solocode" / "deep" / "x.md", "Run `tools/ghost.py`.\n")

    assert garden.check_doc_paths(root=root) == []
    assert not any(p.name == "x.md" for p in garden.build_tree_index(root).md_files)


def test_staged_filter_limits_markdown(tmp_path, monkeypatch):
    """--staged keeps only the markdown git reports as staged."""
    root = _doc_paths_fixture(tmp_path)
    _write(root / "staged.md", "Run `tools/ghost.py`.\n")
    _write(root / "unstaged.md", "Run `tools/ghost.py` too.\n")
    staged = (root / "staged.md").resolve()
    monkeypatch.setattr(garden, "_staged_paths", lambda _root: {staged})

    index = garden.build_tree_index(root)
    garden.restrict_index_to_staged(index, root)

    assert [p.name for p in index.md_files] == ["staged.md"]


def test_staged_filter_keeps_the_enforcement_verdict(tmp_path, monkeypatch):
    """--staged narrows which docs are scanned, not what a cited script does.

    Pruning `by_name` too made the script lookup miss, and a miss is read as
    "missing file is check_doc_paths' job" -- so an advisory script claimed to
    block was reported by the full scan and silently passed by --staged.
    """
    root = tmp_path
    _write(root / "tools" / "advisory.py", "import sys\nsys.exit(0)\n")
    _write(root / "doc.md", "`tools/advisory.py` will block the commit.\n")
    monkeypatch.setattr(
        garden, "_staged_paths", lambda _root: {(root / "doc.md").resolve()}
    )

    index = garden.build_tree_index(root)
    garden.restrict_index_to_staged(index, root)

    issues = garden.check_enforcement_claims(root, index=index)
    assert any("tools/advisory.py" in i for i in issues), issues


# ── check_doc_flags ──────────────────────────────────────────────────────


def _flag_fixture(tmp_path, script_body: str):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "cli.py").write_text(script_body, encoding="utf-8")
    return tmp_path


_ARGPARSE_CLI = (
    "import argparse\n"
    "p = argparse.ArgumentParser()\n"
    "p.add_argument('--real')\n"
    "p.parse_args()\n"
)


@pytest.mark.parametrize(
    ("script_body", "doc", "expected_part"),
    [
        pytest.param(
            _ARGPARSE_CLI,
            "Run `python tools/cli.py --bogus` nightly.",
            "--bogus",
            id="detects-unknown-flag",
        ),
        pytest.param(
            _ARGPARSE_CLI,
            "Run `python tools/cli.py --real x`.",
            None,
            id="accepts-real-flag",
        ),
        pytest.param(
            (
                "import argparse\n"
                "p = argparse.ArgumentParser()\n"
                "sub = p.add_subparsers(dest='cmd')\n"
                "s = sub.add_parser('sessions')\n"
                "s.add_argument('--limit', type=int)\n"
                "p.parse_args()\n"
            ),
            "Run `python tools/cli.py sessions --limit 10`.",
            None,
            id="accepts-subcommand-flag",
        ),
        pytest.param(
            "import sys\nstrict = '--strict' in sys.argv\nprint('strict:', strict)\n",
            "Run `python tools/cli.py --strict`.",
            None,
            id="accepts-hand-rolled-argv-flag",
        ),
    ],
)
def test_check_doc_flags(tmp_path, script_body, doc, expected_part):
    root = _flag_fixture(tmp_path, script_body)
    _write(root / "AGENTS.md", doc)
    issues = garden.check_doc_flags(root=root)
    if expected_part is None:
        assert issues == []
    else:
        assert any(expected_part in i for i in issues), issues


def test_script_flag_surface_does_not_spawn(tmp_path, monkeypatch):
    """The surface is read from source; no script is run to list its flags."""

    def _boom(*_args, **_kwargs):
        raise AssertionError("must not spawn")

    monkeypatch.setattr(garden.subprocess, "run", _boom)
    root = _flag_fixture(
        tmp_path,
        (
            "import argparse\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--alpha')\n"
            "sub = p.add_subparsers(dest='cmd')\n"
            "s = sub.add_parser('beta')\n"
            "s.add_argument('--gamma')\n"
            "p.parse_args()\n"
        ),
    )

    surface = garden._script_flag_surface(root, "tools/cli.py")

    assert "--alpha" in surface
    assert "beta" in surface
    assert "--gamma" in surface
    assert "--help" in surface


def test_script_flag_surface_hand_rolled_parser(tmp_path):
    """A script with no argparse exposes its flags only as literals."""
    root = _flag_fixture(
        tmp_path, "import sys\ndelta = '--delta' in sys.argv\nprint(delta)\n"
    )

    surface = garden._script_flag_surface(root, "tools/cli.py")

    assert "--delta" in surface
    # No argparse parser, so argparse never adds --help to this script.
    assert "--help" not in surface


# --- check_enforcement_claims ------------------------------------------------


def _enforce_fixture(tmp_path, hook_src: str, doc: str):
    root = tmp_path
    (root / ".kilo" / "hooks").mkdir(parents=True)
    (root / ".kilo" / "hooks" / "gate.js").write_text(hook_src, encoding="utf-8")
    (root / "AGENTS.md").write_text(doc, encoding="utf-8")
    return root


_ADVISORY_HOOK = "console.error('warn');\nprocess.exit(0);\n"
_BLOCKING_HOOK = "console.error('nope');\nprocess.exit(2);\n"


@pytest.mark.parametrize(
    ("hook_src", "doc", "expected_part"),
    [
        pytest.param(
            _ADVISORY_HOOK,
            "`gate.js` will block the commit.",
            "gate.js",
            id="detects-advisory-hook",
        ),
        pytest.param(
            _BLOCKING_HOOK,
            "`gate.js` will block the commit.",
            None,
            id="accepts-real-blocker",
        ),
        pytest.param(
            _ADVISORY_HOOK,
            "Hook `gate.js` sẽ chặn commit của bạn.",
            "gate.js",
            id="detects-vietnamese-claim",
        ),
        pytest.param(
            _ADVISORY_HOOK,
            "The review process will block bad commits.",
            None,
            id="ignores-prose-without-script",
        ),
        pytest.param(
            _ADVISORY_HOOK,
            "`gate.js` no longer blocks the commit — it is advisory only.",
            None,
            id="respects-negation-marker",
        ),
    ],
)
def test_check_enforcement_claims(tmp_path, hook_src, doc, expected_part):
    root = _enforce_fixture(tmp_path, hook_src, doc)
    issues = garden.check_enforcement_claims(root=root)
    if expected_part is None:
        assert issues == []
    else:
        assert any(expected_part in i for i in issues), issues


def test_enforcement_claims_uses_the_index(tmp_path):
    """A nested script resolves by basename through the index, and is re-read."""
    root = tmp_path
    script = root / "tools" / "sub" / "blocker.py"
    _write(script, "import sys\nsys.exit(2)\n")
    _write(root / "AGENTS.md", "`tools/sub/blocker.py` will block the commit.\n")

    assert garden.check_enforcement_claims(root=root) == []

    _write(script, "process.exit(0)\n")
    issues = garden.check_enforcement_claims(root=root)
    assert any("tools/sub/blocker.py" in i for i in issues), issues


# --- check_skill_refs --------------------------------------------------------


def _skillref_fixture(tmp_path, body: str):
    root = tmp_path
    for name in ("plan", "testing-patterns"):
        d = root / ".kilo" / "skill" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    (root / ".kilo" / "agents").mkdir(parents=True)
    (root / ".kilo" / "agents" / "tdd-guide.md").write_text("x", encoding="utf-8")
    (root / ".kilo" / "command").mkdir(parents=True)
    (root / ".kilo" / "skill" / "plan" / "SKILL.md").write_text(body, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("body", "expected_part"),
    [
        pytest.param(
            "See `test-driven-development` skill.\n",
            "test-driven-development",
            id="detects-phantom-in-prose",
        ),
        pytest.param(
            "    - Writing tests? ----> test-driven-development\n",
            "test-driven-development",
            id="detects-phantom-in-router-arrow",
        ),
        pytest.param(
            "Follow `skills/test-driven-development/SKILL.md`.\n",
            "test-driven-development",
            id="detects-phantom-in-path-form",
        ),
        pytest.param(
            "See `testing-patterns` skill.\n",
            None,
            id="accepts-real-skill",
        ),
        pytest.param(
            "Delegate to `tdd-guide` skill.\n",
            None,
            id="accepts-agent-name",
        ),
        pytest.param(
            "```\ndecompose  ----> research  ----> verdict\n```\n",
            None,
            id="ignores-pipeline-diagram",
        ),
        pytest.param(
            "Install `express-rate-limit` and set disable-model-invocation.\n",
            None,
            id="ignores-npm-package",
        ),
        pytest.param(
            "The `test-driven-development` skill was removed.\n",
            None,
            id="respects-negation-marker",
        ),
    ],
)
def test_check_skill_refs(tmp_path, body, expected_part):
    root = _skillref_fixture(tmp_path, body)
    issues = garden.check_skill_refs(root=root)
    if expected_part is None:
        assert issues == []
    else:
        assert any(expected_part in i for i in issues), issues


def test_check_doc_flags_detects_missing_script(tmp_path):
    """A fenced `python tools/x.py --flag` where x.py is in the wrong dir.

    check_doc_paths() only reads backticked paths, so a command inside a
    ```bash fence was invisible to both checks -- gate-check.md ran
    `python tools/eval_harness.py --min-score 60` when the script lives in
    .github/scripts/ and no such flag ever existed.
    """
    root = _flag_fixture(tmp_path, _ARGPARSE_CLI)
    (root / "AGENTS.md").write_text(
        "```bash\npython tools/missing.py --real\n```", encoding="utf-8"
    )
    issues = garden.check_doc_flags(root=root)
    assert any("no such script" in i for i in issues), issues


# --- check_pattern_counts ----------------------------------------------------


_GUARD_SRC = """\
BLOCK_PATTERNS = [
    ("a", 1),
    ("b", 2),
    ("c", 3),
]

SECRET_PATTERNS: list[tuple[str, str]] = [
    ("x", "1"),
    ("y", "2"),
]
"""


def _pattern_fixture(tmp_path, doc: str):
    root = tmp_path
    # The pattern lists moved to tools/guard_rules.py on 2026-11-23; the fixture
    # follows the source of truth, not the old hook path.
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "guard_rules.py").write_text(_GUARD_SRC, encoding="utf-8")
    (root / "README.md").write_text(doc, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("doc", "with_guard_source", "expected_part"),
    [
        pytest.param(
            "3 destructive patterns + 1 secret patterns\n",
            True,
            "SECRET_PATTERNS",
            id="detects-understated-claim",
        ),
        pytest.param(
            "99 destructive patterns\n",
            True,
            "BLOCK_PATTERNS",
            id="detects-overstated-claim",
        ),
        pytest.param(
            "3 destructive patterns + 2 secret patterns\n",
            True,
            None,
            id="accepts-correct-claim",
        ),
        pytest.param(
            "33 destructive patterns\n",
            False,
            None,
            id="ignores-missing-source",
        ),
    ],
)
def test_check_pattern_counts(tmp_path, doc, with_guard_source, expected_part):
    if with_guard_source:
        root = _pattern_fixture(tmp_path, doc)
    else:
        root = tmp_path
        _write(root / "README.md", doc)
    issues = garden.check_pattern_counts(root=root)
    if expected_part is None:
        assert issues == []
    else:
        assert any(expected_part in i for i in issues), issues


def test_check_pattern_counts_matches_live_repo():
    """Pins the live README against the live guard.py, both directions."""
    assert garden.check_pattern_counts(root=garden.ROOT) == []


# --- check_launcher_defaults -------------------------------------------------


# Verbatim shape of the real bug (claude-env.ps1 before 4bc5bdb): the arg
# loop can clear the flag, but the no-arg path hardcodes it anyway.
_LAUNCHER_UNCONDITIONAL = """\
$useBare = $true
if ($normalizedArgs.Count -gt 0) {
    & claude @normalizedArgs
}
else {
    & claude --bare
}
"""

# The fix: --bare only reaches the process when the user asked for it.
_LAUNCHER_OPTIN = """\
$useBare = $false
foreach ($arg in $claudeArgs) {
    if ($arg -eq "--bare") { $useBare = $true }
}
if ($useBare) {
    Write-Warning "--bare: hooks are DISABLED for this session."
}
& claude @normalizedArgs
"""


def _launcher_fixture(tmp_path, src: str, name: str = "claude-env.ps1"):
    (tmp_path / name).write_text(src, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("src", "name", "expected_part"),
    [
        pytest.param(
            _LAUNCHER_UNCONDITIONAL,
            "claude-env.ps1",
            "--bare",
            id="detects-unconditional-bare",
        ),
        pytest.param(
            _LAUNCHER_OPTIN,
            "claude-env.ps1",
            None,
            id="accepts-optin-bare",
        ),
        pytest.param(
            "& claude --safe-mode\n",
            "claude-env.ps1",
            "--safe-mode",
            id="detects-safe-mode",
        ),
        pytest.param(
            "# Default to --bare unless overridden.\n& claude\n",
            "claude-env.ps1",
            None,
            id="ignores-comments",
        ),
        pytest.param(
            "Write-Host '--bare'\n",
            "notes.ps1",
            None,
            id="ignores-unrelated-script",
        ),
    ],
)
def test_check_launcher_defaults(tmp_path, src, name, expected_part):
    root = _launcher_fixture(tmp_path, src, name=name)
    issues = garden.check_launcher_defaults(root=root)
    if expected_part is None:
        assert issues == []
    else:
        assert any(expected_part in i for i in issues), issues


def test_check_launcher_defaults_matches_live_repo():
    """Pins the live launchers: neither may disable the harness by default."""
    assert garden.check_launcher_defaults(root=garden.ROOT) == []


# --- check_api_key_approval --------------------------------------------------


def _write_key_config(tmp_path, approved, rejected):
    """Point HOME at a temp dir holding a synthetic ~/.claude.json."""
    cfg = tmp_path / ".claude.json"
    cfg.write_text(
        json.dumps(
            {"customApiKeyResponses": {"approved": approved, "rejected": rejected}}
        ),
        encoding="utf-8",
    )
    return cfg


# ─── _doc_scan_skip_dirs (reference-repo exclusion) ─────────────────────────
#
# Reference repos (unpacked upstream projects) used to be excluded by a
# hardcoded name list. That list named 17 repos -- all since deleted -- while
# the one repo actually on disk was absent from it, so the doc-scanning checks
# walked it and reported 169 drift issues that were not the harness's own.
# These tests pin the replacement signal: zero tracked files == reference repo.


def _git(tmp_path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, check=True)


def _init_repo(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")


def test_doc_scan_skips_untracked_reference_repo(tmp_path):
    _init_repo(tmp_path)
    _write(tmp_path / "tools" / "real.py", "x = 1\n")
    _git(tmp_path, "add", "tools/real.py")
    _git(tmp_path, "commit", "-qm", "init")
    _write(tmp_path / "vendored-repo" / "SKILL.md", "# unpacked upstream\n")

    skip = garden._doc_scan_skip_dirs(tmp_path)

    assert "vendored-repo" in skip


def test_doc_scan_keeps_tracked_dir_holding_untracked_files(tmp_path):
    """`git ls-files --others --directory` collapses a fully-untracked *nested*
    directory into a `tools/newsub/` entry; taking its first path segment
    promotes that to `tools` and excludes the entire harness directory.
    Adding one new unstaged subdirectory under tools/ or .claude/ -- routine
    during development -- would have silenced the gate over that whole tree.
    Only directories with zero tracked files anywhere beneath them may be
    skipped."""
    _init_repo(tmp_path)
    _write(tmp_path / "tools" / "real.py", "x = 1\n")
    _git(tmp_path, "add", "tools/real.py")
    _git(tmp_path, "commit", "-qm", "init")
    # A brand-new, entirely unstaged subdirectory -- git collapses this to
    # `tools/newsub/`, whose first segment is the tracked dir `tools`.
    _write(tmp_path / "tools" / "newsub" / "a.py", "x = 1\n")

    skip = garden._doc_scan_skip_dirs(tmp_path)

    assert "tools" not in skip


def test_doc_scan_falls_back_to_static_set_outside_git(tmp_path):
    """Outside a git repo the scan must check everything rather than silently
    skipping real drift."""
    _write(tmp_path / "somedir" / "a.md", "# x\n")

    skip = garden._doc_scan_skip_dirs(tmp_path)

    assert skip == garden._SCAN_SKIP_DIRS
    assert "somedir" not in skip


# ─── check_agent_permissions / check_claude_agent_tools ─────────────────────

_AGENT_ALLOW = """---
name: reviewer
permission:
  edit: allow
  read: allow
---

Body.
"""

_AGENT_DENY = """---
name: reviewer
permission:
  edit: deny
  read: allow
---

Body.
"""


def test_permission_block_keeps_scalar_and_nested_rules(tmp_path):
    agent = tmp_path / "a.md"
    _write(
        agent,
        "---\nname: a\npermission:\n  edit: allow\n  bash:\n"
        '    "*": deny\n    "git diff*": allow\n---\nbody\n',
    )

    assert garden._permission_block(agent) == (
        'permission:\n  edit: allow\n  bash:\n    "*": deny\n    "git diff*": allow'
    )


def test_permission_block_absent_is_empty(tmp_path):
    agent = tmp_path / "a.md"
    _write(agent, "---\nname: a\n---\nbody\n")

    assert garden._permission_block(agent) == ""


def test_permission_block_stops_at_next_top_level_key(tmp_path):
    agent = tmp_path / "a.md"
    _write(agent, '---\npermission:\n  edit: allow\ncolor: "#fff"\n---\nbody\n')

    assert garden._permission_block(agent) == "permission:\n  edit: allow"


@pytest.mark.parametrize(
    ("src_text", "dst_text", "make_dst_dir", "expect_drift"),
    [
        pytest.param(
            _AGENT_ALLOW,
            _AGENT_DENY,
            False,
            True,
            id="detects-permission-drift",
        ),
        pytest.param(
            _AGENT_ALLOW,
            _AGENT_ALLOW,
            False,
            False,
            id="clean-when-identical",
        ),
        pytest.param(
            _AGENT_ALLOW,
            None,
            True,
            False,
            id="defers-missing-copy",
        ),
        pytest.param(
            None,
            None,
            False,
            False,
            id="silent-when-dirs-absent",
        ),
    ],
)
def test_check_agent_permissions(
    tmp_path, src_text, dst_text, make_dst_dir, expect_drift
):
    src, dst = tmp_path / "src", tmp_path / "dst"
    if src_text is not None:
        _write(src / "agents" / "reviewer.md", src_text)
    if dst_text is not None:
        _write(dst / "agents" / "reviewer.md", dst_text)
    if make_dst_dir:
        (dst / "agents").mkdir(parents=True)

    issues = garden.check_agent_permissions(src, dst, ".copilot")

    if expect_drift:
        assert len(issues) == 1
        assert "Permission drift" in issues[0]
        assert "reviewer.md" in issues[0]
    else:
        assert issues == []


def test_live_repo_has_zero_agent_permission_drift():
    kilo = ROOT / ".kilo"
    for engine_dir, label in (
        (ROOT / ".copilot", ".copilot"),
        (ROOT / ".gemini" / "antigravity", ".gemini/antigravity"),
    ):
        issues = garden.check_agent_permissions(kilo, engine_dir, label)
        assert issues == [], f"{label} agent permission drift: {issues}"


# --- check_no_symlinks -------------------------------------------------------
#
# Every other check here compares file content, and content is what the OS
# returns after following the path -- so a symlink inside a mirror makes a
# parity check pass while pointing outside the repo. These tests pin the
# structural check that reads the path itself instead of the bytes.


def _symlink_fixture(tmp_path):
    """Minimal repo: one scanned harness dir plus tools/, each with one file."""
    root = tmp_path / "repo"
    _write(root / ".kilo" / "agents" / "a.md", "body\n")
    _write(root / "tools" / "real.py", "x = 1\n")
    return root


def test_check_no_symlinks_clean_tree_reports_nothing(tmp_path):
    assert garden.check_no_symlinks(_symlink_fixture(tmp_path)) == []


def test_check_no_symlinks_detects_symlink(tmp_path, monkeypatch):
    """A symlink is reported with its path and what it points at.

    Windows refuses symlink creation without developer mode (OSError). Rather
    than skip -- the no-skips gate rejects that -- the same entry is made to
    report itself as a symlink, so the issue path is exercised everywhere.
    """
    root = _symlink_fixture(tmp_path)
    target = root / ".kilo" / "agents" / "a.md"
    link = root / ".kilo" / "agents" / "linked.md"
    try:
        link.symlink_to(target)
    except OSError:
        _write(link, target.read_text(encoding="utf-8"))
        real_is_symlink = Path.is_symlink
        monkeypatch.setattr(
            Path, "is_symlink", lambda self: self == link or real_is_symlink(self)
        )

    issues = garden.check_no_symlinks(root)

    assert any(
        i.startswith("Symlink in harness tree: .kilo/agents/linked.md ->")
        for i in issues
    ), issues


def test_check_no_symlinks_detects_path_resolving_outside_root(tmp_path, monkeypatch):
    """A Windows junction redirects without being a symlink, so resolution is
    checked for every entry, not only for entries is_symlink() flags. That is
    reproduced here by resolving one real file to a real path outside the
    root, which stays deterministic on every platform."""
    root = _symlink_fixture(tmp_path)
    escapee = root / "tools" / "escapee.py"
    _write(escapee, "x = 1\n")
    outside = tmp_path / "outside" / "escapee.py"
    _write(outside, "x = 1\n")

    real_resolve = Path.resolve

    def _fake_resolve(self, *args, **kwargs):
        return outside if self == escapee else real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    issues = garden.check_no_symlinks(root)

    assert any(
        "Path resolves outside the repo: tools/escapee.py ->" in i for i in issues
    ), issues


# ─── check_harness_fingerprint (.harness.lock content digest) ───────────────


def _fingerprint_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _write(repo / "tools" / "a.py", "a = 1\n")
    _write(repo / "tools" / "b.py", "b = 2\n")
    return repo


def _write_fingerprint_lock(
    repo: Path, paths: list[str], *, mode: str | None = "root"
) -> None:
    from tools import deploy

    digest = deploy.harness_content_fingerprint(paths, repo)
    listed = "".join(f'    "{path}",\n' for path in paths)
    mode_line = f'mode = "{mode}"\n' if mode is not None else ""
    _write(
        repo / ".harness.lock",
        "[harness]\n"
        "version = 4.3.1\n"
        f"{mode_line}"
        f"content_fingerprint = {digest}\n"
        "\n"
        "[shared_files]\n"
        "paths = [\n"
        f"{listed}"
        "]\n",
    )


def test_check_harness_fingerprint_clean_tree_is_silent(tmp_path):
    repo = _fingerprint_repo(tmp_path)
    _write_fingerprint_lock(repo, ["tools/a.py", "tools/b.py"])

    assert garden.check_harness_fingerprint(repo) == []


def test_check_harness_fingerprint_detects_an_edited_file(tmp_path):
    repo = _fingerprint_repo(tmp_path)
    _write_fingerprint_lock(repo, ["tools/a.py", "tools/b.py"])

    _write(repo / "tools" / "b.py", "b = 3\n")

    issues = garden.check_harness_fingerprint(repo)
    assert len(issues) == 1, issues
    assert "run python tools/deploy.py --root-lock" in issues[0]


def test_check_harness_fingerprint_reports_a_missing_field(tmp_path):
    repo = _fingerprint_repo(tmp_path)
    _write(repo / ".harness.lock", '[harness]\nversion = "4.3.1"\n')

    issues = garden.check_harness_fingerprint(repo)

    assert any("content_fingerprint" in i for i in issues), issues


def test_check_harness_fingerprint_reports_an_ambiguous_lock(tmp_path):
    """Two [shared_files] sections must be reported, never silently resolved."""
    repo = _fingerprint_repo(tmp_path)
    _write(
        repo / ".harness.lock",
        "[harness]\n"
        'content_fingerprint = "sha256:deadbeef"\n'
        "\n"
        "[shared_files]\n"
        'paths = ["tools/a.py"]\n'
        "\n"
        "[shared_files]\n"
        'paths = ["tools/b.py"]\n',
    )

    issues = garden.check_harness_fingerprint(repo)

    assert any("shared_files" in issue for issue in issues), issues


def test_check_harness_fingerprint_mode_decides_whether_drift_fails(tmp_path, capsys):
    """Target mode warns, root mode fails, and no mode fails closed."""
    repo = _fingerprint_repo(tmp_path)
    paths = ["tools/a.py", "tools/b.py"]
    _write_fingerprint_lock(repo, paths, mode="target")
    _write(repo / "tools" / "b.py", "b = 3\n")

    assert garden.check_harness_fingerprint(repo) == []
    out = capsys.readouterr().out
    assert "WARN" in out
    assert "advisory" in out

    lock = repo / ".harness.lock"
    _write(
        lock,
        lock.read_text(encoding="utf-8").replace('mode = "target"', 'mode = "root"'),
    )
    root_issues = garden.check_harness_fingerprint(repo)
    assert len(root_issues) == 1, root_issues
    assert "content changed" in root_issues[0]

    _write(lock, lock.read_text(encoding="utf-8").replace('mode = "root"\n', ""))
    no_mode_issues = garden.check_harness_fingerprint(repo)
    assert any("mode" in issue for issue in no_mode_issues), no_mode_issues
    assert any("content changed" in issue for issue in no_mode_issues), no_mode_issues


def test_check_harness_fingerprint_reports_only_the_missing_path(tmp_path):
    """One missing declared file is one issue, not a bogus digest mismatch too."""
    repo = _fingerprint_repo(tmp_path)
    _write_fingerprint_lock(repo, ["tools/a.py", "tools/b.py"], mode="root")
    (repo / "tools" / "b.py").unlink()

    issues = garden.check_harness_fingerprint(repo)

    assert len(issues) == 1, issues
    assert "tools/b.py" in issues[0]
    assert "content changed" not in issues[0]


# ─── Gemini command parity (documented exceptions) ──────────────────────────


def _gemini_commands_fixture(tmp_path, src_commands, dst_commands):
    """Fake .kilo/command + .gemini/antigravity/commands trees for parity tests."""
    src, dst = tmp_path / ".kilo", tmp_path / ".gemini" / "antigravity"
    for name in src_commands:
        _write(src / "command" / f"{name}.md", "body\n")
    for name in dst_commands:
        _write(dst / "commands" / f"{name}.md", "body\n")
    _write(tmp_path / "antigravity-env.ps1", "# launcher\n")
    _write(
        tmp_path / "tools" / "config" / "gemini-roles.json",
        json.dumps({"default": "gemini-helium-medium"}),
    )
    return src, dst


def test_check_gemini_commands_ignore_documented_exceptions(tmp_path, monkeypatch):
    """The two engine-specific commands and Antigravity's own code-review are
    declared exceptions, so they must not be reported as command drift."""
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    src, dst = _gemini_commands_fixture(
        tmp_path,
        {"commit", "commit-push-pr", "decide", "review", "ship"},
        {"code-review", "commit", "commit-push-pr", "decide"},
    )

    assert garden.check_gemini(src, dst) == []


def test_check_gemini_commands_flag_undeclared_divergence(tmp_path, monkeypatch):
    """A divergence outside the declared exceptions is real drift, named by file."""
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    src, dst = _gemini_commands_fixture(
        tmp_path,
        {"commit", "commit-push-pr", "decide", "enhance", "review", "ship"},
        {"code-review", "commit", "ghost"},
    )

    issues = garden.check_gemini(src, dst)

    assert any(
        "Missing command: .gemini/antigravity/commands/enhance.md" in i for i in issues
    ), issues
    assert any(
        "Stale command (no source): .gemini/antigravity/commands/ghost.md" in i
        for i in issues
    ), issues


# ─── check_commands (body comparison) ───────────────────────────────────────


def test_command_body_drift_is_detected(tmp_path):
    """Names alone stayed green while a mirror carried a stale body."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src / "command" / "one.md", "---\ntask: x\n---\nline one\n")
    _write(dst / "command" / "one.md", "---\ntask: x\n---\nline one\nline two\n")

    issues = garden.check_commands(src, dst, ".copilot", compare_body=True)

    assert issues
    assert any("Content drift" in i for i in issues)


def test_command_frontmatter_difference_is_not_drift(tmp_path):
    """Frontmatter legitimately differs per engine; identical bodies are clean."""
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src / "command" / "one.md", "---\ntask: x\n---\nline one\n")
    _write(dst / "command" / "one.md", "---\nmode: write\n---\nline one\n")

    assert garden.check_commands(src, dst, ".copilot", compare_body=True) == []


def test_command_body_keeps_text_after_a_fence_lookalike_line(tmp_path):
    """A line starting with "---" is body text, not a closing fence."""
    src = tmp_path / "src"
    _write(src / "command" / "one.md", "---\ntask: x\n---extra\nbody\n")

    assert (
        garden._command_body(src / "command" / "one.md")
        == "---\ntask: x\n---extra\nbody\n"
    )


# --- Instruction size caps -------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "expected_issue_parts"),
    [
        pytest.param("oversized", ("bytes", "Codex"), id="fails-oversized-agents-md"),
        pytest.param("warn-above-90-percent", None, id="warns-above-90-percent"),
        pytest.param("warn-at-cap", None, id="passes-with-warning-at-cap"),
        pytest.param("half-limit", None, id="silent-at-half-limit"),
        pytest.param("missing-root", None, id="missing-root-reports-nothing"),
        pytest.param(
            "dir-named-agents-md",
            None,
            id="directory-named-agents-md-reports-nothing",
        ),
    ],
)
def test_check_instruction_caps(tmp_path, capsys, setup, expected_issue_parts):
    if setup == "oversized":
        _write(tmp_path / "AGENTS.md", "x" * (32_768 + 1))
    elif setup == "warn-above-90-percent":
        _write(tmp_path / "AGENTS.md", "x" * int(32_768 * 0.95))
    elif setup == "warn-at-cap":
        _write(tmp_path / "AGENTS.md", "x" * 32_768)
    elif setup == "half-limit":
        _write(tmp_path / "AGENTS.md", "x" * (32_768 // 2))
    elif setup == "dir-named-agents-md":
        (tmp_path / "AGENTS.md").mkdir()

    root = tmp_path / "absent" if setup == "missing-root" else tmp_path
    issues = garden.check_instruction_caps(root)
    out = capsys.readouterr().out

    if expected_issue_parts is not None:
        assert len(issues) == 1, issues
        assert all(part in issues[0] for part in expected_issue_parts)
        assert "[WARN]" not in issues[0]
    else:
        assert issues == []
    if setup in ("warn-above-90-percent", "warn-at-cap"):
        assert "WARN" in out


def test_check_instruction_caps_unreadable_agents_md_is_one_issue(
    tmp_path, monkeypatch
):
    """A PermissionError must fail closed as one issue, never abort garden.

    chmod cannot deny reads on Windows, so the read itself is made to raise;
    that exercises the same OSError path a real unreadable file takes.
    """
    agents_md = tmp_path / "AGENTS.md"
    _write(agents_md, "x")
    real_read_bytes = Path.read_bytes

    def _deny_agents_md(self):
        if self == agents_md:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _deny_agents_md)

    issues = garden.check_instruction_caps(tmp_path)

    assert len(issues) == 1, issues
    assert "AGENTS.md" in issues[0]


def test_check_instruction_caps_counts_memory_characters(tmp_path):
    """ASCII cannot tell characters from bytes, so use a 2-byte character.

    4,001 "é" is 8,002 bytes but only 4,001 characters -- a byte-counting gate
    would wrongly fail it; 8,001 characters is what the cap actually rejects.
    """
    memory = tmp_path / ".kilo" / "memory" / "MEMORY.md"
    _write(memory, "é" * 4_001)

    assert len(memory.read_bytes()) == 8_002
    assert garden.check_instruction_caps(tmp_path) == []

    _write(memory, "é" * 8_001)

    issues = garden.check_instruction_caps(tmp_path)

    assert len(issues) == 1, issues
    assert "8,001" in issues[0]
    assert "characters" in issues[0]


# ─── check_script_syntax ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("files", "expected_part"),
    [
        pytest.param(
            {"tools/broken.py": "def (:\n"},
            "tools/broken.py",
            id="detects-broken-script",
        ),
        pytest.param(
            {
                "tools/fine.py": "x = 1\n",
                ".github/scripts/fine.py": "y = 2\n",
                ".claude/hooks/fine.py": "z = 3\n",
                ".kilo/hooks/fine.py": "w = 4\n",
            },
            None,
            id="clean-tree-is-silent",
        ),
        pytest.param({}, None, id="tolerates-absent-directories"),
    ],
)
def test_check_script_syntax(tmp_path, files, expected_part):
    for rel, text in files.items():
        _write(tmp_path / rel, text)

    issues = garden.check_script_syntax(tmp_path)

    if expected_part is None:
        assert issues == []
    else:
        assert len(issues) == 1, issues
        assert expected_part in issues[0]


def test_check_script_syntax_reports_an_unreadable_script(tmp_path, monkeypatch):
    """A file that exists but cannot be read is drift, never a silent skip."""
    script = tmp_path / "tools" / "locked.py"
    _write(script, "x = 1\n")
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == script:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    issues = garden.check_script_syntax(tmp_path)

    assert len(issues) == 1, issues
    assert "tools/locked.py" in issues[0]


def test_live_repo_scripts_all_parse():
    assert garden.check_script_syntax(root=garden.ROOT) == []


# ─── check_hook_references ──────────────────────────────────────────────────


def _hooks_fixture(tmp_path, payload, scripts=()):
    """Write .kilo/hooks/hooks.json plus the script files it may point at."""
    for name in scripts:
        _write(tmp_path / name, "// hook\n")
    _write(
        tmp_path / ".kilo" / "hooks" / "hooks.json",
        json.dumps(payload, indent=2),
    )
    return tmp_path


@pytest.mark.parametrize(
    ("payload", "raw_json", "scripts", "expected_part"),
    [
        pytest.param(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "id": "pre:gate",
                            "hook": "node .kilo/hooks/pre-tool-use/gate.js",
                        }
                    ]
                }
            },
            None,
            (),
            ".kilo/hooks/pre-tool-use/gate.js",
            id="detects-missing-script",
        ),
        pytest.param(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "id": "pre:gate",
                            "hook": "node .kilo/hooks/pre-tool-use/gate.js",
                        }
                    ]
                }
            },
            None,
            (".kilo/hooks/pre-tool-use/gate.js",),
            None,
            id="clean-when-scripts-exist",
        ),
        pytest.param(
            {
                "hooks": {
                    "PreToolUse": [{"id": "pre:gate", "hook": "node .kilo/hooks/a.js"}],
                    "PostToolUse": [
                        {"id": "pre:gate", "hook": "node .kilo/hooks/a.js"}
                    ],
                }
            },
            None,
            (".kilo/hooks/a.js",),
            "Duplicate hook id",
            id="detects-duplicate-id",
        ),
        pytest.param(
            None,
            "{not json",
            (),
            "hooks.json",
            id="malformed-json-is-one-issue",
        ),
        pytest.param(
            None,
            None,
            (),
            None,
            id="absent-file-is-not-an-issue",
        ),
        pytest.param(
            {"profiles": {}},
            None,
            (),
            "no `hooks` object",
            id="rejects-payload-without-hooks-object",
        ),
        pytest.param(
            {"hooks": {"PreToolUse": "not a list"}},
            None,
            (),
            "hooks.PreToolUse is not a list",
            id="rejects-non-list-event",
        ),
        pytest.param(
            {"hooks": {"PreToolUse": ["not an object"]}},
            None,
            (),
            "has a non-object entry",
            id="rejects-non-object-entry",
        ),
        pytest.param(
            {"hooks": {"PreToolUse": [{"id": "pre:gate"}]}},
            None,
            (),
            "entry pre:gate has no `hook` command string",
            id="rejects-entry-without-command",
        ),
    ],
)
def test_check_hook_references(tmp_path, payload, raw_json, scripts, expected_part):
    if raw_json is not None:
        _write(tmp_path / ".kilo" / "hooks" / "hooks.json", raw_json)
        root = tmp_path
    elif payload is not None:
        root = _hooks_fixture(tmp_path, payload, scripts=scripts)
    else:
        root = tmp_path

    issues = garden.check_hook_references(root)

    if expected_part is None:
        assert issues == []
    else:
        assert len(issues) == 1, issues
        assert expected_part in issues[0]


def test_live_repo_hook_references_resolve():
    assert garden.check_hook_references(root=garden.ROOT) == []


def test_historical_docs_entries_all_exist():
    """An exemption for a file that is gone would be an invisible hole."""
    listed = garden.historical_docs(garden.ROOT)
    assert listed, "the list must not be empty while entries are expected"
    missing = sorted(entry for entry in listed if not (garden.ROOT / entry).is_file())
    assert missing == [], missing


def test_historical_doc_is_skipped_by_the_citation_check(tmp_path):
    """A listed record may cite a removed path; an unlisted one may not."""
    record = tmp_path / "docs" / "record.md"
    record.parent.mkdir(parents=True)
    record.write_text("The guard lived at `tools/codex_guard.py`.\n", encoding="utf-8")
    (tmp_path / "tools" / "config").mkdir(parents=True)
    (tmp_path / "tools" / "config" / "historical-docs.txt").write_text(
        "docs/record.md   # historical\n", encoding="utf-8"
    )
    assert garden.check_doc_paths(root=tmp_path) == []

    fresh = tmp_path / "docs" / "fresh.md"
    fresh.write_text("Run `tools/codex_guard.py` now.\n", encoding="utf-8")
    issues = garden.check_doc_paths(root=tmp_path)
    assert any("fresh.md" in issue for issue in issues), issues


# ─── check_skill_index (.kilo/skill-index.json vs .kilo/skill/) ─────────────


def _skill_index_fixture(tmp_path: Path, skill_ids: tuple[str, ...]) -> Path:
    """Temp harness root holding .kilo/skill/<id>/SKILL.md, with no index yet."""
    for skill_id in skill_ids:
        _write(
            tmp_path / ".kilo" / "skill" / skill_id / "SKILL.md",
            f"---\ndescription: {skill_id} skill.\n---\n# {skill_id}\n",
        )
    return tmp_path


def _write_skill_index(
    root: Path, skills: list[dict], *, schema: int = skill_index.SCHEMA
) -> None:
    """Write the index directly; write() would hide a one-field mismatch."""
    _write(
        root / ".kilo" / "skill-index.json",
        json.dumps({"schema": schema, "skills": skills}, indent=2) + "\n",
    )


@pytest.mark.parametrize(
    ("skill_ids", "setup", "expected_exact", "expected_contains"),
    [
        pytest.param(
            ("alpha",),
            "missing-index",
            None,
            (".kilo/skill-index.json", "run python tools/skill_index.py"),
            id="reports-missing-index",
        ),
        pytest.param(
            ("alpha",),
            "unparseable",
            None,
            ("does not parse",),
            id="reports-unparseable-json",
        ),
        pytest.param(
            ("alpha",),
            "wrong-schema",
            None,
            ("records schema 99", f"expected {skill_index.SCHEMA}"),
            id="reports-wrong-schema",
        ),
        pytest.param(
            ("alpha",),
            "skills-not-list",
            None,
            ("does not parse into a skill index",),
            id="reports-non-list-skills",
        ),
        pytest.param(
            ("alpha", "beta"),
            "missing-skill",
            ["missing skill: beta"],
            None,
            id="reports-missing-skill",
        ),
        pytest.param(
            ("alpha",),
            "stale-skill",
            ["stale skill: ghost"],
            None,
            id="reports-stale-skill",
        ),
        pytest.param(
            ("alpha",),
            "changed-description",
            ["changed skill: alpha"],
            None,
            id="reports-changed-description",
        ),
        pytest.param(
            ("alpha",),
            "changed-keywords",
            ["changed skill: alpha"],
            None,
            id="reports-changed-keywords",
        ),
        pytest.param(
            ("alpha", "beta"),
            "clean",
            [],
            None,
            id="clean-when-matches",
        ),
    ],
)
def test_check_skill_index(
    tmp_path, skill_ids, setup, expected_exact, expected_contains
):
    _skill_index_fixture(tmp_path, skill_ids)

    if setup == "unparseable":
        _write(tmp_path / ".kilo" / "skill-index.json", "{not json")
    elif setup == "wrong-schema":
        _write_skill_index(tmp_path, skill_index.build(tmp_path)["skills"], schema=99)
    elif setup == "skills-not-list":
        _write(
            tmp_path / ".kilo" / "skill-index.json",
            json.dumps({"schema": skill_index.SCHEMA, "skills": "nope"}),
        )
    elif setup == "missing-skill":
        entries = [
            e for e in skill_index.build(tmp_path)["skills"] if e["id"] != "beta"
        ]
        _write_skill_index(tmp_path, entries)
    elif setup == "stale-skill":
        entries = skill_index.build(tmp_path)["skills"]
        entries.append({"id": "ghost", "description": "gone.", "keywords": ["ghost"]})
        _write_skill_index(tmp_path, entries)
    elif setup == "changed-description":
        entries = skill_index.build(tmp_path)["skills"]
        entries[0]["description"] = "a different claim"
        _write_skill_index(tmp_path, entries)
    elif setup == "changed-keywords":
        entries = skill_index.build(tmp_path)["skills"]
        entries[0]["keywords"] = ["unrelated"]
        _write_skill_index(tmp_path, entries)
    elif setup == "clean":
        _write_skill_index(tmp_path, skill_index.build(tmp_path)["skills"])

    issues = garden.check_skill_index(tmp_path)

    if expected_exact is not None:
        assert issues == expected_exact, issues
    else:
        assert len(issues) == 1, issues
        for part in expected_contains:
            assert part in issues[0]


def test_main_counts_a_drifted_skill_index(tmp_path, monkeypatch, capsys):
    """A drifted index reaches the summary total, not a silent pass.

    An empty temp root is not a clean harness, so the three checks that report
    their own missing engine trees and lock are stubbed out; the index drift
    must still be the finding that fails the run.
    """
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    _skill_index_fixture(tmp_path, ("alpha",))
    _write_skill_index(tmp_path, [])
    for name in ("check_gemini", "check_opencode", "check_harness_fingerprint"):
        monkeypatch.setattr(garden, name, lambda *args, **kwargs: [])

    rc = garden.main([])

    out = capsys.readouterr().out
    assert rc == 1
    assert "missing skill: alpha" in out
    assert "Total drift issues: 0" not in out


# --- _issue_matches_skip ----------------------------------------------------


def test_a_skipped_skill_matches_with_or_without_a_trailing_slash():
    """`rstrip("/")` covers the non-trailing form; dropping it silently unskips."""
    for issue in (
        "Missing skill: .opencode/skill/block-no-verify/",
        "Missing skill: .opencode/skill/block-no-verify",
        "Stale skill (no source): .opencode/skill/block-no-verify/",
    ):
        assert garden._issue_matches_skip(issue, {"block-no-verify"}), issue


def test_a_longer_skill_name_is_not_swallowed_by_a_shorter_skip():
    """`plan` prefixes `planning-and-task-breakdown` in this repo, so a substring
    match would skip a skill nobody listed."""
    for issue in (
        "Missing skill: .opencode/skill/block-no-verify-extra/",
        "Missing skill: .opencode/skill/block-no-verify-extra",
    ):
        assert not garden._issue_matches_skip(issue, {"block-no-verify"}), issue


def test_an_unrelated_issue_does_not_match():
    assert not garden._issue_matches_skip(
        "Stale skill (no source): .opencode/skill/foo/", {"bar"}
    )


@pytest.mark.parametrize(
    ("registry", "docs", "expected_part"),
    [
        pytest.param(None, {}, None, id="unowned-project-is-clean"),
        pytest.param(
            json.dumps({"schema": 1, "invariants": [{"id": "a"}, {"id": "b"}]}),
            {"README.md": "<!-- invariant:a -->\n<!-- invariant:b -->\n"},
            None,
            id="clean-registry",
        ),
        pytest.param(
            json.dumps({"schema": 1, "invariants": [{"id": "a"}]}),
            {"README.md": "<!-- invariant:a -->\n<!-- invariant:ghost -->\n"},
            "unknown id: ghost",
            id="names-unknown-id",
        ),
        pytest.param(
            json.dumps({"schema": 1, "invariants": [{"id": "a"}, {"id": "b"}]}),
            {"README.md": "<!-- invariant:a -->\n"},
            "without an anchor: b",
            id="reports-invariant-without-anchor",
        ),
        pytest.param(
            json.dumps({"schema": 1, "invariants": [{"id": "a"}]}),
            {
                "README.md": "<!-- invariant:a -->\n",
                "SPEC.md": "<!-- invariant:a -->\n",
            },
            "repeated: a",
            id="reports-repeated-anchor",
        ),
        pytest.param("{not json", {}, "unreadable", id="reports-unreadable-registry"),
    ],
)
def test_invariant_anchors(tmp_path: Path, registry, docs, expected_part) -> None:
    if registry is not None:
        _write(tmp_path / "contracts" / "invariants.json", registry)
    for rel, text in docs.items():
        _write(tmp_path / rel, text)
    issues = garden.check_invariant_anchors(tmp_path)
    if expected_part is None:
        assert issues == []
    else:
        assert any(expected_part in issue for issue in issues)


def test_invariant_enforcement_must_be_blocking_or_advisory(tmp_path: Path) -> None:
    """The runtime gate rejects the whole registry on an unknown level, so the
    invariant scan has to report it before the gate does."""
    _write(
        tmp_path / "contracts" / "invariants.json",
        json.dumps(
            {"schema": 2, "invariants": [{"id": "a", "enforcement": "mandatory"}]}
        ),
    )
    _write(tmp_path / "README.md", "<!-- invariant:a -->\n")
    issues = garden.check_invariant_anchors(tmp_path)
    assert any("enforcement 'mandatory'" in issue for issue in issues)

    valid = tmp_path / "valid"
    _write(
        valid / "contracts" / "invariants.json",
        json.dumps(
            {
                "schema": 2,
                "invariants": [
                    {"id": "a", "enforcement": "blocking"},
                    {"id": "b", "enforcement": "advisory"},
                ],
            }
        ),
    )
    _write(valid / "README.md", "<!-- invariant:a -->\n<!-- invariant:b -->\n")
    assert garden.check_invariant_anchors(valid) == []


# --- remaining branches: git helpers, doc iteration, parity checks --------


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param("oserror", id="subprocess-oserror"),
        pytest.param("empty", id="git-returned-no-paths"),
    ],
)
def test_doc_scan_skip_dirs_falls_back_when_git_output_unusable(
    tmp_path, monkeypatch, failure
):
    if failure == "oserror":

        def _boom(*_args, **_kwargs):
            raise OSError("git unavailable")

        monkeypatch.setattr(garden.subprocess, "run", _boom)
    else:
        monkeypatch.setattr(
            garden.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""),
        )
    _write(tmp_path / "somedir" / "a.md", "x\n")

    assert garden._doc_scan_skip_dirs(tmp_path) == garden._SCAN_SKIP_DIRS


def test_staged_paths_reads_git_output(tmp_path, monkeypatch):
    staged = tmp_path / "staged.md"
    _write(staged, "x\n")
    monkeypatch.setattr(
        garden.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, "staged.md\n\n", ""),
    )

    assert garden._staged_paths(tmp_path) == {staged.resolve()}


@pytest.mark.parametrize("outcome", ["nonzero", "oserror"])
def test_staged_paths_returns_none_when_git_cannot_answer(
    tmp_path, monkeypatch, outcome
):
    if outcome == "nonzero":
        monkeypatch.setattr(
            garden.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess([], 128, "", "fatal"),
        )
    else:

        def _boom(*_args, **_kwargs):
            raise OSError("git unavailable")

        monkeypatch.setattr(garden.subprocess, "run", _boom)

    assert garden._staged_paths(tmp_path) is None


def test_restrict_index_to_staged_leaves_index_when_git_unavailable(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    _write(root / "a.md", "x\n")
    index = garden.build_tree_index(root, skip_dirs=set())
    monkeypatch.setattr(garden, "_staged_paths", lambda _root: None)

    garden.restrict_index_to_staged(index, root)

    assert [p.name for p in index.md_files] == ["a.md"]


def test_iter_doc_texts_skips_unscannable_paths(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    _write(root / "skip" / "x.md", "content\n")
    _write(root / "docs" / "guide.md", "guide\n")
    _write(root / "docs" / "review-report.md", "report\n")
    _write(root / "locked.md", "locked\n")
    outside = tmp_path / "outside.md"
    _write(outside, "outside\n")
    index = garden.build_tree_index(root, skip_dirs=set())
    index.md_files.append(outside)
    locked = root / "locked.md"
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == locked:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    got = list(
        garden._iter_doc_texts(
            root, index, {"skip"}, frozenset(), skip_report_docs=True
        )
    )
    rels = [rel for _md, rel, _text in got]

    assert "docs/guide.md" in rels
    assert not any(
        "review-report" in rel or rel == "locked.md" or rel.startswith("skip")
        for rel in rels
    )


def test_load_skip_skills_returns_empty_when_file_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "SKIP_FILE", tmp_path / "missing.txt")

    assert garden._load_skip_skills() == set()


def test_check_agents_reports_missing_and_stale(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src / "agents" / "keep.md", "x\n")
    _write(src / "agents" / "missing.md", "x\n")
    _write(dst / "agents" / "keep.md", "x\n")
    _write(dst / "agents" / "stale.md", "x\n")

    issues = garden.check_agents(src, dst, ".opencode")

    assert "Missing agents: .opencode/agents/missing.md" in issues
    assert "Stale agents (no source): .opencode/agents/stale.md" in issues


def test_permission_block_without_frontmatter_is_empty(tmp_path):
    path = tmp_path / "a.md"
    _write(path, "no frontmatter\n")
    empty = tmp_path / "empty.md"
    empty.write_text("", encoding="utf-8")

    assert garden._permission_block(path) == ""
    assert garden._permission_block(empty) == ""


def test_check_instructions_reports_missing_files(tmp_path):
    src = tmp_path / "src"
    _write(src / "instruction" / "rules.md", "x\n")

    issues = garden.check_instructions(src, tmp_path / "dst", ".copilot")

    assert issues == ["Missing instruction: .copilot/instruction/rules.md"]


def test_check_skill_content_skips_when_only_one_skill_md_exists(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src / "skill" / "alpha" / "SKILL.md", "body\n")
    _write(dst / "alpha" / "notes.txt", "extra\n")

    assert garden.check_skill_content(src, dst, ".copilot") == []


def test_check_skill_content_skips_unreadable_shared_file(tmp_path, monkeypatch):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write(src / "skill" / "alpha" / "SKILL.md", "body\n")
    _write(dst / "alpha" / "SKILL.md", "body\n")
    _write(src / "skill" / "alpha" / "shared" / "data.txt", "same\n")
    _write(dst / "alpha" / "shared" / "data.txt", "same\n")
    target = src / "skill" / "alpha" / "shared" / "data.txt"
    real_read_bytes = Path.read_bytes

    def _deny(self):
        if self == target:
            raise OSError("denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _deny)

    assert garden.check_skill_content(src, dst, ".copilot") == []


@pytest.mark.parametrize(
    ("src_files", "dst_files", "expected"),
    [
        pytest.param(None, None, [], id="missing-source-dir-is-silent"),
        pytest.param(
            ["one.md"],
            [],
            ["Missing command: .opencode/command/one.md"],
            id="reports-missing-command",
        ),
        pytest.param(
            ["one.md"],
            ["one.md", "ghost.md"],
            ["Stale command (no source): .opencode/command/ghost.md"],
            id="reports-stale-command",
        ),
    ],
)
def test_check_commands_reports_parity(tmp_path, src_files, dst_files, expected):
    src, dst = tmp_path / "src", tmp_path / "dst"
    if src_files is not None:
        for name in src_files:
            _write(src / "command" / name, "body\n")
    for name in dst_files or []:
        _write(dst / "command" / name, "body\n")

    assert garden.check_commands(src, dst, ".opencode") == expected


def test_check_shared_state_clean_and_corrupt(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    assert garden.check_shared_state() == []

    from tools import shared_state
    from tools.shared_state import SharedState

    db_path = tmp_path / ".solocode" / "shared-state.db"
    db_path.parent.mkdir(parents=True)
    with SharedState(db_path):
        pass
    assert garden.check_shared_state() == []

    class _CorruptState:
        def __init__(self, _path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def integrity_check(self):
            return ["corrupted"]

    monkeypatch.setattr(shared_state, "SharedState", _CorruptState)

    issues = garden.check_shared_state()

    assert len(issues) == 1, issues
    assert "Corrupt DB: .solocode/shared-state.db" in issues[0]


def test_check_gemini_skills_parity(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    src, dst = tmp_path / ".kilo", tmp_path / ".gemini" / "antigravity"
    (src / "skill" / "alpha").mkdir(parents=True)
    (src / "skill" / "beta").mkdir()
    (src / "skill" / "gamma").mkdir()
    (dst / "skills" / "alpha").mkdir(parents=True)
    (dst / "skills" / "ghost").mkdir(parents=True)
    _write(dst / "skills" / "ghost" / "SKILL.md", "body\n")

    issues = garden.check_gemini(src, dst, skip_set={"beta"})

    assert any(
        "Skill missing SKILL.md: .gemini/antigravity/skills/alpha" in i for i in issues
    )
    assert any(
        "Stale skill (no source): .gemini/antigravity/skills/ghost/" in i
        for i in issues
    )
    assert any("Missing skill: .gemini/antigravity/skills/gamma/" in i for i in issues)
    assert not any("beta" in i for i in issues)


def test_check_gemini_reports_missing_command_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    issues = garden.check_gemini(src, dst)
    assert any("Missing command source" in i for i in issues), issues

    _write(src / "command" / "one.md", "body\n")
    issues = garden.check_gemini(src, dst)
    assert any("Missing command mirror" in i for i in issues), issues


def test_check_gemini_agents_skills_states(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    agents_skills = tmp_path / ".agents" / "skills"
    _write(agents_skills, "not a dir\n")

    issues = garden.check_gemini(src, dst)
    assert any("not a directory or junction" in i for i in issues), issues

    agents_skills.unlink()
    agents_skills.mkdir(parents=True)
    issues = garden.check_gemini(src, dst)
    assert any("contains no valid skills" in i for i in issues), issues

    _write(agents_skills / "alpha" / "SKILL.md", "body\n")
    _write(tmp_path / ".kilo" / "skill" / "alpha" / "SKILL.md", "body\n")
    issues = garden.check_gemini(src, dst)
    assert not any(".agents/skills" in i for i in issues), issues


def test_check_gemini_reports_broken_agents_skills(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    agents_skills = tmp_path / ".agents" / "skills"
    agents_skills.mkdir(parents=True)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    real_iterdir = Path.iterdir

    def _iterdir(self):
        if self == agents_skills:
            raise PermissionError(13, "denied", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _iterdir)

    issues = garden.check_gemini(src, dst)

    assert any(".agents/skills is broken" in i for i in issues), issues


def test_check_opencode_reports_all_drift(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    src = tmp_path / ".kilo"
    dst = tmp_path / ".opencode"
    _write(src / "agents" / "a.md", "body\n")
    (src / "skill" / "alpha").mkdir(parents=True)
    (dst / "skills" / "alpha").mkdir(parents=True)
    (dst / "skills" / "other").mkdir()
    (tmp_path / ".agents" / "skills").mkdir(parents=True)
    _write(src / "command" / "one.md", "body\n")
    _write(dst / "commands" / "ghost.md", "body\n")
    (dst / "instruction").mkdir(parents=True)
    _write(src / "instruction" / "console.md", "rules\n")
    _write(tmp_path / "AGENTS.md", "opencode-v2-inline-instructions\n")

    issues = garden.check_opencode(src, dst)

    assert any("Missing agents: .opencode/agents/a.md" in i for i in issues)
    assert any("Duplicate skill: .opencode/skills/alpha" in i for i in issues)
    assert any("Missing command: .opencode/commands/one.md" in i for i in issues)
    assert any(
        "Stale command (no source): .opencode/commands/ghost.md" in i for i in issues
    )
    assert any("Stale mirror: .opencode/instruction exists" in i for i in issues)
    assert any(
        "Missing instruction skill: .opencode/skills/console/SKILL.md" in i
        for i in issues
    )
    assert any("Legacy embedded instructions" in i for i in issues)
    assert any("Missing config: opencode.json" in i for i in issues)


def test_check_opencode_reports_missing_agents_skills_source(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    issues = garden.check_opencode(src, dst)

    assert any("Missing skills source: .agents/skills" in i for i in issues)
    assert any("Missing config: opencode.json" in i for i in issues)


def test_check_opencode_handles_unreadable_agents_md(tmp_path, monkeypatch):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    (tmp_path / ".agents" / "skills").mkdir(parents=True)
    agents_md = tmp_path / "AGENTS.md"
    _write(agents_md, "x\n")
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == agents_md:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    issues = garden.check_opencode(src, dst)

    assert not any("Legacy embedded" in i for i in issues), issues


def test_check_manifest_reports_missing_and_stale_entries(tmp_path):
    _write(tmp_path / ".kilo" / "skill" / "alpha" / "SKILL.md", "x\n")
    _write(tmp_path / ".kilo" / "agents" / "agent-a.md", "x\n")
    _write(
        tmp_path / "agent.yaml",
        'version: "1.0.0"\n'
        "skills:\n"
        "  - ghost\n"
        "\n"
        "agents:\n"
        "  - ghost-agent\n"
        "other: value\n",
    )
    _write(tmp_path / ".harness.lock", '[harness]\nversion = "2.0.0"\n')

    issues = garden.check_manifest(tmp_path)

    assert "agent.yaml missing skill: alpha (exists in .kilo/skill/)" in issues
    assert "agent.yaml stale skill: ghost (no .kilo/skill/ghost/)" in issues
    assert "agent.yaml missing agent: agent-a (exists in .kilo/agents/)" in issues
    assert (
        "agent.yaml stale agent: ghost-agent (no .kilo/agents/ghost-agent.md)" in issues
    )
    assert "agent.yaml version 1.0.0 != .harness.lock version 2.0.0" in issues


def test_check_manifest_absent_and_matching(tmp_path):
    assert garden.check_manifest(tmp_path) == []

    _write(tmp_path / ".kilo" / "skill" / "alpha" / "SKILL.md", "x\n")
    _write(
        tmp_path / "agent.yaml",
        'version: "2.0.0"\nskills:\n  - alpha\n',
    )
    _write(tmp_path / ".harness.lock", '[harness]\nversion = "2.0.0"\n')

    assert garden.check_manifest(tmp_path) == []


def test_invariant_anchors_requires_a_list_and_ignores_unreadable_docs(
    tmp_path, monkeypatch
):
    _write(
        tmp_path / "contracts" / "invariants.json",
        json.dumps({"invariants": "nope"}),
    )
    issues = garden.check_invariant_anchors(tmp_path)
    assert issues == ["contracts/invariants.json has no invariants list"]

    valid = tmp_path / "valid"
    _write(
        valid / "contracts" / "invariants.json",
        json.dumps({"invariants": []}),
    )
    readme = valid / "README.md"
    _write(readme, "<!-- invariant:a -->\n")
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == readme:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    assert garden.check_invariant_anchors(valid) == []


def test_check_harness_fingerprint_missing_lock(tmp_path):
    issues = garden.check_harness_fingerprint(tmp_path)

    assert len(issues) == 1, issues
    assert "is missing" in issues[0]


def test_check_harness_fingerprint_target_missing_declared_warns(tmp_path, capsys):
    _write(
        tmp_path / ".harness.lock",
        "[harness]\n"
        'mode = "target"\n'
        'content_fingerprint = "sha256:abc"\n'
        "\n"
        "[shared_files]\n"
        "paths = [\n"
        '    "tools/gone.py",\n'
        "]\n",
    )

    issues = garden.check_harness_fingerprint(tmp_path)

    assert issues == []
    out = capsys.readouterr().out
    assert "WARN" in out
    assert "advisory" in out


def test_check_harness_fingerprint_reports_unreadable_declared_file(
    tmp_path, monkeypatch
):
    repo = _fingerprint_repo(tmp_path)
    _write_fingerprint_lock(repo, ["tools/a.py", "tools/b.py"])

    def _boom(_paths, _root):
        raise OSError("denied")

    monkeypatch.setattr(garden, "content_fingerprint", _boom)

    issues = garden.check_harness_fingerprint(repo)

    assert len(issues) == 1, issues
    assert "cannot read a declared harness file" in issues[0]


@pytest.mark.parametrize(
    ("script_body", "doc"),
    [
        pytest.param(
            _ARGPARSE_CLI,
            "Run `python tools/cli.py --bogus` no longer.\n",
            id="respects-negation-marker",
        ),
        pytest.param(
            _ARGPARSE_CLI,
            "Run `python tools/cli.py`.\n",
            id="command-without-flags",
        ),
        pytest.param(
            "",
            "Run `python tools/cli.py --bogus`.\n",
            id="empty-script-surface",
        ),
    ],
)
def test_check_doc_flags_skips_unchecked_lines(tmp_path, script_body, doc):
    root = _flag_fixture(tmp_path, script_body)
    _write(root / "AGENTS.md", doc)

    assert garden.check_doc_flags(root=root) == []


def test_script_flag_surface_missing_script_returns_empty(tmp_path):
    assert garden._script_flag_surface(tmp_path, "tools/nope.py") == ""


def test_script_flag_surface_syntax_error_returns_source(tmp_path):
    root = _flag_fixture(tmp_path, "def broken(:\n")

    assert garden._script_flag_surface(root, "tools/cli.py") == "def broken(:\n"


def test_script_flag_surface_collects_keyword_string_literals(tmp_path):
    body = _ARGPARSE_CLI.replace(
        "p.add_argument('--real')",
        "p.add_argument('--real', help='--described')",
    )
    root = _flag_fixture(tmp_path, body)

    assert "--described" in garden._script_flag_surface(root, "tools/cli.py")


def test_enforcement_claims_skips_non_files_outside_root_and_skipped_dirs(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    _write(
        root / "AGENTS.md",
        "`tools/dir.py` will block the commit.\n"
        "`tools/out.py` will block the commit.\n"
        "`tools/skip.py` will block the commit.\n",
    )
    (root / "tools" / "dir.py").mkdir(parents=True)
    _write(root / ".solocode" / "skip.py", "import sys\nsys.exit(2)\n")
    outside = tmp_path / "outside.py"
    _write(outside, "import sys\nsys.exit(2)\n")
    index = garden._TreeIndex(root, set())
    index.md_files = [root / "AGENTS.md"]
    index.by_name = {
        "dir.py": [root / "tools" / "dir.py"],
        "out.py": [outside],
        "skip.py": [root / ".solocode" / "skip.py"],
    }
    monkeypatch.setattr(garden, "_doc_scan_skip_dirs", lambda _root: {".solocode"})

    assert garden.check_enforcement_claims(root, index=index) == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param('X = set(["a", "b", "c"])\n', 3, id="set-of-list"),
        pytest.param('X = frozenset({"a", "b"})\n', 2, id="frozenset-of-set"),
        pytest.param("X = 5\n", None, id="non-literal-value"),
    ],
)
def test_count_pattern_list_handles_set_calls(tmp_path, source, expected):
    path = tmp_path / "mod.py"
    _write(path, source)

    assert garden._count_pattern_list(path, "X") == expected


def test_check_pattern_counts_skips_unreadable_doc(tmp_path, monkeypatch):
    root = _pattern_fixture(tmp_path, "3 destructive patterns\n")
    readme = root / "README.md"
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == readme:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    assert garden.check_pattern_counts(root) == []


def test_check_instruction_caps_unreadable_memory_md(tmp_path, monkeypatch):
    memory = tmp_path / ".kilo" / "memory" / "MEMORY.md"
    _write(memory, "ok\n")
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == memory:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    issues = garden.check_instruction_caps(tmp_path)

    assert len(issues) == 1, issues
    assert "MEMORY.md" in issues[0]


def test_check_launcher_defaults_unreadable_and_guarded(tmp_path, monkeypatch):
    _write(tmp_path / "guarded.ps1", "if ($x) { & claude --bare }\n")
    assert garden.check_launcher_defaults(tmp_path) == []

    locked = tmp_path / "locked.sh"
    _write(locked, "& claude --bare\n")
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == locked:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    assert garden.check_launcher_defaults(tmp_path) == []


def test_check_skill_refs_skips_when_not_a_harness(tmp_path):
    assert garden.check_skill_refs(tmp_path) == []


def test_check_skill_refs_handles_unreadable_skill_md(tmp_path, monkeypatch):
    root = _skillref_fixture(tmp_path, "See `testing-patterns` skill.\n")
    md = root / ".kilo" / "skill" / "plan" / "SKILL.md"
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == md:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    assert garden.check_skill_refs(root) == []


def test_check_no_symlinks_reports_top_level_symlink_with_unreadable_target(
    tmp_path, monkeypatch
):
    root = _symlink_fixture(tmp_path)
    top = root / ".kilo"
    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path, "is_symlink", lambda self: self == top or real_is_symlink(self)
    )

    def _deny_readlink(self):
        raise OSError("denied")

    monkeypatch.setattr(Path, "readlink", _deny_readlink)

    issues = garden.check_no_symlinks(root)

    assert any(
        i.startswith("Symlink in harness tree: .kilo -> unreadable target")
        for i in issues
    ), issues


_MAIN_CHECK_NAMES = (
    "check_no_symlinks",
    "check_gemini",
    "check_opencode",
    "check_skill_proposals",
    "check_shared_state",
    "check_manifest",
    "check_invariant_anchors",
    "check_harness_fingerprint",
    "check_script_syntax",
    "check_hook_references",
    "check_doc_counts",
    "check_doc_paths",
    "check_doc_flags",
    "check_instruction_caps",
    "check_enforcement_claims",
    "check_pattern_counts",
    "check_launcher_defaults",
    "check_skill_index",
    "check_skill_refs",
)


@pytest.mark.parametrize(
    ("results", "expected_rc"),
    [
        pytest.param(["issue"], 1, id="every-check-reports-drift"),
        pytest.param([], 0, id="every-check-is-clean"),
    ],
)
def test_main_reports_every_check_branch(
    tmp_path, monkeypatch, capsys, results, expected_rc
):
    monkeypatch.setattr(garden, "ROOT", tmp_path)
    for name in _MAIN_CHECK_NAMES:
        monkeypatch.setattr(garden, name, lambda *a, _r=results, **k: list(_r))

    rc = garden.main(["--staged"])

    out = capsys.readouterr().out
    assert rc == expected_rc
    assert "Total drift issues:" in out


def test_garden_script_entrypoint(monkeypatch):
    import runpy

    monkeypatch.setattr(sys, "argv", ["garden.py", "--staged"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(garden.__file__), run_name="__main__")

    assert exc.value.code in (0, 1)


def test_check_gemini_validates_launcher_and_gemini_roles(tmp_path, monkeypatch):
    kilo, gem = _make_engines(tmp_path, gemini_commands=1)
    (kilo / "instruction" / "instruction-a.md").write_text("body", encoding="utf-8")
    (gem / "instruction").mkdir(parents=True)
    (gem / "instruction" / "instruction-a.md").write_text("body", encoding="utf-8")
    (kilo / "skill" / "skill-a" / "SKILL.md").write_text("# a\n", encoding="utf-8")
    (gem / "skills" / "skill-a" / "SKILL.md").write_text("# a\n", encoding="utf-8")
    (gem / "commands" / "command-a.md").write_text("body", encoding="utf-8")
    (gem / "commands" / "cmd-0.md").unlink()

    monkeypatch.setattr(garden, "ROOT", tmp_path)
    issues = garden.check_gemini(kilo, gem)
    assert any("antigravity-env.ps1" in i for i in issues)
    assert any("gemini-roles.json" in i for i in issues)

    (tmp_path / "antigravity-env.ps1").write_text("# launcher\n", encoding="utf-8")
    (tmp_path / "tools" / "config").mkdir(parents=True)
    (tmp_path / "tools" / "config" / "gemini-roles.json").write_text(
        json.dumps({"default": "gemini-helium-medium"}), encoding="utf-8"
    )
    assert garden.check_gemini(kilo, gem) == []

    (tmp_path / "tools" / "config" / "gemini-roles.json").write_text(
        json.dumps({"default": "deepseek-v4"}), encoding="utf-8"
    )
    bad = garden.check_gemini(kilo, gem)
    assert any("'default' must start with 'gemini-'" in i for i in bad)
