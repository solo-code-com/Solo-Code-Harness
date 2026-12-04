#!/usr/bin/env python3
"""Tests for this repository's own .gitignore rules covering .solocode/.

Unlike tools/test_text_hygiene.py, which builds throwaway repositories, these
tests read the real checkout: the rules they guard are this repository's own
.gitignore, so a tmp_path fixture would measure nothing. ``git ls-files`` and
``git check-ignore`` run with ``cwd=ROOT``.

Usage:
    python -m pytest tools/test_repo_ignore_rules.py -q
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not installed or not on PATH"
)


def is_harness_source_repo(root: Path = ROOT) -> bool:
    """True only in the harness source checkout.

    The mirror-ignore rules guarded below describe how this repository builds its
    mirrors: `.kilo/` is the tracked source and every other engine tree is generated
    output. A deployed target ships those trees as tracked files, so the same rules are
    wrong there and the three tests that assert them would fail a correct install.

    Three facts together, because any one alone is either spoofable or survives a bad
    install: the lock says `mode = "root"`, and the source-only artifacts `SPEC.md` and
    `tools/deploy.py` are present. A `git pull` install keeps all three until it is
    migrated to a `deploy.py` target; that migration is `deploy.py`'s job, not a test's.
    """
    from tools.harness_fingerprint import lock_value

    lock = root / ".harness.lock"
    if not lock.is_file():
        return False
    text = lock.read_text(encoding="utf-8", errors="replace")
    if lock_value(text, "harness", "mode") != "root":
        return False
    return (root / "SPEC.md").is_file() and (root / "tools" / "deploy.py").is_file()


source_repo_only = pytest.mark.skipif(
    not is_harness_source_repo(),
    reason="mirror-ignore invariant of the harness source repo; a target tracks its mirrors",
)


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    """Run git in this repository and return the process, exit code included."""
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )


@requires_git
def test_executor_config_template_is_tracked() -> None:
    result = _git("ls-files", "--error-unmatch", ".solocode/executor-config.json")
    assert result.returncode == 0, (
        "deploy.py copies .solocode/executor-config.json into every target, so a "
        f"clone must carry it: {result.stderr.strip()}"
    )


@requires_git
def test_executor_mode_is_ignored() -> None:
    ignored = _git("check-ignore", "-q", ".solocode/executor-mode")
    assert ignored.returncode == 0, (
        ".solocode/executor-mode must stay ignored: the local copy is 'off' and "
        "deploy.py copies it into every target"
    )
    tracked = _git("ls-files", "--error-unmatch", ".solocode/executor-mode")
    assert tracked.returncode != 0, (
        ".solocode/executor-mode is tracked; a clone and every deployment would "
        "start with the write gate already disabled"
    )


@requires_git
def test_runtime_state_is_ignored() -> None:
    result = _git("check-ignore", "-q", ".solocode/sessions/example.json")
    assert result.returncode == 0, (
        ".solocode/sessions/ holds personal runtime state and must never be committed"
    )


def test_no_directory_exclusion_shadows_the_solocode_negations() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    shadowing = [
        line.strip()
        for line in lines
        if line.strip()
        and not line.strip().startswith("#")
        and line.strip().rstrip("/") == ".solocode"
    ]
    assert shadowing == [], (
        "a bare directory exclusion makes git skip .solocode/ entirely, which "
        "silently re-kills every negation below it; shadowing pattern(s) found: "
        f"{shadowing!r}"
    )


@source_repo_only
@requires_git
@pytest.mark.parametrize(
    "rule",
    [
        ".agents/skills/",
        ".gemini/antigravity/agents/",
        ".gemini/antigravity/instruction/",
        ".gemini/antigravity/skills/",
        ".opencode/agents/",
        ".opencode/commands/",
        ".opencode/skills/",
        ".opencode/opencode.json",
    ],
)
def test_generated_mirrors_are_ignored(rule: str) -> None:
    """The mirrors are build output: `.kilo/` is the only tracked source."""
    result = _git("check-ignore", "--no-index", "-v", rule)
    assert result.returncode == 0, f"{rule} is not ignored: {result.stderr.strip()}"
    assert ".gitignore" in result.stdout


@source_repo_only
@requires_git
def test_no_generated_mirror_is_tracked() -> None:
    """A tracked mirror would make the ignore rules a lie and the clone stale."""
    listing = _git(
        "ls-files",
        "-z",
        ".agents/skills",
        ".opencode/skills",
        ".gemini/antigravity/skills",
        ".opencode/agents",
        ".opencode/commands",
    )
    tracked = [p for p in listing.stdout.split("\0") if p.strip()]
    assert tracked == [], f"still tracked: {tracked[:5]}"


@source_repo_only
@requires_git
def test_the_ignore_block_matches_the_constant_deploy_uses() -> None:
    """The rules exist twice: as text in .gitignore, as a tuple in code.

    deploy.py and bench_garden.py read the tuple, ruff reads the file, so the
    two must name the same trees. Drift here is silent: the file would ignore a
    tree the merge filter still copies to targets, or the reverse.
    """
    from tools.mirror_manifest import GENERATED_MIRROR_IGNORES

    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ">>> generated mirrors" in ln)
    end = next(i for i, ln in enumerate(lines) if "<<< generated mirrors" in ln)
    block = {
        ln.strip()
        for ln in lines[start + 1 : end]
        if ln.strip() and not ln.strip().startswith("#")
    }

    assert block == set(GENERATED_MIRROR_IGNORES), (
        f"only in .gitignore: {sorted(block - set(GENERATED_MIRROR_IGNORES))}; "
        f"only in the constant: {sorted(set(GENERATED_MIRROR_IGNORES) - block)}"
    )


def test_this_checkout_is_the_harness_source_repo() -> None:
    assert is_harness_source_repo() is True


def test_a_tree_without_a_lock_is_not_the_source_repo(tmp_path) -> None:
    assert is_harness_source_repo(tmp_path) is False


def test_a_target_lock_is_not_the_source_repo(tmp_path) -> None:
    """`mode = "target"` alone disqualifies a tree, even with both artifacts."""
    (tmp_path / ".harness.lock").write_text(
        '[harness]\nmode = "target"\n', encoding="utf-8"
    )
    (tmp_path / "SPEC.md").write_text("x\n", encoding="utf-8")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "deploy.py").write_text("", encoding="utf-8")

    assert is_harness_source_repo(tmp_path) is False


def test_a_root_lock_without_the_source_artifacts_is_not_the_source_repo(
    tmp_path,
) -> None:
    (tmp_path / ".harness.lock").write_text(
        '[harness]\nmode = "root"\n', encoding="utf-8"
    )
    assert is_harness_source_repo(tmp_path) is False


def test_a_root_lock_with_the_artifacts_is_the_source_repo(tmp_path) -> None:
    (tmp_path / ".harness.lock").write_text(
        '[harness]\nmode = "root"\n', encoding="utf-8"
    )
    (tmp_path / "SPEC.md").write_text("x\n", encoding="utf-8")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "deploy.py").write_text("", encoding="utf-8")

    assert is_harness_source_repo(tmp_path) is True


def test_a_root_lock_with_deploy_but_no_spec_is_not_the_source_repo(tmp_path) -> None:
    """`deploy.py` alone is not enough: a migrated target can keep it."""
    (tmp_path / ".harness.lock").write_text(
        '[harness]\nmode = "root"\n', encoding="utf-8"
    )
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "deploy.py").write_text("", encoding="utf-8")

    assert is_harness_source_repo(tmp_path) is False
