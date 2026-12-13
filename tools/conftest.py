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
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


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


def pytest_sessionstart(session) -> None:  # noqa: ARG001 - pytest's hook signature
    """Repair the mirrors once per session, before the first test runs."""
    if _collect_only(sys.argv):
        return
    _materialise()


@pytest.fixture(autouse=True)
def _isolate_shared_state(tmp_path, monkeypatch):
    """Point every SharedState at a per-test database.

    SharedState defaults to .solocode/shared-state.db, and the delegation
    wrappers take an admission lease there on every run. Without this, a suite
    run beside a live delegation fails on the lane limit and writes rows into
    the operator's database.
    """
    db = tmp_path / "shared-state.db"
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


def _restore_modules() -> list[object]:
    """Both imported copies of tools/restore.py, importing them when needed."""
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:  # pragma: no cover - on sys.path in a pytest run
        sys.path.insert(0, tools_dir)
    modules: list[object] = []
    for name in ("tools.restore", "restore"):
        try:
            modules.append(importlib.import_module(name))
        except ImportError:  # pragma: no cover - script-dir import path
            continue
    return modules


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
    repo = ROOT.resolve()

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
    # The wrappers do `import post_run_checks` (top-level, tools/ is on
    # sys.path) while other callers use `from tools import post_run_checks`.
    # Those are two distinct module objects for the same file, so patch both.
    modules = []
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
    for module in modules:
        monkeypatch.setattr(module, "existing_test_issues", lambda *args, **kwargs: [])
