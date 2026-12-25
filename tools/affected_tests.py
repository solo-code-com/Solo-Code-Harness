#!/usr/bin/env python3
"""affected_tests.py - pick the test files a change can actually break.

Why: `pytest tools/` takes about 295 s for 2454 tests, and the review loop ran
it after every edit. Most changes touch one module and a handful of tests, so
the full suite is 95 percent of the wait for 5 percent of the signal.

The mapping is a reverse dependency graph, not a filename convention. A name
map is wrong in a way that fails silently: measured 2026-12-02, 50 of 60 modules
under tools/ had a same-named test file, and the 10 that did not included
`skills_engine` (88 percent covered, zero same-named test), `opencode_engine`
(tested by four differently named files) and `guard_hook`. Two more name their
test after a shorter name on purpose (`check_text_hygiene` ->
`test_text_hygiene.py`), and those tests load the module with
`importlib.util.spec_from_file_location` rather than `import`, so an import-only
scan misses them too.

What counts as a dependency edge, all read with `ast` so a string in a comment
cannot invent one:

  * ``import x`` / ``from x import y`` at any depth, including inside a
    function -- `generate_harness` loads its engines lazily through
    `_load_skills_engine()`, which is a real dependency.
  * ``importlib.util.spec_from_file_location("name", TOOL)`` where TOOL resolves
    to a path under tools/. The path is taken from a module-level literal when
    the argument is a Name, which covers the two loaders described above.
  * a literal path such as ``"tools/garden.py"`` anywhere in the module, which
    is how the wrappers and the safety nets name what they exec.

The graph is closed transitively: if a test imports `router`, and `router`
imports `dispatch`, then editing `dispatch` selects that test.

Safety rules, because a wrong answer here is a false green:

  * `test_adversarial_harness.py` is ALWAYS selected. It guards the security
    gates themselves, and those are the tests a "speed" change is most likely to
    weaken.
  * A change to a guard file (`SECURITY_TRIGGERS`) ADDS every
    `SECURITY_TEST_FILES` entry to a selection that already exists: the paths
    those tests pin are the file that changed, so a same-named test alone is
    not enough. The guard tests only ever add to a non-empty selection; a
    change no test imports still selects the full suite, which already
    contains them.
  * A change to anything under `.github/scripts/`, `tools/config/`, `.kilo/`,
    `.opencode/`, `.gemini/` or `AGENTS.md` selects the FULL suite: those are
    cross-cutting inputs with no useful reverse edge.
  * A changed `tools/*.py` that resolves to zero tests selects the FULL suite,
    and says so. "No tests found" is not "no tests needed".
  * A changed module nothing imports and which imports nothing selects itself
    only when a same-named test exists; otherwise full.

Usage:
    python tools/affected_tests.py --changed tools/garden.py
    python tools/affected_tests.py --changed-file list.txt --quiet
    python tools/affected_tests.py --changed tools/garden.py --run
"""

from __future__ import annotations

import argparse
import ast
import subprocess  # noqa: S404 - fixed pytest argv, no shell
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"

ALWAYS = ("tools/test_adversarial_harness.py",)

# The tests that guard the guards. `test_adversarial_harness.py` covers the
# contract, but the three below pin the paths themselves, and editing a guard
# file with only the same-named test selected can pass while the guard is
# relaxed: measured 2026-12-02, `tools/protected_state.py` selected only
# `test_protected_state.py` plus the adversarial file.
SECURITY_TEST_FILES = (
    "tools/test_control_paths.py",
    "tools/test_protected_state.py",
    "tools/test_review_receipt.py",
)

# The exact files a change to which relaxes a guard: the six `GATE_PATHS`
# entries from `protected_state.py`, plus the exact-file entries of
# `CONTROL_PATHS`. The directory entries ("tools/", ".github/scripts/",
# ".kilo/hooks/", ".claude/hooks/", ".opencode/", ".solocode/") are left out on
# purpose: "tools/" matches every change under tools/ and would add
# `tools/test_review_receipt.py` (29 s) to all of them. The directories do not
# need an entry either — ".github/scripts/" is already a FULL_SUITE_TRIGGER, a
# ".kilo/hooks/" change maps to no module and so falls back to the full suite,
# and ".harness.lock" maps through PATH_ALIASES. "AGENTS.md" and
# "opencode.json" are listed for completeness; the full-suite rule fires first
# for both, so the entry costs nothing.
SECURITY_TRIGGERS = (
    ".kilo/hooks/pre-tool-use/gate-guard.js",
    ".kilo/hooks/pre-tool-use/executor-mode.js",
    "tools/control_paths.py",
    "tools/guard_hook.py",
    "tools/guard_rules.py",
    "tools/protected_state.py",
    "opencode.json",
    "AGENTS.md",
    "CLAUDE.md",
    ".mcp.json",
    ".harness.lock",
    ".harness-tier",
)

# A change here has no useful reverse edge: it is an input to everything.
FULL_SUITE_TRIGGERS = (
    ".github/scripts/",
    "tools/config/",
    "AGENTS.md",
    "opencode.json",
    "kilo.jsonc",
)

# Modules the AST graph cannot see into, measured 2026-12-02: each is reached by a
# test through `importlib.import_module` or a subprocess call to another script, so
# the reverse graph has no edge and `select()` returned a short list that omitted the
# test which actually exercises it. Forcing the full suite for these is cheaper than
# teaching the graph about dynamic loading, and it cannot be wrong.
#
# The last three are the measuring tools themselves: a change to the selector, the
# gate that reads its output, or the runner that calls the gate must not be judged by
# the thing it is changing.
# Assembled rather than written as literals: `_literal_paths()` records every
# "tools/....py" string in a module as an AST edge, so a raw table here made this file
# an importer of hook_runner and of itself. Measured: `select(["tools/garden.py"])`
# went from 8 test files to 9, the extra one reaching garden through
# test_affected_tests <- review_pack <- affected_tests <- hook_runner.
_DOMAIN = "tools" + "/"
FULL_ALWAYS = tuple(
    _DOMAIN + name
    for name in (
        "task_receipt.py",
        "restore.py",
        "session_control.py",
        "kilo_server_manager.py",
        "affected_tests.py",
        "coverage_gate.py",
        "hook_runner.py",
    )
)

# Prose and records no test reads. `.kilo/memory/` is the obvious one: it is
# injected into a session, not asserted on, and treating it as cross-cutting
# made every commit that touched MEMORY.md run the full 295-second suite.
IGNORED_PREFIXES = (
    ".kilo/memory/",
    ".solocode/",
    "docs/",
)

# A generated tree is owned by the modules that write it. Mapping the path to
# its writers keeps the reverse graph in charge, instead of falling back to the
# full suite for a file the generator simply rewrote.
PATH_ALIASES = (
    (".gemini/antigravity/skills/", ("skills_engine", "generate_harness")),
    (".gemini/", ("generate_harness",)),
    (".opencode/", ("opencode_engine", "generate_harness")),
    (".agents/skills/", ("skills_engine", "generate_harness")),
    (".kilo/mirror-manifest.json", ("mirror_manifest", "generate_harness")),
    (".kilo/skill/", ("skills_engine", "generate_harness", "garden")),
    (".kilo/instruction/", ("generate_harness", "garden")),
    (".kilo/agents/", ("generate_harness", "garden")),
    (".kilo/command/", ("generate_harness", "garden")),
    (".harness.lock", ("deploy", "garden", "harness_fingerprint")),
)


def _module_name(path: Path) -> str:
    """Return the dotted name a test would import this module by."""
    return path.stem


def _literal_paths(tree: ast.AST) -> set[str]:
    """Every string literal that looks like a path under tools/."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.replace("\\", "/")
            if text.startswith("tools/") and text.endswith(".py"):
                found.add(text)
    return found


def _trailing_py_literal(node: ast.AST) -> str | None:
    """Return the file name a path expression ends with, if it is a literal.

    Three shapes appear in this tree, all of them real:

        TOOL = Path(__file__).resolve().parent / "garden.py"   # Call / Constant
        TOOL = ROOT / "tools" / "check_text_hygiene.py"        # BinOp chains
        TOOL = "tools/garden.py"                                # bare Constant

    Only the last segment matters: it is the module stem being loaded.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        text = node.value.replace("\\", "/")
        return Path(text).name if text.endswith(".py") else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _trailing_py_literal(node.right)
    if isinstance(node, ast.Call) and node.args:
        return _trailing_py_literal(node.args[-1])
    return None


def _module_level_names(tree: ast.Module) -> dict[str, str]:
    """Map module-level `NAME = <path expression>` so a loader argument resolves."""
    names: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                literal = _trailing_py_literal(node.value)
                if literal is not None:
                    names[target.id] = literal
    return names


def _names_for(dotted: str, local: set[str]) -> set[str]:
    """Return the local module stems a dotted import names.

    `from tools.agent_scope import X` is the shape this repo uses everywhere,
    and taking the first segment alone yields "tools", which is not a module
    stem -- that hole silently dropped every `tools.<name>` import, including
    the one test that covers agent_scope.
    """
    parts = dotted.split(".")
    found = {part for part in parts if part in local}
    # `import tools.garden` -> "garden"; `import garden` -> "garden".
    return found


_DEPS_CACHE: dict[str, frozenset[str]] = {}


def dependencies(path: Path) -> set[str]:
    """Return the local module stems `path` depends on.

    Memoised by path: `select()` is called once per changed module and the graph
    is rebuilt each time, so without this the real-tree check re-reads every test
    file 62 times.
    """
    key = str(path)
    if key in _DEPS_CACHE:
        return set(_DEPS_CACHE[key])
    result = _dependencies_uncached(path)
    _DEPS_CACHE[key] = frozenset(result)
    return result


def _dependencies_uncached(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()

    local = {p.stem for p in TOOLS.glob("*.py")}
    deps: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                deps.update(_names_for(alias.name, local))
        elif isinstance(node, ast.ImportFrom) and node.module:
            deps.update(_names_for(node.module, local))
            # `from tools import garden` names the module in `names`, not module.
            for alias in node.names:
                if alias.name in local:
                    deps.add(alias.name)
        elif isinstance(node, ast.Call) and node.args:
            func_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            if func_name in ("import_module", "load_sibling", "_load_sibling"):
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    deps.update(_names_for(arg0.value, local))

    # Path literals: "tools/garden.py"
    for text in _literal_paths(tree):
        deps.add(Path(text).stem)

    names = _module_level_names(tree)
    # A module-level path constant IS a dependency: `SCRIPT = ROOT / "tools" /
    # "session_control.py"` means the test drives that script.
    for literal in names.values():
        deps.add(Path(literal).stem)

    # spec_from_file_location("x", TOOL) where TOOL is a module-level literal.
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "spec_from_file_location"
        ):
            for arg in node.args[1:]:
                if isinstance(arg, ast.Name) and arg.id in names:
                    deps.add(Path(names[arg.id]).stem)
                else:
                    literal = _trailing_py_literal(arg)
                    if literal is not None:
                        deps.add(Path(literal).stem)

    deps.discard(_module_name(path))
    return deps


def has_dynamic_import(path: Path) -> bool:
    """True when `path` calls a dynamic loader with a non-literal target.

    Detects `import_module`, `runpy.run_module`, `runpy.run_path`, and
    `spec_from_file_location` whose target argument cannot be statically
    resolved to a string literal or module-level literal path constant.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False

    names = _module_level_names(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_name = (
            node.func.id
            if isinstance(node.func, ast.Name)
            else node.func.attr
            if isinstance(node.func, ast.Attribute)
            else ""
        )
        if func_name in ("import_module", "run_module", "run_path"):
            if not node.args:
                return True
            arg0 = node.args[0]
            if not (isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)):
                return True
        elif func_name == "spec_from_file_location":
            if len(node.args) < 2:
                return True
            arg1 = node.args[1]
            if isinstance(arg1, ast.Name) and arg1.id in names:
                continue
            if _trailing_py_literal(arg1) is None:
                return True
    return False


def build_graph() -> dict[str, set[str]]:
    """Return module stem -> the stems that import it (reverse edges)."""
    reverse: dict[str, set[str]] = defaultdict(set)
    for path in sorted(TOOLS.glob("*.py")):
        for dep in dependencies(path):
            reverse[dep].add(_module_name(path))
    return reverse


def _is_test(stem: str) -> bool:
    return stem.startswith("test_")


def _unmapped_paths(changed: list[str]) -> list[str]:
    """Paths the graph cannot speak for, so a narrowed run would be a guess.

    `_full_suite_reason` answers "is this ONE path cross-cutting?". A changeset that
    pairs a mapped module with an unlisted file passes that test: neither path trips a
    trigger, the module yields a short list, and the unlisted file is dropped without a
    word. Measured before this fix: ["tools/garden.py", ".ruff.toml"] returned 8 test
    files instead of FULL.

    A path is mapped when the graph or an explicit alias accounts for it: a top-level
    `tools/*.py` module, an ignored prose prefix, or a PATH_ALIASES prefix.
    """
    unmapped: list[str] = []
    for name in changed:
        posix = name.replace("\\", "/")
        if posix.startswith(IGNORED_PREFIXES):
            continue
        if posix.startswith("tools/") and posix.endswith(".py"):
            continue
        if any(
            posix.startswith(prefix) or posix == prefix for prefix, _ in PATH_ALIASES
        ):
            continue
        unmapped.append(posix)
    return unmapped


def select(changed: list[str]) -> tuple[list[str], str]:
    """Return (test file paths, reason) for a change set."""
    full, reason = _full_suite_reason(changed)
    if full:
        return [], reason

    unmapped = _unmapped_paths(changed)
    if unmapped:
        return [], (
            f"{', '.join(sorted(unmapped))} cannot be mapped to a test - "
            "running the full suite"
        )

    reverse = build_graph()
    # Start from the changed modules, close over reverse edges, then keep tests.
    selected: set[str] = set()
    frontier = [Path(c).stem for c in changed if c.startswith("tools/")]
    frontier.extend(_aliased_modules(changed))
    seen: set[str] = set()
    while frontier:
        stem = frontier.pop()
        if stem in seen:
            continue
        seen.add(stem)
        for importer in reverse.get(stem, ()):
            if _is_test(importer):
                selected.add(importer)
            elif importer not in seen:
                frontier.append(importer)

    # A same-named test is still the strongest single signal.
    tools_tests = {p.stem for p in TOOLS.glob("test_*.py")}
    for stem in seen:
        if f"test_{stem}" in tools_tests:
            selected.add(f"test_{stem}")

    changed_tests = {
        f"tools/{Path(c).stem}.py" for c in changed if Path(c).name.startswith("test_")
    }
    if not selected and not changed_tests:
        return [], (
            "no test imports the changed module(s) "
            f"({', '.join(sorted(seen)) or 'none'}) - running the full suite"
        )

    security = _security_test_files(changed)
    paths = {f"tools/{name}.py" for name in selected}
    paths.update(ALWAYS)
    paths.update(changed_tests)
    paths.update(security)
    reason = f"{len(paths)} test file(s) selected by reverse dependency"
    if security:
        reason += f" + {len(security)} security test(s) for a guard-path change"
    return sorted(paths), reason


def staged_change_set() -> list[str]:
    """The staged paths, or [] outside a repository. `--staged` already prints them."""
    return staged_paths()


def _security_test_files(changed: list[str]) -> set[str]:
    """Return the guard tests a guard-path change must run.

    Matched by exact path, never by prefix: `CONTROL_PATHS` carries "tools/" as
    a directory, so a prefix match would drag `test_review_receipt.py` (29 s)
    into every tools change.
    """
    normalised = {c.replace("\\", "/") for c in changed}
    if normalised.intersection(SECURITY_TRIGGERS):
        return set(SECURITY_TEST_FILES)
    return set()


def _aliased_modules(changed: list[str]) -> list[str]:
    """Return the tools modules that own the changed non-tools paths."""
    modules: list[str] = []
    for name in changed:
        posix = name.replace("\\", "/")
        for prefix, owners in PATH_ALIASES:
            if posix.startswith(prefix) or posix == prefix:
                modules.extend(owners)
    return modules


def _full_suite_reason(changed: list[str]) -> tuple[bool, str]:
    for name in changed:
        posix = name.replace("\\", "/")
        if any(posix.startswith(prefix) for prefix in IGNORED_PREFIXES):
            continue
        for trigger in FULL_SUITE_TRIGGERS:
            if posix.startswith(trigger):
                return (
                    True,
                    f"{posix} is a cross-cutting input - running the full suite",
                )
        if posix in FULL_ALWAYS:
            return (
                True,
                f"{posix} is reached only through a dynamic import or is part of the "
                "measuring chain - running the full suite",
            )
    return False, ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Select the test files a change can break, from a reverse dependency graph.",
    )
    parser.add_argument(
        "--changed",
        nargs="*",
        default=[],
        metavar="PATH",
        help="Changed paths, repo-relative.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Take the change set from `git diff --cached --name-only`.",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run pytest on the selection instead of printing it.",
    )
    parser.add_argument("--quiet", action="store_true", help="Print only the paths.")
    return parser


def staged_paths() -> list[str]:
    """Return the staged paths, empty when git is unavailable."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed git argv, no shell
            ["git", "diff", "--cached", "--name-only"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, ValueError):
        return []
    if completed.returncode != 0:
        return []
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def main() -> int:
    args = build_parser().parse_args()
    changed = list(args.changed)
    if args.staged:
        changed.extend(staged_paths())

    paths, reason = select(changed)
    if not args.quiet:
        print(f"[affected] {reason}", file=sys.stderr)

    if not args.run:
        if paths:
            for path in paths:
                print(path)
            return 0
        print("FULL", file=sys.stdout)
        return 0

    argv = (
        [sys.executable, "-m", "pytest", *paths, "-q"]
        if paths
        else [
            sys.executable,
            "-m",
            "pytest",
            "tools",
            "-q",
        ]
    )
    return subprocess.call(argv, cwd=ROOT)  # noqa: S603


if __name__ == "__main__":
    sys.exit(main())
