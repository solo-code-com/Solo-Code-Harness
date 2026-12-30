#!/usr/bin/env python3
"""
Deploy Safety Tests
===================
Regression guards for tools/deploy.py's stale-cleanup logic.

Background: _cleanup_stale_files() used to decide what to delete at a target
project's ROOT by matching file EXTENSIONS (.md/.json/.yml/.ps1/...). Every
config file of a normal JS/TS/Docker project matches that filter, so deploying
the harness into a real project silently deleted package.json, package-lock.json,
tsconfig.json, docker-compose.yml and README.md from disk — breaking the build
with "Module not found: Can't resolve '@/lib/...'" once the tsconfig path
aliases disappeared.

The fix: cleanup may only remove root files the harness itself deployed
(ROOT_FILES + RETIRED_ROOT_FILES + .harness.lock). These tests pin that.

Usage:
    python -m pytest tools/test_deploy.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Unconditional: under `pytest tools/` the root is already on sys.path, so a guard
# left this file with one line the suite could never reach, and a duplicate entry
# costs nothing.
sys.path.insert(0, str(ROOT))

from tools import deploy  # noqa: E402
from tools.harness_fingerprint import lock_value  # noqa: E402

# Captured before the autouse fixture below replaces it: the tests that exercise
# the seam need the real function, and a fixture cannot be un-patched from a test.
_REAL_ENSURE_MIRRORS = deploy._ensure_mirrors


@pytest.fixture(autouse=True)
def _no_mirror_generation(monkeypatch):
    """A test must not regenerate the real repository's mirrors.

    `_ensure_mirrors()` runs the generator against the checkout this file lives
    in, so an unpatched call would write during a test run. The tests that
    exercise the seam patch it again themselves.
    """
    monkeypatch.setattr(deploy, "_ensure_mirrors", lambda: 0)


def _write(path: Path, text: str = "{}") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# Files a typical target project owns at its root. None of these belong to
# the harness, so none may ever be deleted by a deploy.
PROJECT_ROOT_FILES = [
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "docker-compose.yml",
    "next.config.mjs",
    "vite.config.ts",
    "README.md",
    "SPEC.md",
    "plan.md",
    "Dockerfile",
    "server.py",
    "pnpm-lock.yaml",
    "biome.json",
    "turbo.json",
    "renovate.json",
    "CHANGELOG.md",
]


def _make_project(tmp_path: Path) -> Path:
    proj = tmp_path / "target"
    for name in PROJECT_ROOT_FILES:
        _write(proj / name)
    _write(proj / "src" / "index.ts", "export {}\n")
    return proj


def test_project_root_files_survive_deploy(tmp_path):
    """The regression: deploy must not delete project-owned root files."""
    proj = _make_project(tmp_path)

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    survivors = {p.name for p in proj.iterdir() if p.is_file()}
    missing = [n for n in PROJECT_ROOT_FILES if n not in survivors]
    assert not missing, f"deploy deleted project-owned files: {missing}"
    assert removed == 0, f"nothing was stale, but {removed} file(s) removed"


def test_dry_run_does_not_touch_disk(tmp_path):
    proj = _make_project(tmp_path)
    before = {p.name for p in proj.iterdir() if p.is_file()}

    deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=True)

    after = {p.name for p in proj.iterdir() if p.is_file()}
    assert before == after, "dry_run must not modify the filesystem"


def test_retired_harness_file_is_removed(tmp_path):
    """Cleanup must still do its job for files the harness once deployed."""
    proj = _make_project(tmp_path)
    _write(proj / "opencode.json")  # now ACTIVE (reintroduced v4.2.0) — must survive
    _write(proj / "opencode.ps1")  # retired launcher — must be removed

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    assert (proj / "opencode.json").exists(), "active harness file must not be cleaned"
    assert not (proj / "opencode.ps1").exists(), "retired harness file not cleaned"
    assert removed == 1, f"expected 1 removal, got {removed}"
    # ...and the project's own files are still untouched.
    assert (proj / "package.json").exists()
    assert (proj / "tsconfig.json").exists()


def test_current_harness_files_are_kept(tmp_path):
    """Files the harness actively ships must not be flagged stale."""
    proj = _make_project(tmp_path)
    shipped = [f for f in deploy.ROOT_FILES if (deploy.ROOT / f).is_file()]
    assert shipped, "expected some ROOT_FILES to exist in the source repo"
    for name in shipped:
        _write(proj / name)

    deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    for name in shipped:
        assert (proj / name).exists(), f"actively-shipped harness file deleted: {name}"


def test_cleanup_scope_is_a_closed_set(tmp_path):
    """No project-owned name may leak into the harness-owned delete list."""
    owned = deploy.HARNESS_OWNED_ROOT_FILES
    for name in PROJECT_ROOT_FILES:
        assert name not in owned, (
            f"{name!r} is a project-owned file but appears in "
            f"HARNESS_OWNED_ROOT_FILES — deploy would delete it"
        )


def test_retired_files_are_not_also_shipped(tmp_path):
    """A name cannot be both actively shipped and retired."""
    overlap = set(deploy.ROOT_FILES) & deploy.RETIRED_ROOT_FILES
    assert not overlap, f"names are both shipped and retired: {overlap}"


# ─── shared directories (.github / .vscode / tools) ─────────────────────────
#
# Second instance of the same bug class: the per-directory loop deleted
# everything not in the current manifest, but .github/.vscode/tools are
# SHARED with the target project. A deploy would have wiped the project's
# CI workflows, CODEOWNERS, dependabot config, editor settings and dev
# scripts. Only explicitly retired harness files may be removed there.

PROJECT_SHARED_FILES = {
    ".github/workflows/deploy-prod.yml": "name: deploy\n",
    ".github/workflows/ci.yml": "name: project CI\n",
    ".github/CODEOWNERS": "* @team\n",
    ".github/dependabot.yml": "version: 2\n",
    ".github/ISSUE_TEMPLATE/bug.md": "bug\n",
    ".vscode/launch.json": "{}\n",
    ".vscode/settings.json": "{}\n",
    "tools/seed_db.py": "print(1)\n",
    "tools/migrate.sh": "echo hi\n",
}


def _make_shared(tmp_path: Path) -> Path:
    proj = tmp_path / "shared"
    for rel, body in PROJECT_SHARED_FILES.items():
        _write(proj / rel, body)
    return proj


def test_project_files_in_shared_dirs_survive(tmp_path):
    proj = _make_shared(tmp_path)

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    for rel, body in PROJECT_SHARED_FILES.items():
        p = proj / rel
        assert p.exists(), f"deploy deleted project file in shared dir: {rel}"
        assert p.read_text(encoding="utf-8") == body, f"content changed: {rel}"
    assert removed == 0, f"nothing was stale, but {removed} file(s) removed"


def test_retired_shared_file_is_removed(tmp_path):
    """Cleanup must still remove harness files that shared dirs once held."""
    proj = _make_shared(tmp_path)
    for rel in deploy.RETIRED_SHARED_FILES:
        _write(proj / rel, "stale harness file\n")

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    for rel in deploy.RETIRED_SHARED_FILES:
        assert not (proj / rel).exists(), f"retired harness file not cleaned: {rel}"
    assert removed == len(deploy.RETIRED_SHARED_FILES)
    # Project files in the same directories are untouched.
    for rel in PROJECT_SHARED_FILES:
        assert (proj / rel).exists(), f"collateral damage: {rel}"


def test_retired_shared_files_are_cleanable_despite_exclusion(tmp_path):
    """Regression: should_copy() must not shadow retired-file cleanup.

    Files are usually retired *by being added to EXCLUDE_FILES*, which makes
    should_copy() return False. When the should_copy() skip ran first, those
    files became permanently uncleanable — cleanup silently removed nothing.
    """
    assert deploy.RETIRED_SHARED_FILES, "expected at least one retired shared file"
    for rel in deploy.RETIRED_SHARED_FILES:
        proj = tmp_path / f"case_{Path(rel).name}"
        _write(proj / rel, "x\n")
        removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)
        assert removed == 1, f"{rel} was not cleaned (removed={removed})"


def test_shared_dirs_are_disjoint_from_exclusive(tmp_path):
    overlap = deploy.SHARED_DIRS & deploy.EXCLUSIVE_HARNESS_DIRS
    assert not overlap, f"a dir cannot be both shared and exclusive: {overlap}"


def test_every_deployed_dir_is_classified(tmp_path):
    """A new DIRS_ALL entry must be declared shared or exclusive.

    Otherwise it silently defaults to full-wipe cleanup — the exact failure
    mode that destroyed project files in .github/ and tools/.
    """
    # A nested entry (".agents/skills") is classified by its top segment: the
    # parent directory is harness-owned; the entry only narrows what ships.
    known = {
        d.split("/", 1)[0] for d in deploy.SHARED_DIRS | deploy.EXCLUSIVE_HARNESS_DIRS
    }
    unclassified = [d for d in deploy.DIRS_ALL if d.split("/", 1)[0] not in known]
    assert not unclassified, (
        f"unclassified deploy dirs {unclassified} — add each to SHARED_DIRS "
        f"(project also owns files there) or EXCLUSIVE_HARNESS_DIRS"
    )


def test_retired_shared_files_live_in_shared_dirs(tmp_path):
    for rel in deploy.RETIRED_SHARED_FILES:
        top = rel.split("/", 1)[0]
        assert top in deploy.SHARED_DIRS, (
            f"{rel} is listed as a retired SHARED file but {top}/ is not a shared dir"
        )


# ─── boundary declaration (.harness.lock) ───────────────────────────────────
#
# The whole point of the harness is that a model can tell control-plane files
# from the project's own code. .harness.lock is what it reads to do that, so
# a wrong boundary is a correctness bug, not a docs nit: it either invites a
# model to "fix" the project's CI as if it were harness config, or makes it
# treat harness files as project code to be refactored.


def _parse_lock_paths(lock_text: str) -> set[str]:
    """Extract [shared_files].paths — NOT the shared_dirs list above it."""
    import re

    block = lock_text.split("paths = [")[1].split("]")[0]
    return set(re.findall(r'"([^"]+)"', block))


def test_lock_shared_files_match_deployed_files(tmp_path):
    """Declared harness paths must equal what deploy actually ships there.

    A target lock declares only the files the deploy shipped into that target.
    """
    # .github/agents/*.agent.md are generated at deploy time from .copilot/agents/,
    # so they exist only AFTER a deploy generates them and cannot be copied from
    # ROOT here; test_lock_never_claims_a_project_file still covers their
    # declaration.
    copied = [
        p
        for p in deploy._shared_harness_paths(deploy.DIRS_ALL)
        if (deploy.ROOT / p).is_file()
    ]
    for rel in copied:
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((deploy.ROOT / rel).read_bytes())
    deploy._generate_harness_lock(tmp_path, dry_run=False, dirs=deploy.DIRS_ALL)
    lock_text = (tmp_path / ".harness.lock").read_text(encoding="utf-8")
    declared = _parse_lock_paths(lock_text)
    expected = set(copied)
    assert declared == expected, (
        f"lock drifted from reality: missing={expected - declared}, "
        f"phantom={declared - expected}"
    )
    assert declared, "no shared harness paths declared at all"
    for rel in sorted(declared):
        assert (tmp_path / rel).is_file(), (
            f"declared path is not a file in the target: {rel}"
        )
    assert lock_value(lock_text, "harness", "content_fingerprint") == (
        deploy.harness_content_fingerprint(sorted(declared), tmp_path)
    ), "recorded content_fingerprint does not match the files in the target"


def test_lock_declares_shared_dirs_separately_from_owned_dirs(tmp_path):
    """Shared dirs must NOT be listed as wholly-harness directories.

    Listing .github/.vscode/tools under `dirs` told models that a project's
    own CI workflows and dev scripts were harness infrastructure.
    """
    deploy._generate_harness_lock(tmp_path, dry_run=False, dirs=deploy.DIRS_ALL)
    text = (tmp_path / ".harness.lock").read_text(encoding="utf-8")
    owned_block = text.split("dirs = [")[1].split("]")[0]
    for d in deploy.SHARED_DIRS:
        assert f'"{d}"' not in owned_block, (
            f"{d} is a shared dir but .harness.lock lists it as wholly harness"
        )
    shared_block = text.split("shared_dirs = [")[1].split("]")[0]
    for d in deploy.SHARED_DIRS:
        assert f'"{d}"' in shared_block, f"{d} missing from lock's shared_dirs"


def test_lock_never_claims_a_project_file(tmp_path):
    """A file the harness does not ship must never appear as harness."""
    declared = set(deploy._shared_harness_paths(deploy.DIRS_ALL))
    intruders = {
        ".github/workflows/deploy-prod.yml",
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        ".vscode/launch.json",
        "tools/seed_db.py",
    }
    overlap = declared & intruders
    assert not overlap, f"lock would claim project-owned files as harness: {overlap}"


# ─── the lock TEMPLATE must not drift from the deploy data model ────────────
#
# The template is a static string, so nothing tied it to ROOT_FILES /
# EXCLUSIVE_HARNESS_DIRS / SHARED_DIRS. It silently fell behind: .opencode
# (a whole first-class engine dir) was missing from `dirs`, and opencode.json,
# eslint.config.mjs and .env.template were missing from `files` -- so every
# deployed lock told the model those were project code it could edit.


def _parse_template_list(template: str, key: str) -> list[str]:
    import re

    m = re.search(rf"^{key} = \[(.*?)\]$", template, re.MULTILINE | re.DOTALL)
    assert m, f"lock template has no top-level {key} = [...] block"
    return re.findall(r'"([^"]+)"', m.group(1))


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        pytest.param("dirs", deploy.EXCLUSIVE_HARNESS_DIRS, id="owned-dirs"),
        pytest.param("shared_dirs", deploy.SHARED_DIRS, id="shared-dirs"),
        pytest.param("files", set(deploy.ROOT_FILES), id="root-files"),
    ],
)
def test_lock_template_matches_deploy_sets(key, expected):
    declared = set(_parse_template_list(deploy.HARNESS_LOCK_TEMPLATE, key))
    assert declared == expected, (
        f"lock template {key} drifted: "
        f"missing={expected - declared}, phantom={declared - expected}"
    )


def test_root_lock_version_matches_pyproject_fallback():
    """The committed lock must carry the version deploy will stamp.

    pyproject fallback-version was left at 4.1.0 while agent.yaml moved to
    4.2.0, so every deploy shipped a lock that garden.py immediately flagged
    as drift against agent.yaml.
    """
    lock = (deploy.ROOT / ".harness.lock").read_text(encoding="utf-8")
    lock_version = ""
    for line in lock.splitlines():
        s = line.strip()
        if s.startswith("version"):
            lock_version = s.split("=", 1)[1].strip().strip('"')
            break

    pyproject = (deploy.ROOT / "pyproject.toml").read_text(encoding="utf-8")
    fallback = ""
    for line in pyproject.splitlines():
        if line.strip().startswith("fallback-version"):
            fallback = line.split("=", 1)[1].strip().strip('"')
            break

    assert lock_version and fallback, "missing version in lock or pyproject"
    assert lock_version == fallback, (
        f"root .harness.lock version {lock_version!r} != pyproject "
        f"fallback-version {fallback!r}"
    )


def test_root_lock_dirs_match_exclusive_dirs():
    """The committed lock's dirs must equal the exclusive set -- no more, no less.

    The root lock is a SUPERSET of what deploy ships (this repo IS the
    harness; a target receives a subset), so it is NOT required to match the
    template's dirs exactly. But an engine dir silently dropped when the lock
    is regenerated is the failure this catches, and an extra dir means someone
    added a boundary without saying so.
    """
    lock = (deploy.ROOT / ".harness.lock").read_text(encoding="utf-8")
    declared = set(_parse_template_list(lock, "dirs"))

    expected = deploy.EXCLUSIVE_HARNESS_DIRS

    assert declared == expected, (
        f"root .harness.lock dirs drifted from EXCLUSIVE_HARNESS_DIRS: "
        f"missing={expected - declared}, phantom={declared - expected}"
    )


def test_a_new_exclusive_dir_must_appear_in_the_lock_template():
    """The lock template's `dirs` list is what the reader believes.

    Regenerating the lock uses the template, not `EXCLUSIVE_HARNESS_DIRS`, so a dir
    added to the constant and not to the template would silently vanish from the
    manifest. This is the check the deleted `LOCAL_ONLY_HARNESS_DIRS` comment claimed.
    """
    source = (deploy.ROOT / "tools" / "deploy.py").read_text(encoding="utf-8")
    template = source.split('HARNESS_LOCK_TEMPLATE = """', 1)[1].split('"""', 1)[0]

    for name in sorted(deploy.EXCLUSIVE_HARNESS_DIRS):
        assert f'    "{name}",' in template, (
            f"{name} is in EXCLUSIVE_HARNESS_DIRS but not in the lock template"
        )


def test_root_lock_shared_files_cover_every_tracked_shared_file():
    """The root lock's shared list must cover every tracked file in shared dirs.

    Found the hard way on 2026-10-15: 26 tracked harness files (session_registry,
    session_control, win_sandbox, gui_server, subagent_cli, codex_delegate and
    their suites) were missing from the manifest, so anything reading it would
    treat real harness files as project code.
    """
    lock = (deploy.ROOT / ".harness.lock").read_text(encoding="utf-8")
    declared = _parse_lock_paths(lock)
    tracked = set(deploy._root_shared_paths())

    assert tracked - declared == set(), (
        f"root .harness.lock misses tracked harness files: {sorted(tracked - declared)}"
    )
    assert declared - tracked == set(), (
        f"root .harness.lock declares paths git does not track: "
        f"{sorted(declared - tracked)}"
    )


def test_root_lock_is_reproducible_from_the_generator(tmp_path):
    """Regenerating must reproduce the committed lock apart from `generated_at`.

    Regenerating through the deploy path instead of `root_mode` drops 39 boundaries
    (tools/deploy.py, garden.py, test_e2e.py, the test suites, .github/workflows/*),
    so this asserts the root path specifically. A file added under a shared dir and
    a lock left unrefreshed is the drift this fails on.
    """
    deploy._generate_harness_lock(tmp_path, root_mode=True)

    def body(path: Path) -> list[str]:
        return [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.startswith("generated_at")
        ]

    assert body(tmp_path / ".harness.lock") == body(deploy.ROOT / ".harness.lock")


def test_root_lock_flag_regenerates_this_repos_lock(monkeypatch):
    """`--root-lock` must go through root_mode, never the deploy path."""
    calls: dict = {}
    monkeypatch.setattr(
        deploy,
        "_generate_harness_lock",
        lambda target, dry_run=False, **kwargs: calls.update(
            target=target, dry_run=dry_run, **kwargs
        ),
    )
    monkeypatch.setattr(sys, "argv", ["deploy.py", "--root-lock"])

    assert deploy.main() == 0
    assert calls == {"target": deploy.ROOT, "dry_run": False, "root_mode": True}


def test_harness_test_files_are_never_deployed(tmp_path):
    """tools/test_*.py test THIS repo, not the target project.

    These were excluded by a hand-maintained list, so every new test file
    leaked into deployed projects until someone remembered to add it --
    test_deploy.py and test_garden.py both did. Now excluded by rule, except
    SHIPPED_TEST_MODULES: a shipped gate imports tools/test_cache.py at runtime.
    """
    test_files = sorted((deploy.ROOT / "tools").glob("test_*.py"))
    assert test_files, "expected harness test files to exist"
    assert deploy.SHIPPED_TEST_MODULES == ("test_cache.py",)
    for f in test_files:
        if f.name in deploy.SHIPPED_TEST_MODULES:
            assert deploy.should_copy(f), (
                f"{f.name} is imported by a shipped gate and must deploy"
            )
            continue
        assert not deploy.should_copy(f), f"harness test file would deploy: {f.name}"


# ─── boundary docs must not contradict the shared-dir reality ───────────────

BOUNDARY_DOCS = [
    "AGENTS.md",
    "CLAUDE.md",
    ".kilo/instruction/harness-boundaries.md",
    ".copilot/instruction/harness-boundaries.md",
    ".gemini/antigravity/instruction/harness-boundaries.md",
    ".gemini/antigravity/AGENTS.md",
    ".github/copilot-instructions.md",
]


def test_boundary_docs_flag_shared_dirs(tmp_path):
    """Every boundary doc that mentions a shared dir must call it shared.

    These docs are what a model reads to decide "is this file mine to
    change?". Claiming .github/ or tools/ is wholly harness invites it to
    ignore the project's own CI and dev scripts -- or to "clean up" harness
    files as if they were project code.
    """
    offenders = []
    for rel in BOUNDARY_DOCS:
        p = deploy.ROOT / rel
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace").lower()
        if not any(d in text for d in ("`.github/", "`tools/", "`.vscode/")):
            continue
        if "shared" not in text and "dùng chung" not in text:
            offenders.append(rel)
    assert not offenders, (
        f"boundary docs mention shared dirs without marking them shared: {offenders}"
    )


# ─── live-deploy safety guard ───────────────────────────────────────────────
#
# deploy() writes ~485 files and removes retired harness files, with no
# backup. If the target has uncommitted work there is no clean `git checkout`
# to undo it, so a LIVE deploy there must be confirmed explicitly.

import subprocess  # noqa: E402


def _git_repo(tmp_path: Path, *, dirty: bool) -> Path:
    repo = tmp_path / ("dirty" if dirty else "clean")
    repo.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    import os

    env = {**os.environ, **env}
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    (repo / "package.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "init"], check=True, env=env
    )
    if dirty:
        (repo / "package.json").write_text("{modified}\n", encoding="utf-8")
    return repo


@pytest.mark.parametrize(
    ("dirty", "confirmations"),
    [
        pytest.param(
            False,
            [(False, True)],
            id="clean-repo-needs-no-confirmation",
        ),
        pytest.param(
            True,
            [(False, False)],
            id="dirty-repo-is-blocked-without-yes",
        ),
        pytest.param(
            True,
            [(True, True)],
            id="dirty-repo-proceeds-with-yes",
        ),
        pytest.param(
            None,
            [(False, False), (True, True)],
            id="non-git-target-is-blocked-without-yes",
        ),
    ],
)
def test_confirm_unsafe_deploy(tmp_path, dirty, confirmations):
    if dirty is None:
        repo = tmp_path / "plain"
        repo.mkdir()
        assert deploy._uncommitted_changes(repo) is None
    else:
        repo = _git_repo(tmp_path, dirty=dirty)
        if dirty:
            assert deploy._uncommitted_changes(repo), "expected a dirty tree"
        else:
            assert deploy._uncommitted_changes(repo) == []
    for assume_yes, expected in confirmations:
        # Non-interactive (pytest has no TTY) must refuse rather than hang.
        assert deploy._confirm_unsafe_deploy(repo, assume_yes=assume_yes) is expected


def test_blocked_deploy_writes_nothing(tmp_path):
    """An aborted deploy must leave the target untouched."""
    repo = _git_repo(tmp_path, dirty=True)
    before = {p.name for p in repo.iterdir()}

    rc = deploy.deploy(str(repo), dry_run=False, assume_yes=False)

    assert rc == 1, "aborted deploy should exit non-zero"
    assert {p.name for p in repo.iterdir()} == before, "aborted deploy wrote files"
    assert not (repo / ".harness.lock").exists()


def test_dry_run_is_never_blocked(tmp_path):
    """--dry-run writes nothing, so it must not require confirmation."""
    repo = _git_repo(tmp_path, dirty=True)
    rc = deploy.deploy(str(repo), dry_run=True, assume_yes=False)
    assert rc == 0, "dry-run was blocked by the live-deploy guard"
    assert not (repo / ".harness.lock").exists()


# ??? upgrade note for a target that carries an earlier harness ???????????????


@pytest.mark.parametrize(
    ("files", "expect_note", "named", "survivors"),
    [
        pytest.param(
            {
                "SPEC.md": "# Solo-Code-Harness - Specification (SPEC) v4.1.0\n",
                "docs/deepseek-harness-upgrade-review-plan.md": "old doc\n",
            },
            True,
            ("SPEC.md", "docs/deepseek-harness-upgrade-review-plan.md"),
            ("SPEC.md", "docs/deepseek-harness-upgrade-review-plan.md"),
            id="legacy-docs-named-and-kept",
        ),
        pytest.param(
            {
                "SPEC.md": (
                    "# Acme Platform - Specification v1\n\nOwned by the project.\n"
                ),
                "docs/architecture.md": "# Architecture\n",
            },
            False,
            (),
            ("SPEC.md",),
            id="ignores-projects-own-spec-md",
        ),
        pytest.param(
            {"package.json": "{}\n"},
            False,
            (),
            (),
            id="silent-for-fresh-target",
        ),
    ],
)
def test_upgrade_note(
    tmp_path: Path, files, expect_note, named, survivors, monkeypatch, capsys
) -> None:
    """Upgrading warns about legacy root docs and never removes them."""
    proj = tmp_path / "target"
    for name, text in files.items():
        _write(proj / name, text)

    # Run in-process so the autouse `_no_mirror_generation` fixture applies;
    # a subprocess bypassed it and rewrote `.kilo/mirror-manifest.json` on ROOT.
    monkeypatch.setattr(sys, "argv", ["deploy.py", "deploy", str(proj), "--yes"])
    deploy.main()
    output = capsys.readouterr().out

    if expect_note:
        assert "from an earlier harness" in output, output[-800:]
        tail = output.split("from an earlier harness", 1)[1]
        for name in named:
            assert name in tail, (
                "the note must name the file the operator has to look at"
            )
        for name in survivors:
            assert (proj / name).is_file(), (
                "a project-owned root doc must survive an upgrade"
            )
    else:
        assert "from an earlier harness" not in output, output[-800:]
        for name in survivors:
            assert (proj / name).is_file(), (
                "the project's own spec must survive untouched"
            )


# --- the deploy must not replace a project's .gitignore (measured on a real upgrade) ------------


def test_deploy_keeps_a_projects_own_gitignore_rules(tmp_path: Path) -> None:
    """A target's own .gitignore rules survive, and the harness rules are guaranteed present.

    The first live upgrade dropped five rules a project had written (*.log, logs/, one of its own
    source paths, *.exe, .kilo/worktrees/) because .gitignore is in ROOT_FILES and was copied over.
    A deploy cannot know which of a project's rules matter, so it now keeps the file and appends
    only what is missing.
    """
    proj = tmp_path / "has-gitignore"
    proj.mkdir()
    _write(
        proj / ".gitignore", "# project rules\nsource_code/only/here/\n*.log\n.venv/\n"
    )

    rc = deploy.deploy(str(proj), dry_run=False, assume_yes=True)
    assert rc == 0

    merged = (proj / ".gitignore").read_text(encoding="utf-8")
    assert "source_code/only/here/" in merged, "the project's own rule was dropped"
    assert "*.log" in merged
    assert "*.venv" not in merged
    # rules the harness depends on are now present even though the project never wrote them
    assert ".env" in merged
    assert ".solocode/" in merged
    assert "__pycache__/" in merged
    # and nothing was duplicated
    lines = [ln for ln in merged.splitlines() if ln.strip()]
    assert len(lines) == len(set(lines)), "the merge duplicated a rule"


def test_gitignore_merge_is_idempotent(tmp_path: Path) -> None:
    """A second deploy has nothing to add, so the file does not grow."""
    proj = tmp_path / "idempotent"
    proj.mkdir()
    _write(proj / ".gitignore", "my-own-rule/\n")

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0
    first = (proj / ".gitignore").read_bytes()
    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0
    second = (proj / ".gitignore").read_bytes()

    assert first == second, "the second deploy changed .gitignore again"
    assert first.decode("utf-8").count("added by the Solo-Code Harness deploy") == 1


def test_fresh_target_gets_the_harness_gitignore_without_the_mirror_block(
    tmp_path: Path,
) -> None:
    """No existing file means the harness version is written, minus one block.

    The source repo ignores its generated mirrors because it can rebuild them.
    A target cannot: it receives them as files and has to commit them, so the
    rules (and the comment explaining them) must not follow.
    """
    proj = tmp_path / "fresh"
    proj.mkdir()

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0

    source = (ROOT / ".gitignore").read_text(encoding="utf-8")
    written = (proj / ".gitignore").read_text(encoding="utf-8")
    assert written == deploy._strip_generated_mirror_block(source)
    assert written != source, "the mirror block was copied to the target"
    assert ".env" in written and ".solocode/" in written


def test_a_target_never_inherits_the_generated_mirror_rules(tmp_path: Path) -> None:
    """The eight ignore rules would hide every skill from the target's git."""
    proj = tmp_path / "no-mirror-rules"
    proj.mkdir()

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0

    written = (proj / ".gitignore").read_text(encoding="utf-8")
    rules = {ln.strip() for ln in written.splitlines()}
    leaked = sorted(rule for rule in deploy.GENERATED_MIRROR_IGNORES if rule in rules)
    assert leaked == [], f"a target would never commit its mirrors: {leaked}"
    assert "generated mirrors" not in written, "the marker block followed the rules"


def test_merging_into_a_project_gitignore_also_drops_the_block(tmp_path: Path) -> None:
    """A project that already has .gitignore takes the merge path, not the copy."""
    proj = tmp_path / "merge"
    proj.mkdir()
    _write(proj / ".gitignore", "project-only-rule/\n")

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0

    merged = (proj / ".gitignore").read_text(encoding="utf-8")
    assert "project-only-rule/" in merged, "the project's own rule was dropped"
    assert ".env" in merged, "the harness rules were not merged"
    rules = {ln.strip() for ln in merged.splitlines()}
    assert not any(rule in rules for rule in deploy.GENERATED_MIRROR_IGNORES)


def test_ensure_mirrors_runs_the_generator_and_reports_its_code(monkeypatch) -> None:
    seen = []

    def fake_main(argv):
        seen.append(argv)
        return 0

    monkeypatch.setattr(deploy.generate_harness, "main", fake_main)

    assert _REAL_ENSURE_MIRRORS() == 0
    assert seen == [["--harness", "all"]]


def test_ensure_mirrors_refuses_a_failed_generation(monkeypatch, capsys) -> None:
    monkeypatch.setattr(deploy.generate_harness, "main", lambda argv: 4)

    assert _REAL_ENSURE_MIRRORS() == 4
    assert "refusing to deploy a partial harness" in capsys.readouterr().out


def test_a_deploy_stops_when_the_mirrors_cannot_be_generated(
    tmp_path: Path, monkeypatch
) -> None:
    """Shipping an empty mirror tree is worse than refusing: the engines load nothing."""
    proj = tmp_path / "aborted"
    proj.mkdir()
    monkeypatch.setattr(deploy, "_ensure_mirrors", lambda: 1)

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 1
    assert not (proj / ".gitignore").exists(), "a refused deploy still wrote files"


def test_a_dry_run_never_generates(tmp_path: Path, monkeypatch) -> None:
    proj = tmp_path / "dry"
    proj.mkdir()
    called = []
    monkeypatch.setattr(deploy, "_ensure_mirrors", lambda: called.append(1) or 0)

    assert deploy.deploy(str(proj), dry_run=True, assume_yes=True) == 0
    assert called == [], "a dry run wrote to the repository"


def test_gitignore_merge_matches_the_files_line_endings(tmp_path: Path) -> None:
    """A CRLF file keeps CRLF in the appended block, so git does not see the whole file change."""
    proj = tmp_path / "crlf"
    proj.mkdir()
    (proj / ".gitignore").write_bytes(b"project-rule/\r\n")

    status = deploy._merge_list_file(
        ROOT / ".gitignore", proj / ".gitignore", dry_run=False, base=proj
    )

    assert "[MRG]" in status
    data = (proj / ".gitignore").read_bytes()
    appended = data[len(b"project-rule/\r\n") :]
    assert b"\r\n" in appended, "appended lines did not use the file's CRLF ending"
    assert b"\n" in appended


def test_gitignore_merge_ignores_comment_only_differences(tmp_path: Path) -> None:
    """Comments are documentation, not rules: a differently-dashed comment must not be re-appended.

    The project's copy of a harness comment used an em dash where the harness file uses a plain
    hyphen. Treating that as a missing rule made the merge append two comment lines - visible in a
    dry-run against a real target as "would append 2 missing harness rule(s)" - for no behavioural
    change at all.
    """
    proj = tmp_path / "comments"
    proj.mkdir()
    source = ROOT / ".gitignore"
    rules = [
        ln
        for ln in source.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    # every real rule is present, but the comments are the project's own wording
    _write(
        proj / ".gitignore",
        "# Reference repos — upstream projects, my own dash\n"
        + "\n".join(rules)
        + "\n",
    )

    status = deploy._merge_list_file(
        source, proj / ".gitignore", dry_run=False, base=proj
    )

    assert "[SKIP]" in status, status
    assert "added by the Solo-Code Harness deploy" not in (
        proj / ".gitignore"
    ).read_text(encoding="utf-8")


def test_gitignore_merge_still_appends_missing_rules(tmp_path: Path) -> None:
    """The comment rule must not swallow real rules: a missing rule is still appended."""
    proj = tmp_path / "missing-rule"
    proj.mkdir()
    _write(proj / ".gitignore", "only-this-rule/\n")

    status = deploy._merge_list_file(
        ROOT / ".gitignore", proj / ".gitignore", dry_run=False, base=proj
    )

    assert "[MRG]" in status
    merged = (proj / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in merged
    assert "only-this-rule/" in merged
    # no comment lines were appended, only the marker plus rules
    added = merged.split("added by the Solo-Code Harness deploy", 1)[1]
    assert not [ln for ln in added.splitlines() if ln.strip().startswith("#")], added


# --- structured root files a project owns are never replaced ---------------------------------


def test_project_owned_root_files_are_kept(tmp_path: Path) -> None:
    """A target's own pyproject.toml, Makefile, .ruff.toml, pre-commit config and ESLint config stay.

    Measured on a real upgrade: the deploy replaced them and the target lost its pytest testpaths and
    pythonpath (its own tests stopped being collected), a ruff exclusion and a pre-commit exclude.
    TOML, YAML, JS and Make cannot be merged line-wise the way .gitignore can, so they are kept and
    reported instead of overwritten.
    """
    proj = tmp_path / "owns-config"
    proj.mkdir()
    own = {
        "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["my_tests"]\n',
        "Makefile": "mine:\n\techo mine\n",
        ".ruff.toml": 'extend-exclude = ["my_dir"]\n',
        ".pre-commit-config.yaml": "repos: []\n",
        "eslint.config.mjs": "export default [];\n",
    }
    for name, body in own.items():
        _write(proj / name, body)

    rc = deploy.deploy(str(proj), dry_run=False, assume_yes=True)
    assert rc == 0

    for name, body in own.items():
        assert (proj / name).read_text(encoding="utf-8") == body, f"{name} was replaced"


def test_project_owned_root_files_are_written_when_absent(tmp_path: Path) -> None:
    """A fresh target still receives them, so a new project is not left half-configured."""
    proj = tmp_path / "fresh-config"
    proj.mkdir()

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0

    for name in (
        "pyproject.toml",
        ".ruff.toml",
        ".pre-commit-config.yaml",
        "Makefile",
        "eslint.config.mjs",
    ):
        assert (proj / name).is_file(), f"{name} missing on a fresh target"
    assert (proj / ".kilo" / "state").is_dir(), ".kilo/state missing on a fresh target"


def test_write_if_absent_reports_new_skip_and_keep(tmp_path: Path) -> None:
    src = ROOT / "Makefile"
    target = tmp_path / "statuses"
    target.mkdir()

    assert "[NEW]" in deploy._write_if_absent(
        src, target / "Makefile", dry_run=False, base=target
    )
    assert "[SKIP]" in deploy._write_if_absent(
        src, target / "Makefile", dry_run=False, base=target
    )

    _write(target / "Makefile", "different:\n\ttrue\n")
    status = deploy._write_if_absent(
        src, target / "Makefile", dry_run=False, base=target
    )
    assert "[KEEP]" in status, status
    assert (target / "Makefile").read_text(encoding="utf-8") == "different:\n\ttrue\n"


def test_write_if_absent_does_nothing_on_dry_run(tmp_path: Path) -> None:
    target = tmp_path / "dry"
    target.mkdir()
    status = deploy._write_if_absent(
        ROOT / "Makefile", target / "Makefile", dry_run=True, base=target
    )
    assert "[DRY]" in status
    assert not (target / "Makefile").exists()


def test_root_file_sets_are_disjoint_and_inside_the_manifest() -> None:
    """Guard the two policies: .gitignore is merged, structured files are kept, and both are shipped."""
    assert not (deploy.MERGE_ROOT_FILES & deploy.PROJECT_OWNED_ROOT_FILES)
    assert deploy.PROJECT_OWNED_ROOT_FILES.issubset(set(deploy.ROOT_FILES))
    assert deploy.MERGE_ROOT_FILES.issubset(set(deploy.ROOT_FILES))


# --- root docs are replaced, but the operator is told ------------------------------------------


def test_deploy_notices_root_docs_it_replaced(tmp_path: Path, capsys) -> None:
    """A rulebook must stay current, so it is replaced - but a project's additions are reported.

    AGENTS.md, CLAUDE.md and .env.template are not merged like .gitignore: a stale rulebook teaches
    the wrong rules. Replacing them silently, though, is how a project's own section disappears
    without anyone noticing until much later.
    """
    proj = tmp_path / "own-docs"
    proj.mkdir()
    _write(proj / "AGENTS.md", "# my rules\n\n## A section only this project has\n")
    _write(proj / ".env.template", "MY_OWN_KEY=\n")

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0

    out = capsys.readouterr().out
    assert "replaced root files" in out
    assert "AGENTS.md" in out
    assert ".env.template" in out
    assert (proj / "AGENTS.md").read_text(encoding="utf-8") == (
        ROOT / "AGENTS.md"
    ).read_text(encoding="utf-8"), (
        "the rulebook must be current, not the project's old copy"
    )


def test_deploy_stays_quiet_when_root_docs_were_absent(tmp_path: Path, capsys) -> None:
    """A fresh target had nothing to lose, so no notice is printed."""
    proj = tmp_path / "fresh-docs"
    proj.mkdir()

    assert deploy.deploy(str(proj), dry_run=False, assume_yes=True) == 0

    out = capsys.readouterr().out
    assert "replaced root files" not in out


# ─── harness content fingerprint ────────────────────────────────────────────


def test_harness_content_fingerprint_ignores_crlf_and_bom(tmp_path):
    """The same logical content must hash alike whether LF or CRLF plus a BOM."""
    lf = tmp_path / "lf"
    crlf = tmp_path / "crlf"
    (lf / "tools").mkdir(parents=True)
    (crlf / "tools").mkdir(parents=True)
    (lf / "tools" / "a.py").write_bytes(b"line one\nline two\n")
    (crlf / "tools" / "a.py").write_bytes(b"\xef\xbb\xbfline one\r\nline two\r\n")

    assert deploy.harness_content_fingerprint(
        ["tools/a.py"], lf
    ) == deploy.harness_content_fingerprint(["tools/a.py"], crlf)


def test_harness_content_fingerprint_changes_with_one_byte(tmp_path):
    """A single changed byte must change the digest."""
    (tmp_path / "tools").mkdir(parents=True)
    target = tmp_path / "tools" / "a.py"
    target.write_bytes(b"x = 1\n")
    before = deploy.harness_content_fingerprint(["tools/a.py"], tmp_path)

    target.write_bytes(b"x = 2\n")
    after = deploy.harness_content_fingerprint(["tools/a.py"], tmp_path)

    assert before != after


def test_harness_content_fingerprint_rejects_a_missing_path(tmp_path):
    """A declared path that does not exist must raise, never be skipped."""
    try:
        deploy.harness_content_fingerprint(["tools/missing.py"], tmp_path)
    except RuntimeError as exc:
        assert "tools/missing.py" in str(exc)
    else:
        raise AssertionError("a missing declared path must raise RuntimeError")


def test_root_lock_records_a_content_fingerprint(tmp_path):
    """Every generated lock carries the digest of the files it declares."""
    deploy._generate_harness_lock(tmp_path, root_mode=True)

    text = (tmp_path / ".harness.lock").read_text(encoding="utf-8")
    assert 'content_fingerprint = "sha256:' in text


# ─── shared .harness.lock parser ────────────────────────────────────────────


def test_lock_shared_paths_keeps_a_comma_inside_a_quoted_path():
    """A comma inside a quoted path is literal, not a separator."""
    from tools.harness_fingerprint import lock_shared_paths

    text = '[shared_files]\npaths = [\n    "tools/a,b.py",\n]\n'

    assert lock_shared_paths(text) == ["tools/a,b.py"]


def test_lock_shared_paths_keeps_a_bracket_inside_a_quoted_path():
    """The list ends at the matching bracket, not the first one inside quotes."""
    from tools.harness_fingerprint import lock_shared_paths

    text = '[shared_files]\npaths = [\n    "tools/a]b.py",\n    "tools/c.py",\n]\n'

    assert lock_shared_paths(text) == ["tools/a]b.py", "tools/c.py"]


def test_lock_shared_paths_ignores_a_commented_out_block():
    """A commented-out ``paths = [`` ahead of the real one must not win."""
    from tools.harness_fingerprint import lock_shared_paths

    text = (
        "[shared_files]\n"
        "# paths = [\n"
        '#     "old.py",\n'
        "# ]\n"
        "paths = [\n"
        '    "real.py",\n'
        "]\n"
    )

    assert lock_shared_paths(text) == ["real.py"]


def test_lock_shared_paths_accepts_the_generator_trailing_comma():
    """deploy writes a trailing comma; the parser must accept its own writer."""
    from tools.harness_fingerprint import lock_shared_paths

    text = '[shared_files]\npaths = [\n    "tools/a.py",\n    "tools/b.py",\n]\n'

    assert lock_shared_paths(text) == ["tools/a.py", "tools/b.py"]


def test_lock_shared_paths_reports_a_duplicated_section_as_ambiguous():
    """Two [shared_files] sections cannot both be authoritative."""
    from tools.harness_fingerprint import lock_shared_paths

    text = '[shared_files]\npaths = ["a.py"]\n[shared_files]\npaths = ["b.py"]\n'

    assert lock_shared_paths(text) is None


def test_the_three_tools_share_one_fingerprint_implementation():
    """The digest and the lock parser exist once, not once per tool."""
    from tools import failure_ledger, garden, harness_fingerprint

    assert deploy.harness_content_fingerprint is harness_fingerprint.content_fingerprint
    assert garden.content_fingerprint is harness_fingerprint.content_fingerprint
    assert (
        failure_ledger.optional_fingerprint is harness_fingerprint.optional_fingerprint
    )
    assert failure_ledger.lock_value is harness_fingerprint.lock_value
    assert failure_ledger.lock_shared_paths is harness_fingerprint.lock_shared_paths


# ─── a target declares exactly what it shipped ──────────────────────────────


def test_non_copilot_target_deploy_declares_only_shipped_files(tmp_path, capsys):
    """A kilo deploy must not declare files only the copilot engine generates.

    ``_shared_harness_paths`` declares .github/agents/*.agent.md whenever
    .github is deployed, but those files are produced only for copilot/all.
    The fingerprint enforces existence, so an unfiltered declaration aborted a
    kilo deploy after the copy had already happened, leaving a half-deployed
    target with no lock.
    """
    from tools.harness_fingerprint import lock_shared_paths, lock_value

    target = tmp_path / "target"
    target.mkdir()

    assert deploy.deploy(str(target), engine="kilo", assume_yes=True) == 0
    capsys.readouterr()

    lock_path = target / ".harness.lock"
    assert lock_path.is_file(), "a successful deploy must write .harness.lock"
    text = lock_path.read_text(encoding="utf-8")

    declared = lock_shared_paths(text)
    assert declared is not None, "deploy wrote a lock its own reader rejects"
    assert declared, "a kilo deploy ships shared files, so none must be declared"
    assert lock_value(text, "harness", "mode") == "target"
    for path in declared:
        assert (target / path).is_file(), f"declared path was not shipped: {path}"
    assert not any(p.startswith(".github/agents/") for p in declared), (
        "kilo deploy declared copilot-generated agent files"
    )
    assert declared == sorted(declared)
    assert lock_value(text, "harness", "content_fingerprint") == (
        deploy.harness_content_fingerprint(declared, target)
    )


def test_empty_shared_set_round_trips_and_hashes_the_empty_input(tmp_path):
    """A lock with an empty shared set must parse as [] and verify as empty."""
    from tools.harness_fingerprint import lock_shared_paths, lock_value

    deploy._generate_harness_lock(tmp_path, dry_run=False, dirs=[])
    text = (tmp_path / ".harness.lock").read_text(encoding="utf-8")

    assert lock_shared_paths(text) == []
    assert lock_value(text, "harness", "content_fingerprint") == (
        deploy.harness_content_fingerprint([], tmp_path)
    )


def test_root_lock_generation_raises_when_a_declared_path_is_missing(
    tmp_path, monkeypatch
):
    """Root mode stays strict: a declared-but-absent path must raise."""
    monkeypatch.setattr(
        deploy, "_root_shared_paths", lambda root=None: ["tools/missing.py"]
    )
    try:
        deploy._generate_harness_lock(tmp_path, root_mode=True)
    except RuntimeError as exc:
        assert "tools/missing.py" in str(exc)
    else:
        raise AssertionError("root mode must raise on a missing declared path")
    assert not (tmp_path / ".harness.lock").exists()


def test_retired_engine_dir_is_removed_from_a_target(tmp_path):
    """A target deployed before the removal must not keep the dead engine."""
    stale = tmp_path / ".claude" / "agents" / "x.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("x\n", encoding="utf-8")

    removed = deploy._cleanup_stale_files(tmp_path, [], dry_run=False)

    assert removed == 1
    assert not (tmp_path / ".claude").exists()


def test_retired_engine_dir_is_only_reported_in_a_dry_run(tmp_path, capsys):
    stale = tmp_path / ".claude" / "hooks" / "g.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("x\n", encoding="utf-8")

    removed = deploy._cleanup_stale_files(tmp_path, [], dry_run=True)

    assert removed == 1
    assert stale.exists(), "dry run must not delete"
    assert "Would remove" in capsys.readouterr().out


def test_retired_gitignore_rule_is_removed_at_a_target(tmp_path):
    """A project that received the old rule must stop ignoring the skills it got."""
    src = tmp_path / "src"
    src.mkdir()
    (src / ".gitignore").write_text(".env\n", encoding="utf-8")
    base = tmp_path / "target"
    base.mkdir()
    (base / ".gitignore").write_text(
        "*.log\n/.agents/skills/\n.env\n", encoding="utf-8"
    )

    deploy._merge_list_file(src / ".gitignore", base / ".gitignore", False, base)

    text = (base / ".gitignore").read_text(encoding="utf-8")
    assert "/.agents/skills/" not in text
    assert "*.log" in text, "project rules must survive"


# ─── project-owned subtrees ──────────────────────────────────────────────────


def test_a_project_added_skill_survives_cleanup(tmp_path):
    """A custom skill is the project's: the harness never shipped that directory."""
    proj = tmp_path / "proj"
    _write(proj / ".kilo" / "skill" / "custom" / "SKILL.md", "mine\n")

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    assert (proj / ".kilo" / "skill" / "custom" / "SKILL.md").exists()
    assert removed == 0


def test_project_notes_in_the_memory_subtree_survive_cleanup(tmp_path):
    proj = tmp_path / "proj"
    _write(proj / ".kilo" / "memory" / "vault-notes.md", "mine\n")

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    assert (proj / ".kilo" / "memory" / "vault-notes.md").exists()
    assert removed == 0


def test_a_stale_file_in_a_shipped_directory_is_removed(tmp_path):
    """A directory the harness still ships in: leftovers there are stale."""
    proj = tmp_path / "proj"
    _write(proj / ".kilo" / "agents" / "removed-agent.md", "old\n")

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    assert not (proj / ".kilo" / "agents" / "removed-agent.md").exists()
    assert removed == 1


def test_a_retired_exclusive_file_is_removed(tmp_path, monkeypatch):
    """An explicitly retired path is cleaned even with no shipped sibling."""
    monkeypatch.setattr(
        deploy, "RETIRED_EXCLUSIVE_FILES", frozenset({".kilo/skill/retired/SKILL.md"})
    )
    proj = tmp_path / "proj"
    _write(proj / ".kilo" / "skill" / "retired" / "SKILL.md", "old\n")

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    assert not (proj / ".kilo" / "skill" / "retired" / "SKILL.md").exists()
    assert removed == 1


def test_copy_tree_does_not_overwrite_a_project_owned_file(tmp_path):
    src = tmp_path / "src" / ".gemini" / "antigravity" / "handoff"
    _write(src / "README.md", "harness template\n")
    dst = tmp_path / "dst" / ".gemini" / "antigravity" / "handoff"
    _write(dst / "README.md", "project notes\n")

    deploy.copy_tree(tmp_path / "src", tmp_path / "dst", dry_run=False)

    assert (dst / "README.md").read_text(encoding="utf-8") == "project notes\n"


def test_copy_tree_still_seeds_an_absent_project_owned_template(tmp_path):
    src = tmp_path / "src" / ".gemini" / "antigravity" / "handoff"
    _write(src / "README.md", "harness template\n")
    dst = tmp_path / "dst"

    new, _updated, _skipped = deploy.copy_tree(tmp_path / "src", dst, dry_run=False)

    assert (dst / ".gemini" / "antigravity" / "handoff" / "README.md").exists()
    assert new == 1


def test_a_project_plan_in_a_shipped_directory_survives_cleanup(tmp_path):
    """`.kilo/plans/` ships files, so only the subtree rule saves the project's own plan."""
    proj = tmp_path / "proj"
    _write(proj / ".kilo" / "plans" / "my-plan.md", "mine\n")

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=False)

    assert (proj / ".kilo" / "plans" / "my-plan.md").exists()
    assert removed == 0


# ─── --audit-only ───────────────────────────────────────────────────────────


def _audit_fixture(tmp_path, monkeypatch):
    """A one-file harness root and a target that matches it byte for byte."""
    root = tmp_path / "harness"
    _write(root / ".kilo" / "agents" / "a.md", "harness\n")
    _write(root / ".gitignore", "# harness rules\n")
    monkeypatch.setattr(deploy, "ROOT", root)
    target = tmp_path / "target"
    _write(target / ".kilo" / "agents" / "a.md", "harness\n")
    _write(target / ".gitignore", "# project rules\n")
    return root, target


def _write_lock(target: Path, declared: list[str], mode: str = "target") -> None:
    fingerprint = deploy.harness_content_fingerprint(declared, target)
    paths = "".join(f'    "{p}",\n' for p in declared)
    _write(
        target / ".harness.lock",
        "[harness]\n"
        f'mode = "{mode}"\n'
        f'content_fingerprint = "{fingerprint}"\n'
        "\n[shared_files]\n"
        "paths = [\n" + paths + "]\n",
    )


@pytest.mark.parametrize(
    ("case", "expected_rc", "expected_out"),
    [
        pytest.param("matching", 0, "[OK]", id="passes-a-matching-target"),
        pytest.param("diverged", 1, "DIVERGED", id="reports-a-diverged-file"),
        pytest.param("missing", 1, "MISSING", id="reports-a-missing-file"),
        pytest.param("retired", 1, "RETIRED", id="reports-a-retired-file"),
        pytest.param(
            "missing-gitignore-rule",
            1,
            "MISSING_RULES",
            id="reports-a-missing-gitignore-rule",
        ),
        pytest.param(
            "stale-lock-fingerprint",
            1,
            "LOCK_DRIFT",
            id="reports-a-stale-lock-fingerprint",
        ),
    ],
)
def test_audit_target(tmp_path, monkeypatch, capsys, case, expected_rc, expected_out):
    root, target = _audit_fixture(tmp_path, monkeypatch)
    _write_lock(target, [".kilo/agents/a.md"])
    stale = target / ".kilo" / "agents" / "removed.md"
    if case == "diverged":
        _write(target / ".kilo" / "agents" / "a.md", "edited\n")
    elif case == "missing":
        (target / ".kilo" / "agents" / "a.md").unlink()
    elif case == "retired":
        _write(stale, "old\n")
    elif case == "missing-gitignore-rule":
        _write(root / ".gitignore", ".env\n")
    elif case == "stale-lock-fingerprint":
        lock = target / ".harness.lock"
        recorded = deploy.harness_content_fingerprint([".kilo/agents/a.md"], target)
        _write(
            lock,
            lock.read_text(encoding="utf-8").replace(recorded, "sha256:" + "0" * 64),
        )

    assert deploy.audit_target(target, deploy.DIRS_ALL) == expected_rc
    out = capsys.readouterr().out
    assert expected_out in out
    if case == "retired":
        assert "removed.md" in out
        assert stale.exists(), "audit must not delete"


def test_audit_reports_a_missing_lock(tmp_path):
    target = tmp_path / "target"
    target.mkdir()

    assert deploy.audit_target(target, deploy.DIRS_ALL) == 1


def test_audit_preserves_a_project_owned_root_file(tmp_path, monkeypatch, capsys):
    root, target = _audit_fixture(tmp_path, monkeypatch)
    _write(root / "pyproject.toml", '[project]\nname = "harness"\n')
    _write(target / "pyproject.toml", '[project]\nname = "theirs"\n')
    _write_lock(target, [".kilo/agents/a.md", "pyproject.toml"])

    assert deploy.audit_target(target, deploy.DIRS_ALL) == 0
    assert "project-owned path(s) preserved" in capsys.readouterr().out


def test_audit_ignores_retired_leftovers_in_a_source_checkout(
    tmp_path, monkeypatch, capsys
):
    """Cleanup never runs against the source checkout, so leftovers there are not drift."""
    _root, target = _audit_fixture(tmp_path, monkeypatch)
    _write_lock(target, [".kilo/agents/a.md"], mode="root")
    _write(target / ".claude" / "settings.local.json", "{}\n")

    assert deploy.audit_target(target, deploy.DIRS_ALL) == 0
    assert "[RETIRED]" not in capsys.readouterr().out


def test_the_shipped_delegates_can_import_their_engine():
    """A target must be able to run what it was shipped.

    `opencode_engine.py` and `validate_schemas.py` used to be `EXCLUDE_FILES`, so a
    normal deploy shipped delegates that could not import their own engine. Measured on
    a real target: `_load_sibling('opencode_engine')` raised ModuleNotFoundError while
    `--help` still worked, because argparse exits before the lazy load.
    """
    for name in ("opencode_engine.py", "validate_schemas.py"):
        assert deploy.should_copy(deploy.ROOT / "tools" / name), (
            f"{name} must ship: shipped files import it, and a target cannot run without it"
        )


def test_every_module_a_shipped_file_imports_is_also_shipped():
    """Closing one hole is not enough: the whole shipped import closure must be present."""
    import ast

    shipped = set(deploy.ROOT_FILES)
    for directory in deploy.DIRS_ALL:
        source = deploy.ROOT / directory
        if source.is_dir():
            for item in source.rglob("*.py"):
                if deploy.should_copy(item):
                    shipped.add(item.relative_to(deploy.ROOT).as_posix())

    stems = {Path(path).stem for path in shipped if path.endswith(".py")}
    missing: list[str] = []
    for rel in sorted(shipped):
        if not rel.endswith(".py"):
            continue
        tree = ast.parse(
            (deploy.ROOT / rel).read_text(encoding="utf-8", errors="replace")
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name.split(".", 1)[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module.split(".", 1)[0]]
            else:
                continue
            for name in names:
                local = (deploy.ROOT / "tools" / f"{name}.py").exists()
                if local and name not in stems:
                    missing.append(f"{rel}:{node.lineno}: {name}")

    assert missing == [], f"shipped files import modules that do not ship: {missing}"


# ─── legacy leftovers, memory templates, copy helpers ───────────────────────


def test_legacy_leftovers_names_spec_and_docs(tmp_path):
    target = tmp_path / "target"
    _write(target / "SPEC.md", "# Solo-Code-Harness - Specification\n")
    for name in sorted(deploy.LEGACY_HARNESS_DOCS)[:4]:
        _write(target / "docs" / name, "old\n")

    leftovers = deploy._legacy_harness_leftovers(target)

    assert any("SPEC.md" in item for item in leftovers), leftovers
    docs = [item for item in leftovers if item.startswith("docs/")]
    assert docs and "and 1 more" in docs[0], leftovers


def test_legacy_leftovers_ignores_project_spec_and_docs(tmp_path):
    target = tmp_path / "target"
    _write(target / "SPEC.md", "# Acme Platform - Specification v1\n")
    _write(target / "docs" / "architecture.md", "# Architecture\n")

    assert deploy._legacy_harness_leftovers(target) == []


def test_legacy_leftovers_unreadable_spec_is_ignored(tmp_path, monkeypatch):
    target = tmp_path / "target"
    spec = target / "SPEC.md"
    _write(spec, "# Solo-Code-Harness\n")
    real_read_text = Path.read_text

    def _deny(self, *args, **kwargs):
        if self == spec:
            raise OSError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _deny)

    assert deploy._legacy_harness_leftovers(target) == []


def test_write_blank_memory_templates_skips_undeployed_engine(tmp_path):
    written = deploy._write_blank_memory_templates(
        tmp_path, [".agents/skills"], dry_run=False
    )

    assert written == 0
    assert not (tmp_path / ".kilo" / "memory").exists()


def test_shared_harness_paths_skips_dirs_outside_shared_or_absent(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(deploy, "ROOT", tmp_path)

    assert deploy._shared_harness_paths(["not-shared", ".github"]) == []


def test_root_shared_paths_raises_when_git_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(
        deploy.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 128, "", "fatal"),
    )

    try:
        deploy._root_shared_paths(tmp_path)
    except RuntimeError as exc:
        assert "git ls-files failed" in str(exc)
    else:
        raise AssertionError("git failure must raise RuntimeError")


def test_should_copy_skips_handoff_plan_and_report_files(tmp_path):
    plan = tmp_path / "inbox" / "task-plan.md"
    report = tmp_path / "outbox" / "task-report.md"
    readme = tmp_path / "inbox" / "README.md"
    notes = tmp_path / "outbox" / "notes.md"
    for path in (plan, report, readme, notes):
        _write(path, "x\n")

    assert not deploy.should_copy(plan)
    assert not deploy.should_copy(report)
    assert deploy.should_copy(readme)
    assert deploy.should_copy(notes)


def test_merge_list_file_copies_non_gitignore_when_absent(tmp_path):
    src = tmp_path / "src.txt"
    _write(src, "hello\n")
    dst = tmp_path / "target" / "copy.txt"

    status = deploy._merge_list_file(src, dst, dry_run=False, base=tmp_path / "target")

    assert "[NEW]" in status
    assert dst.read_text(encoding="utf-8") == "hello\n"


def test_write_if_absent_reports_keep_on_read_error(tmp_path, monkeypatch):
    src = tmp_path / "src.txt"
    _write(src, "harness\n")
    target = tmp_path / "target"
    dst = target / "copy.txt"
    _write(dst, "project\n")
    real_read_bytes = Path.read_bytes

    def _deny(self):
        if self == dst:
            raise OSError("denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _deny)

    status = deploy._write_if_absent(src, dst, dry_run=False, base=target)

    assert "[KEEP]" in status, status


def test_copy_tree_missing_source_reports_skipped(tmp_path):
    new, updated, skipped = deploy.copy_tree(
        tmp_path / "missing", tmp_path / "dst", dry_run=False
    )

    assert (new, updated) == (0, 0)
    assert len(skipped) == 1
    assert "not found" in skipped[0]


def test_copy_root_files_reports_missing_sources(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(deploy, "ROOT", tmp_path / "empty")

    new, updated, skipped = deploy._copy_root_files(tmp_path / "target", dry_run=True)

    assert (new, updated) == (0, 0)
    assert skipped == len(deploy.ROOT_FILES)
    assert "[SKIP]" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("behavior", "expected", "needle"),
    [
        pytest.param("dry", True, "[DRY]", id="dry-run"),
        pytest.param("ok", True, "[GIT] OK", id="success"),
        pytest.param("fail", False, "FAILED (exit 2)", id="failure"),
        pytest.param("timeout", False, "FAILED (timeout", id="timeout"),
    ],
)
def test_run_command_outcomes(
    tmp_path, monkeypatch, capsys, behavior, expected, needle
):
    if behavior == "dry":

        def _boom(*_args, **_kwargs):
            raise AssertionError("dry run must not spawn")

        monkeypatch.setattr(deploy.subprocess, "run", _boom)
        dry_run = True
    elif behavior == "ok":
        monkeypatch.setattr(
            deploy.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(
                [], 0, "line one\nline two\n", ""
            ),
        )
        dry_run = False
    elif behavior == "fail":
        monkeypatch.setattr(
            deploy.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(
                [], 2, "", "err one\nerr two\n"
            ),
        )
        dry_run = False
    else:

        def _timeout(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(["git"], 1800)

        monkeypatch.setattr(deploy.subprocess, "run", _timeout)
        dry_run = False

    ok = deploy._run_command(["git", "status"], tmp_path, "GIT", dry_run)

    assert ok is expected
    assert needle in capsys.readouterr().out


# ─── scaffold / deploy modes on a small fake source tree ────────────────────


@pytest.fixture
def fake_harness_root(tmp_path, monkeypatch):
    root = tmp_path / "harness"
    _write(root / "AGENTS.md", "# agents\n")
    _write(root / ".env.template", "KEY=\n")
    _write(root / "pyproject.toml", 'fallback-version = "9.9.9"\n')
    _write(root / ".kilo" / "agents" / "a.md", "body\n")
    _write(root / ".solocode" / "executor-config.json", "{}\n")
    _write(root / ".solocode" / "executor-mode", "on\n")
    _write(root / "tools" / "x.py", "x = 1\n")
    _write(root / ".github" / "workflows" / "ci.yml", "name: ci\n")
    monkeypatch.setattr(deploy, "ROOT", root)
    return root


def test_scaffold_dry_run_writes_nothing(fake_harness_root, tmp_path, capsys):
    target = tmp_path / "new-project"

    rc = deploy.scaffold(str(target), engine="all", dry_run=True)

    assert rc == 0
    assert not target.exists()
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "Would generate: README.md" in out


def test_scaffold_live_creates_project(fake_harness_root, tmp_path, capsys):
    target = tmp_path / "new-project"

    rc = deploy.scaffold(str(target), engine="kilo", dry_run=False)

    assert rc == 0
    assert (target / "AGENTS.md").is_file()
    assert (target / ".kilo" / "memory" / "MEMORY.md").is_file()
    assert (target / ".kilo" / "state").is_dir()
    assert (target / ".solocode" / "executor-mode").is_file()
    assert (target / ".harness.lock").is_file()
    assert (target / "README.md").is_file()
    out = capsys.readouterr().out
    assert "Scaffolded:" in out
    assert "POST-SCAFFOLD SETUP" in out


def test_scaffold_survives_git_status_timeout(fake_harness_root, tmp_path, monkeypatch):
    real_run = deploy.subprocess.run

    def _run(cmd, *args, **kwargs):
        if cmd == ["git", "status", "--porcelain"]:
            raise subprocess.TimeoutExpired(cmd, 60)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(deploy.subprocess, "run", _run)

    target = tmp_path / "timeout-project"
    assert deploy.scaffold(str(target), engine="kilo") == 0
    assert (target / ".harness.lock").is_file()


def test_scaffold_rejects_a_file_target(tmp_path, capsys):
    target = tmp_path / "not-a-dir"
    _write(target, "x\n")

    rc = deploy.scaffold(str(target))

    assert rc == 1
    assert "not a directory" in capsys.readouterr().out


def test_scaffold_refuses_when_mirrors_fail(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(deploy, "_ensure_mirrors", lambda: 1)
    target = tmp_path / "new-project"

    rc = deploy.scaffold(str(target))

    assert rc == 1
    assert not target.exists()
    capsys.readouterr()


def test_deploy_rejects_missing_target(tmp_path, capsys):
    rc = deploy.deploy(str(tmp_path / "missing"))

    assert rc == 1
    assert "does not exist" in capsys.readouterr().out


def test_deploy_rejects_a_file_target(tmp_path, capsys):
    target = tmp_path / "afile"
    _write(target, "x\n")

    rc = deploy.deploy(str(target))

    assert rc == 1
    assert "not a directory" in capsys.readouterr().out


def test_deploy_prints_legacy_note_for_old_harness_docs(
    fake_harness_root, tmp_path, capsys
):
    target = tmp_path / "old-target"
    target.mkdir()
    _write(target / "SPEC.md", "# Solo-Code-Harness - Specification\n")

    rc = deploy.deploy(str(target), engine="kilo", assume_yes=True)

    assert rc == 0
    out = capsys.readouterr().out
    assert "from an earlier harness" in out
    assert "SPEC.md" in out


def test_deploy_governance_only_live_and_dry(tmp_path, monkeypatch, capsys):
    target = tmp_path / "governed"
    target.mkdir()

    rc = deploy.deploy(
        str(target), dry_run=False, assume_yes=True, profile="governance-only"
    )

    assert rc == 0
    for rel in deploy.GOVERNANCE_PROFILE_FILES:
        assert (target / rel).is_file(), rel
    lock = (target / ".harness.lock").read_text(encoding="utf-8")
    assert "governance-only" in lock
    out = capsys.readouterr().out
    assert "Deployed:" in out
    assert "hook_runner.py" in out

    dry = tmp_path / "governed-dry"
    dry.mkdir()
    monkeypatch.setattr(deploy, "_unsatisfied_local_hooks", lambda _shipped: [])
    rc = deploy.deploy(str(dry), dry_run=True, profile="governance-only")
    assert rc == 0
    assert not any(dry.iterdir())
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "would write" in out


def test_governance_only_reports_missing_sources(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        deploy, "GOVERNANCE_PROFILE_FILES", ("tools/does-not-exist.py",)
    )

    rc = deploy.deploy_governance_only(tmp_path, dry_run=True)

    assert rc == 1
    assert "[MISSING] tools/does-not-exist.py" in capsys.readouterr().out


def test_unsatisfied_local_hooks_returns_empty_without_config(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", tmp_path)

    assert deploy._unsatisfied_local_hooks(("tools/a.py",)) == []


# ─── cleanup branches ───────────────────────────────────────────────────────


def test_cleanup_dry_run_covers_shared_excluded_and_root_cases(tmp_path, capsys):
    proj = tmp_path / "proj"
    for rel in sorted(deploy.RETIRED_SHARED_FILES):
        _write(proj / rel, "old shared\n")
    _write(proj / ".kilo" / "MEMORY.md", "excluded by name\n")
    _write(proj / ".github" / "agents" / "x.agent.md", "generated\n")
    _write(proj / "opencode.ps1", "retired root\n")

    removed = deploy._cleanup_stale_files(proj, deploy.DIRS_ALL, dry_run=True)

    assert removed == len(deploy.RETIRED_SHARED_FILES) + 1
    for rel in deploy.RETIRED_SHARED_FILES:
        assert (proj / rel).exists()
    assert (proj / ".kilo" / "MEMORY.md").exists()
    assert (proj / ".github" / "agents" / "x.agent.md").exists()
    assert (proj / "opencode.ps1").exists()
    out = capsys.readouterr().out
    assert "Would remove:" in out
    assert "Would remove root file: opencode.ps1" in out


def test_cleanup_skips_generated_github_agents_dir(tmp_path):
    proj = tmp_path / "proj"
    _write(proj / ".github" / "agents" / "ghost.agent.md", "generated\n")

    removed = deploy._cleanup_stale_files(proj, [".github/agents"], dry_run=False)

    assert removed == 0
    assert (proj / ".github" / "agents" / "ghost.agent.md").exists()


# ─── git safety helpers ─────────────────────────────────────────────────────


@pytest.mark.parametrize("failure", ["oserror", "nonzero"])
def test_uncommitted_changes_returns_none_on_git_failure(
    tmp_path, monkeypatch, failure
):
    target = tmp_path / "repo"
    (target / ".git").mkdir(parents=True)
    if failure == "oserror":

        def _boom(*_args, **_kwargs):
            raise OSError("no git")

        monkeypatch.setattr(deploy.subprocess, "run", _boom)
    else:
        monkeypatch.setattr(
            deploy.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess([], 1, "", "fatal"),
        )

    assert deploy._uncommitted_changes(target) is None


def test_confirm_unsafe_deploy_reports_many_dirty_files(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        deploy, "_uncommitted_changes", lambda _target: [f" M f{i}" for i in range(11)]
    )

    assert deploy._confirm_unsafe_deploy(tmp_path, assume_yes=True) is True

    out = capsys.readouterr().out
    assert "and 1 more" in out
    assert "Proceeding anyway (--yes)" in out


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        pytest.param("yes", True, id="confirms-yes"),
        pytest.param("n", False, id="declines-no"),
        pytest.param("traceback", False, id="cancels-on-eof"),
        pytest.param("interrupt", False, id="cancels-on-interrupt"),
    ],
)
def test_ask_yes_no_tty_answers(monkeypatch, capsys, answer, expected):
    from types import SimpleNamespace

    monkeypatch.setattr(deploy.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def _input(_prompt):
        if answer == "traceback":
            raise EOFError
        if answer == "interrupt":
            raise KeyboardInterrupt
        return answer

    monkeypatch.setattr("builtins.input", _input)

    assert deploy._ask_yes_no("Proceed?") is expected
    if expected is False and answer in ("traceback", "interrupt"):
        assert "Cancelled" in capsys.readouterr().out


# ─── audit-only branches ────────────────────────────────────────────────────


def test_audit_reports_an_empty_shared_file_list(tmp_path, capsys):
    target = tmp_path / "target"
    _write(
        target / ".harness.lock",
        "[harness]\n"
        'mode = "target"\n'
        'content_fingerprint = "sha256:0"\n'
        "\n"
        "[shared_files]\n"
        "paths = []\n",
    )

    assert deploy.audit_target(target, deploy.DIRS_ALL) == 1
    out = capsys.readouterr().out
    assert "LOCK_DRIFT" in out
    assert "declares no harness file" in out


def test_audit_skips_declared_paths_absent_from_the_harness_root(tmp_path, monkeypatch):
    _root, target = _audit_fixture(tmp_path, monkeypatch)
    _write(target / ".kilo" / "custom" / "extra.md", "target only\n")
    _write_lock(target, [".kilo/agents/a.md", ".kilo/custom/extra.md"])

    assert deploy.audit_target(target, deploy.DIRS_ALL) == 0


def test_audit_marks_a_file_diverged_on_read_error(tmp_path, monkeypatch, capsys):
    _root, target = _audit_fixture(tmp_path, monkeypatch)
    _write_lock(target, [".kilo/agents/a.md"])

    def _boom(_path):
        raise OSError("denied")

    monkeypatch.setattr(deploy, "canonical_bytes", _boom)

    assert deploy.audit_target(target, deploy.DIRS_ALL) == 1
    assert "DIVERGED" in capsys.readouterr().out


def test_audit_reports_a_retired_gitignore_rule(tmp_path, monkeypatch, capsys):
    _root, target = _audit_fixture(tmp_path, monkeypatch)
    _write_lock(target, [".kilo/agents/a.md"])
    _write(target / ".gitignore", "/.agents/skills/\n")

    assert deploy.audit_target(target, deploy.DIRS_ALL) == 1
    out = capsys.readouterr().out
    assert "RETIRED" in out
    assert ".gitignore rule: /.agents/skills/" in out


# ─── interactive mode and CLI dispatch ──────────────────────────────────────


def _scripted_inputs(answers):
    remaining = list(answers)

    def _input(_prompt=""):
        if not remaining:
            raise AssertionError("input() called more times than expected")
        return remaining.pop(0)

    return _input


@pytest.mark.parametrize(
    ("mode", "answers", "expected_mode"),
    [
        pytest.param(
            "scaffold",
            ["nope", "scaffold", "", "target", "bogus", "all", "y", "My Proj", "Desc"],
            "scaffold",
            id="scaffold-validates-and-collects-options",
        ),
        pytest.param(
            "deploy",
            ["wait", "deploy", "target", "", "n"],
            "deploy",
            id="deploy-defaults-engine-and-non-dry",
        ),
    ],
)
def test_interactive_dialog(monkeypatch, mode, answers, expected_mode):
    import builtins

    calls: dict = {}

    def _scaffold(target, **kwargs):
        calls["scaffold"] = (target, kwargs)
        return 0

    def _deploy(target, **kwargs):
        calls["deploy"] = (target, kwargs)
        return 0

    monkeypatch.setattr(deploy, "scaffold", _scaffold)
    monkeypatch.setattr(deploy, "deploy", _deploy)
    monkeypatch.setattr(builtins, "input", _scripted_inputs(answers))

    assert deploy.interactive() == 0
    assert expected_mode in calls
    if expected_mode == "scaffold":
        target, kwargs = calls["scaffold"]
        assert target == "target"
        assert kwargs == {
            "engine": "all",
            "dry_run": True,
            "project_name": "My Proj",
            "description": "Desc",
        }
    else:
        target, kwargs = calls["deploy"]
        assert target == "target"
        assert kwargs == {"engine": "all", "dry_run": False}


def test_main_audit_only_requires_a_target(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["deploy.py", "--audit-only"])

    assert deploy.main() == 2
    assert "--audit-only needs a target path" in capsys.readouterr().out


def test_main_audit_only_calls_audit_target(tmp_path, monkeypatch, capsys):
    target = tmp_path / "target"
    target.mkdir()
    seen = {}
    monkeypatch.setattr(
        deploy,
        "audit_target",
        lambda path, dirs: seen.update(path=path, dirs=dirs) or 0,
    )
    monkeypatch.setattr(sys, "argv", ["deploy.py", "--audit-only", str(target)])

    assert deploy.main() == 0
    assert seen == {"path": target.resolve(), "dirs": deploy.DIRS_ALL}
    assert "audit" not in capsys.readouterr().out.lower()


def test_main_with_no_args_runs_interactive(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["deploy.py"])
    monkeypatch.setattr(deploy, "interactive", lambda: 7)

    assert deploy.main() == 7


@pytest.mark.parametrize(
    ("exists", "expected_call"),
    [
        pytest.param(True, "deploy", id="existing-target-deploys"),
        pytest.param(False, "scaffold", id="missing-target-scaffolds"),
    ],
)
def test_main_auto_detects_mode_from_target(
    tmp_path, monkeypatch, capsys, exists, expected_call
):
    target = tmp_path / "project"
    if exists:
        target.mkdir()
    calls: dict = {}

    def _deploy(value, **kwargs):
        calls["deploy"] = (value, kwargs)
        return 0

    def _scaffold(value, **kwargs):
        calls["scaffold"] = (value, kwargs)
        return 0

    monkeypatch.setattr(deploy, "deploy", _deploy)
    monkeypatch.setattr(deploy, "scaffold", _scaffold)
    monkeypatch.setattr(sys, "argv", ["deploy.py", str(target)])

    assert deploy.main() == 0
    assert expected_call in calls
    assert "[AUTO]" in capsys.readouterr().out


def test_main_rejects_profile_for_scaffold(tmp_path, monkeypatch, capsys):
    target = tmp_path / "project"
    target.mkdir()
    monkeypatch.setattr(
        sys,
        "argv",
        ["deploy.py", "scaffold", str(target), "--profile", "governance-only"],
    )

    assert deploy.main() == 2
    assert "--profile applies to deploy mode, not scaffold" in capsys.readouterr().out


def test_main_requires_target_when_only_mode_given(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["deploy.py", "deploy"])

    assert deploy.main() == 1
    assert "Target path is required" in capsys.readouterr().out


def test_main_passes_deploy_options_and_warns_on_extra_argument(
    tmp_path, monkeypatch, capsys
):
    target = tmp_path / "project"
    target.mkdir()
    calls: dict = {}

    def _deploy(value, **kwargs):
        calls["deploy"] = (value, kwargs)
        return 0

    monkeypatch.setattr(deploy, "deploy", _deploy)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "deploy.py",
            "deploy",
            str(target),
            "extra",
            "--engine",
            "kilo",
            "--dry-run",
            "--yes",
        ],
    )

    assert deploy.main() == 0
    assert calls["deploy"] == (
        str(target),
        {
            "engine": "kilo",
            "dry_run": True,
            "assume_yes": True,
            "profile": None,
        },
    )
    assert "Extra argument ignored: extra" in capsys.readouterr().out


def test_deploy_script_entrypoint_and_sys_path_guard(monkeypatch):
    import runpy

    monkeypatch.setattr(
        sys,
        "path",
        [entry for entry in sys.path if entry != str(deploy.ROOT)],
    )
    monkeypatch.setattr(sys, "argv", ["deploy.py", "--root-lock", "--dry-run"])

    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(deploy.__file__), run_name="__main__")

    assert exc.value.code == 0
    assert str(deploy.ROOT) in sys.path


def test_idempotent_copy_preserves_mtime_and_reports_skip(tmp_path: Path):
    import os
    import time

    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("identical\n", encoding="utf-8")
    dst.write_text("identical\n", encoding="utf-8")
    old_time = time.time() - 3600
    os.utime(dst, (old_time, old_time))
    before_mtime = dst.stat().st_mtime_ns

    status = deploy.copy_file(src, dst, dry_run=False, base=tmp_path)
    assert "[SKIP]" in status
    assert "unchanged" in status
    assert dst.stat().st_mtime_ns == before_mtime


def test_deploy_zipapp_lock_format_copilot_cleanup_and_upgrade_banner(
    tmp_path: Path, capsys
):
    assert "tools/decision_check.py" in deploy.GOVERNANCE_PROFILE_FILES
    assert ".copilot" in deploy.RETIRED_ARTIFACTS["exclusive_dirs"]

    zip_target = tmp_path / "zip_proj"
    zip_target.mkdir()
    assert deploy.deploy_zipapp(zip_target, dry_run=False) == 0
    lock_text = (zip_target / ".harness.lock").read_text(encoding="utf-8")
    assert "[harness]" in lock_text
    assert "[shared_files]" in lock_text
    assert deploy.lock_shared_paths(lock_text) == ["tools/solocode.pyz"]
    assert deploy.lock_value(lock_text, "harness", "mode") == "zipapp"

    # Full deploy upgrade banner + .copilot cleanup + decision-check init hint
    full_target = tmp_path / "full_proj"
    full_target.mkdir()
    (full_target / ".copilot").mkdir()
    (full_target / ".copilot" / "legacy.md").write_text("old", encoding="utf-8")
    (full_target / ".harness.lock").write_text(
        '[harness]\nversion = "4.5.1"\n', encoding="utf-8"
    )
    assert deploy.deploy(str(full_target), engine="kilo", assume_yes=True) == 0
    out = capsys.readouterr().out
    assert "Upgrade : 4.5.1 ->" in out
    assert "decision_check.py init ." in out
    assert not (full_target / ".copilot").exists()


def test_antigravity_ps1_and_gemini_files_ship_on_deploy(tmp_path: Path):
    assert "antigravity-env.ps1" in deploy.ROOT_FILES
    target = tmp_path / "proj"
    target.mkdir()
    assert deploy.deploy(str(target), engine="gemini", assume_yes=True) == 0
    assert (target / "antigravity-env.ps1").is_file()
    assert (target / "tools" / "gemini_engine.py").is_file()
    assert (target / "tools" / "config" / "gemini-roles.json").is_file()
