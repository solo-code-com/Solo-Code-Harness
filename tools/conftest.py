"""Materialise the generated mirrors before a test session reads them.

The mirror trees are build output and .gitignore keeps them out of the index, so a
fresh clone or worktree has none. Every test here builds its own fixtures and still
passes without them - measured - but `tools/garden.py` does not, and a contributor
who clones and runs the gates hits that before anything else.

Two conditions keep this from costing anything it should not:

- `--collect-only` returns immediately. `tools/review_pack.py` counts tests with
  `pytest --collect-only -q`, and paying for a generator run there would slow every
  review prompt for a tree nothing is about to read.
- A root without `.kilo/` is not this repository. A deployed target keeps its
  mirrors tracked and has no generator, so the probe must not run there.

The work itself is one manifest read and a hash per declared file (57 ms measured on
a healthy tree); the generator is reached only when that probe finds damage.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = ROOT.resolve()


def _collect_only(argv: list[str]) -> bool:
    """True when pytest is only listing tests, so nothing will read a mirror."""
    return any(
        arg in ("--collect-only", "--co") or arg.startswith("--collect-only=")
        for arg in argv
    )


def _materialise(root: Path = ROOT) -> int:
    """Repair the mirrors for `root`, or do nothing when it is not this repository."""
    if not (root / ".kilo").is_dir():
        return 0
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from tools import generate_harness

    return generate_harness.ensure_mirrors_if_stale(root)


def pytest_sessionstart(session) -> None:
    """Repair the mirrors once per session, before the first test runs."""
    if hasattr(session.config, "workerinput"):
        return
    if _collect_only(sys.argv):
        return
    _materialise()


def pytest_collection_finish(session) -> None:
    """Record per-file collected-test counts when the gate asks for them.

    run_coverage() sets HARNESS_TEST_COUNTS_OUT to a temp file so its single
    coverage run also yields the counts a second `--collect-only` run used to
    produce. An unset variable keeps a normal pytest run untouched, and an xdist
    worker returns early because the controller aggregates the collection: under
    xdist the controller does not run this hook, gw0 collects the whole suite and
    writes the counts, and gw1+ return early.
    """
    out = os.environ.get("HARNESS_TEST_COUNTS_OUT")
    if not out:
        return
    workerinput = getattr(session.config, "workerinput", None)
    if workerinput is not None and workerinput.get("workerid") != "gw0":
        return
    counts: dict[str, int] = {}
    for item in session.items:
        path = item.nodeid.split("::", 1)[0].replace("\\", "/")
        counts[path] = counts.get(path, 0) + 1
    Path(out).write_text(json.dumps(counts), encoding="utf-8")


#: Tracked baseline files in the session git template, keyed by repo-relative
#: path. Tests that copy the template rely on these paths being committed on
#: HEAD and present in the index, with no `test_*.py` file among them.
GIT_TEMPLATE_BASELINE = {
    "tools/base.py": "one\n",
    "tools/extra.py": "alpha\n",
}


def _template_git(root: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args],  # noqa: S607 - git resolved from PATH on purpose
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="session")
def git_template_repo(tmp_path_factory) -> Path | None:
    """One minimal git repository per test session.

    Built once instead of running init/config/add/commit per test; tests copy
    the directory and rely on the committed layout in GIT_TEMPLATE_BASELINE.
    Returns None when git is not available.
    """
    if shutil.which("git") is None:
        return None
    root = tmp_path_factory.mktemp("git_template")
    _template_git(root, "init", "-q")
    _template_git(root, "config", "user.email", "tests@example.com")
    _template_git(root, "config", "user.name", "Solo-Code Tests")
    _template_git(root, "config", "commit.gpgsign", "false")
    for relative, content in GIT_TEMPLATE_BASELINE.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _template_git(root, "add", *GIT_TEMPLATE_BASELINE)
    _template_git(root, "commit", "-q", "-m", "baseline")
    return root


@pytest.fixture(scope="session")
def _shared_state_dir(tmp_path_factory) -> Path:
    """One temp directory per session; every test still gets its own database."""
    return tmp_path_factory.mktemp("shared_state")


@pytest.fixture(autouse=True)
def _isolate_shared_state(_shared_state_dir, monkeypatch):
    """Point every SharedState at a per-test database.

    SharedState defaults to .solocode/shared-state.db, and the delegation
    wrappers take an admission lease there on every run. Without this, a suite
    run beside a live delegation fails on the lane limit and writes rows into
    the operator's database.
    """
    db = _shared_state_dir / f"{uuid4().hex}.db"
    # Two module objects can exist for this one file: `tools.shared_state` and a
    # bare `shared_state` imported when tools/ is on sys.path itself. They are
    # distinct objects with distinct DB_PATH globals, so patching only the one
    # this fixture happens to import leaves the other pointing at the operator's
    # real database. Measured: `shared_state is tools.shared_state` is False.
    modules: list[object] = []
    try:
        from tools import shared_state as packaged  # type: ignore[import-not-found]

        modules.append(packaged)
    except ImportError:  # pragma: no cover - script-dir import path
        pass
    try:
        import shared_state as bare  # type: ignore[import-not-found]

        modules.append(bare)
    except ImportError:  # pragma: no cover - script-dir import path
        pass
    for module in modules:
        monkeypatch.setattr(module, "DB_PATH", db, raising=False)


@cache
def _restore_modules() -> tuple[object, ...]:
    """Both imported copies of tools/restore.py, imported once per session."""
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:  # pragma: no cover - on sys.path in a pytest run
        sys.path.insert(0, tools_dir)
    modules: list[object] = []
    for name in ("tools.restore", "restore"):
        try:
            modules.append(importlib.import_module(name))
        except ImportError:  # pragma: no cover - script-dir import path
            continue
    return tuple(modules)


@pytest.fixture(autouse=True)
def _keep_capture_off_this_checkout(monkeypatch):
    """Stop a test from copying this checkout into .solocode/restore.

    A delegation that can write captures its --directory tree before it starts,
    and that flag defaults to the cwd. A test calling main() without it copies
    the whole repository: 1076 files and 10.8 MB per call. Measured
    2026-12-07, one `pytest tools/` run left ten snapshots and 108.5 MB behind
    and spent about seventy seconds writing them.

    The store is the reason this cannot be left to the tests. A capture aimed
    at a test's own tree still runs for real; one aimed at this checkout
    returns a stand-in, so the wrapper's reporting path still executes.
    """
    repo = _REPO_ROOT

    def _inside(path: object) -> bool:
        try:
            return Path(path).resolve().is_relative_to(repo)
        except (OSError, TypeError, ValueError):  # pragma: no cover - defensive
            return False

    for module in _restore_modules():
        real = module.capture

        def guarded(root, directory, _real=real, **kwargs):
            if _inside(root) or _inside(directory):
                return SimpleNamespace(run_id="restore-skipped-in-test")
            return _real(root, directory, **kwargs)

        monkeypatch.setattr(module, "capture", guarded)


@cache
def _post_run_check_modules() -> tuple[object, ...]:
    """Both imported copies of tools/post_run_checks.py, imported once per session."""
    # The wrappers do `import post_run_checks` (top-level, tools/ is on
    # sys.path) while other callers use `from tools import post_run_checks`.
    # Those are two distinct module objects for the same file, so patch both.
    modules: list[object] = []
    try:
        import post_run_checks as top_level

        modules.append(top_level)
    except ImportError:  # pragma: no cover - script-dir import path
        pass
    try:
        from tools import post_run_checks as packaged

        modules.append(packaged)
    except ImportError:  # pragma: no cover - defensive
        pass
    return tuple(modules)


@pytest.fixture(autouse=True)
def _isolate_child_coverage_file(tmp_path_factory, monkeypatch):
    """Point spawned child pytest/coverage processes at a throwaway data file.

    Tests spawn child pytest and coverage processes that inherit COVERAGE_FILE
    and coverage's parallel naming. Under --cov-context=test, a child writing
    non-context data into the parent worker's shard makes the parent unable to
    read its own contexts ("no such table: context"). A per-test throwaway path
    under pytest's temp tree keeps child writes out of the parent run data.
    """
    throwaway = tmp_path_factory.getbasetemp() / "child-coverage-file"
    monkeypatch.setenv("COVERAGE_FILE", str(throwaway))


@pytest.fixture(autouse=True)
def _isolate_existing_test_check(request, monkeypatch):
    """A dirty checkout must not fail a test that merely runs a wrapper.

    `post_run_checks` now asks git whether a changed path is a test that already
    exists on HEAD. That is the right question for a real delegation, but it
    also answers "yes" for a developer who has a test file open for editing, and
    any test that runs a wrapper in-process would then fail for a reason that
    has nothing to do with the code under test. Tests that DEFINE this check
    (test_post_run_checks.py) keep the real function; every other test gets a
    stub, the same way `_keep_capture_off_this_checkout` stubs the snapshot.
    """
    if request.node.path.name == "test_post_run_checks.py":
        return
    for module in _post_run_check_modules():
        monkeypatch.setattr(module, "existing_test_issues", lambda *args, **kwargs: [])
