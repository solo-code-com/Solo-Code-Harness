#!/usr/bin/env python3
"""Tests for tools/affected_tests.py.

The module decides which tests a change can break, so a wrong answer here is a
silent false green. These tests pin the three import shapes the repo actually
uses, and pin the safety rules -- full suite for a cross-cutting input, for a
module nothing tests, always the adversarial suite, and the guard tests for a
change to a guard path. A drift guard compares the declared gate paths with
SECURITY_TRIGGERS, so adding a gate without updating this module fails here.

Usage:
    python -m pytest tools/test_affected_tests.py -q
"""

from __future__ import annotations

import ast
import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import affected_tests  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _p(module: str) -> str:
    """A tools path assembled at runtime.

    `_literal_paths()` records every "tools/*.py" string literal in a test file as a
    dependency edge, so a literal here would make this file an importer of the module
    under test: measured, `select(["tools/garden.py"])` went from 8 to 9 files, with
    this file added to every garden change. Joining the parts keeps the literal out of
    the AST.
    """
    return "tools" + "/" + module


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    """A miniature tools/ tree, so a test names the shape it is pinning."""
    tools = tmp_path / "tools"
    tools.mkdir()
    monkeypatch.setattr(affected_tests, "ROOT", tmp_path)
    monkeypatch.setattr(affected_tests, "TOOLS", tools)
    return tools


# --- dependency extraction --------------------------------------------------


def test_a_plain_import_is_a_dependency(tree):
    _write(tree / "garden.py", "x = 1\n")
    probe = tree / "test_probe.py"
    _write(probe, "import garden\n")

    assert affected_tests.dependencies(probe) == {"garden"}


def test_from_tools_module_import_names_the_submodule(tree):
    """`from tools.agent_scope import X` is how this repo imports a sibling.

    Taking the first dotted segment alone yields "tools", which is not a module
    stem -- that hole dropped every `tools.<name>` import in silence.
    """
    _write(tree / "agent_scope.py", "x = 1\n")
    probe = tree / "test_probe.py"
    _write(probe, "from tools.agent_scope import AgentScopeRegistry\n")

    assert affected_tests.dependencies(probe) == {"agent_scope"}


def test_an_import_inside_a_function_still_counts(tree):
    """generate_harness loads its engines lazily through a helper function."""
    _write(tree / "skills_engine.py", "x = 1\n")
    probe = tree / "test_probe.py"
    _write(probe, "def load():\n    import skills_engine\n    return skills_engine\n")

    assert affected_tests.dependencies(probe) == {"skills_engine"}


def test_spec_from_file_location_with_a_path_chain(tree):
    """`TOOL = ROOT / "tools" / "check_x.py"` is a BinOp chain, not a Call."""
    _write(tree / "check_text_hygiene.py", "x = 1\n")
    probe = tree / "test_probe.py"
    _write(
        probe,
        "ROOT = Path(__file__).parent\n"
        'TOOL = ROOT / "tools" / "check_text_hygiene.py"\n'
        'spec = importlib.util.spec_from_file_location("m", TOOL)\n',
    )

    assert affected_tests.dependencies(probe) == {"check_text_hygiene"}


def test_a_module_level_path_constant_is_a_dependency(tree):
    """A test that holds a path to a script drives that script."""
    _write(tree / "session_control.py", "x = 1\n")
    probe = tree / "test_probe.py"
    _write(probe, 'SCRIPT = Path(__file__).parent / "session_control.py"\n')

    assert affected_tests.dependencies(probe) == {"session_control"}


def test_a_tools_path_literal_is_a_dependency(tree):
    _write(tree / "garden.py", "x = 1\n")
    probe = tree / "test_probe.py"
    _write(probe, 'CMD = "tools/garden.py"\n')

    assert affected_tests.dependencies(probe) == {"garden"}


def test_a_module_is_not_its_own_dependency(tree):
    _write(tree / "garden.py", "import garden\n")

    assert affected_tests.dependencies(tree / "garden.py") == set()


def test_an_unparseable_module_has_no_dependencies(tree):
    probe = tree / "test_broken.py"
    _write(probe, "def broken(:\n")

    assert affected_tests.dependencies(probe) == set()


# --- selection --------------------------------------------------------------


def test_a_transitive_importer_is_selected(tree):
    """A test that imports router, where router imports dispatch, covers both."""
    _write(tree / "dispatch.py", "x = 1\n")
    _write(tree / "router.py", "import dispatch\n")
    _write(tree / "test_router.py", "import router\n")

    paths, _ = affected_tests.select(["tools/dispatch.py"])

    assert "tools/test_router.py" in paths


def test_the_adversarial_suite_is_always_selected(tree):
    _write(tree / "garden.py", "x = 1\n")
    _write(tree / "test_garden.py", "import garden\n")

    paths, _ = affected_tests.select([_p("garden.py")])

    assert "tools/test_adversarial_harness.py" in paths


def test_a_same_named_test_is_selected_even_without_an_import_edge(tree):
    """Name parity is the weakest signal, but it is still a signal."""
    _write(tree / "garden.py", "x = 1\n")
    _write(tree / "test_garden.py", "x = 1\n")

    paths, _ = affected_tests.select([_p("garden.py")])

    assert "tools/test_garden.py" in paths


def test_a_guard_file_selects_the_security_tests(tree):
    """A relaxed guard passes its own test; the guard tests must run too."""
    _write(tree / "protected_state.py", "x = 1\n")
    _write(tree / "test_protected_state.py", "import protected_state\n")

    paths, reason = affected_tests.select(["tools/protected_state.py"])

    assert set(affected_tests.SECURITY_TEST_FILES) <= set(paths)
    assert "tools/test_adversarial_harness.py" in paths
    assert "security test(s)" in reason


def test_a_guard_rules_change_selects_the_security_tests(tree):
    _write(tree / "guard_rules.py", "x = 1\n")
    _write(tree / "test_guard_rules.py", "import guard_rules\n")

    paths, _ = affected_tests.select(["tools/guard_rules.py"])

    assert set(affected_tests.SECURITY_TEST_FILES) <= set(paths)


def test_the_tier_marker_still_selects_the_full_suite(tree):
    """No module imports .harness-tier, so the full-suite rule still wins."""
    paths, reason = affected_tests.select([".harness-tier"])

    assert paths == []
    assert "full suite" in reason


def test_a_kilo_hook_change_still_selects_the_full_suite(tree):
    """No test imports a .js hook, and its own tests are not in the guard set."""
    paths, reason = affected_tests.select([".kilo/hooks/pre-tool-use/gate-guard.js"])

    assert paths == []
    assert "full suite" in reason


def test_a_non_guard_module_does_not_select_the_review_receipt_test(tree):
    """`CONTROL_PATHS` carries "tools/" as a directory, not as a trigger."""
    _write(tree / "review_pack.py", "x = 1\n")
    _write(tree / "test_review_pack.py", "import review_pack\n")

    paths, _ = affected_tests.select(["tools/review_pack.py"])

    assert "tools/test_review_receipt.py" not in paths


def test_agents_md_still_selects_the_full_suite(tree):
    paths, reason = affected_tests.select(["AGENTS.md"])

    assert paths == []
    assert "full suite" in reason


def test_a_changed_test_file_selects_itself(tree):
    _write(tree / "test_thing.py", "x = 1\n")

    paths, _ = affected_tests.select(["tools/test_thing.py"])

    assert "tools/test_thing.py" in paths


def test_a_cross_cutting_input_selects_the_full_suite(tree):
    paths, reason = affected_tests.select([".github/scripts/checklist.py"])

    assert paths == []
    assert "full suite" in reason


def test_tools_config_selects_the_full_suite(tree):
    paths, _ = affected_tests.select(["tools/config/coverage-budget.json"])

    assert paths == []


def test_a_memory_file_is_not_cross_cutting(tree):
    """MEMORY.md is injected into a session, not asserted on.

    Treating it as cross-cutting made every commit that touched it run the full
    295-second suite, which is exactly the wait this module exists to remove.
    """
    _write(tree / "garden.py", "x = 1\n")
    _write(tree / "test_garden.py", "import garden\n")

    paths, reason = affected_tests.select([".kilo/memory/MEMORY.md", _p("garden.py")])

    assert "full suite" not in reason
    assert "tools/test_garden.py" in paths


def test_a_generated_tree_maps_to_its_writers(tree):
    """A rewritten .gemini mirror is owned by generate_harness, not by nothing."""
    _write(tree / "generate_harness.py", "x = 1\n")
    _write(tree / "test_generate_harness.py", "import generate_harness\n")

    paths, _ = affected_tests.select([".gemini/antigravity/skills/x/SKILL.md"])

    assert "tools/test_generate_harness.py" in paths


def test_the_lock_file_maps_to_deploy(tree):
    _write(tree / "deploy.py", "x = 1\n")
    _write(tree / "test_deploy.py", "import deploy\n")

    paths, _ = affected_tests.select([".harness.lock"])

    assert "tools/test_deploy.py" in paths


def test_an_untested_module_falls_back_to_the_full_suite(tree):
    """'No tests found' is not 'no tests needed'."""
    _write(tree / "orphan.py", "x = 1\n")

    paths, reason = affected_tests.select(["tools/orphan.py"])

    assert paths == []
    assert "full suite" in reason


def test_build_graph_records_reverse_edges(tree):
    _write(tree / "garden.py", "x = 1\n")
    _write(tree / "test_garden.py", "import garden\n")

    reverse = affected_tests.build_graph()

    assert "test_garden" in reverse["garden"]


def test_a_backslash_path_is_normalised_before_the_mapping_test():
    """Windows callers hand in a backslash path; a raw compare calls it unmapped.

    Deleting the backslash normalisation leaves every other test green, because no
    other test passes a backslash. On Windows that forces the full suite for every
    change.
    """
    assert affected_tests._unmapped_paths([r"tools\garden.py"]) == []
    assert affected_tests._unmapped_paths([r".kilo\memory\MEMORY.md"]) == []


def test_every_mapping_rule_answers_for_its_own_prefix():
    """A path one rule maps must not be reported as unaccounted."""
    mapped = [
        _p("garden.py"),
        ".kilo/memory/MEMORY.md",
        ".solocode/state.json",
        "docs/notes.md",
        ".kilo/skill/foo/SKILL.md",
        ".opencode/agent/x.md",
        ".harness.lock",
    ]
    for path in mapped:
        assert affected_tests._unmapped_paths([path]) == [], path


def test_an_unaccounted_path_is_reported():
    """`select` forces the full suite only if the path reaches it."""
    for path in (".ruff.toml", "pyproject.toml", "README.md", _p("notes.txt")):
        assert affected_tests._unmapped_paths([path]) == [path], path


# --- drift guard ------------------------------------------------------------


def _literal_assignment(path: Path, name: str) -> tuple[str, ...]:
    """Return the tuple literal assigned to `name` at module level, read by ast."""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            target = node.target
        else:
            continue
        if isinstance(target, ast.Name) and target.id == name:
            return ast.literal_eval(node.value)  # security-scan: allow stdlib parser
    raise AssertionError(f"{name} not found in {path}")


def test_security_triggers_cover_every_declared_guard_path():
    """Adding a gate or control path without updating this module fails here."""
    gate_paths = _literal_assignment(
        ROOT / "tools" / "protected_state.py", "GATE_PATHS"
    )
    control_paths = _literal_assignment(
        ROOT / "tools" / "control_paths.py", "CONTROL_PATHS"
    )
    declared = set(gate_paths)
    declared.update(p for p in control_paths if not p.endswith("/"))

    missing = declared - set(affected_tests.SECURITY_TRIGGERS)

    assert missing == set()


# --- CLI --------------------------------------------------------------------


def test_the_cli_prints_the_selection(tree, capsys, monkeypatch):
    _write(tree / "garden.py", "x = 1\n")
    _write(tree / "test_garden.py", "import garden\n")
    monkeypatch.setattr(
        sys, "argv", ["affected_tests.py", "--changed", _p("garden.py")]
    )

    assert affected_tests.main() == 0
    out = capsys.readouterr().out
    assert "tools/test_garden.py" in out


def test_the_cli_prints_full_when_it_cannot_scope(tree, capsys, monkeypatch):
    _write(tree / "orphan.py", "x = 1\n")
    monkeypatch.setattr(
        sys, "argv", ["affected_tests.py", "--changed", "tools/orphan.py", "--quiet"]
    )

    assert affected_tests.main() == 0
    assert capsys.readouterr().out.strip() == "FULL"


def test_staged_paths_survives_a_git_failure(monkeypatch):
    class _Result:
        returncode = 128
        stdout = ""

    monkeypatch.setattr(
        affected_tests.subprocess, "run", lambda *args, **kwargs: _Result()
    )

    assert affected_tests.staged_paths() == []


def test_staged_paths_survives_a_missing_git(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(affected_tests.subprocess, "run", boom)

    assert affected_tests.staged_paths() == []


def test_staged_paths_returns_one_entry_per_line(monkeypatch):
    class _Result:
        returncode = 0
        stdout = "a.py\n\nb.py\n"

    monkeypatch.setattr(
        affected_tests.subprocess, "run", lambda *args, **kwargs: _Result()
    )

    assert affected_tests.staged_paths() == ["a.py", "b.py"]


def test_staged_change_set_returns_the_staged_paths(monkeypatch):
    """The named entry point exists so callers do not reach for the CLI."""
    monkeypatch.setattr(affected_tests, "staged_paths", lambda: [_p("garden.py")])

    assert affected_tests.staged_change_set() == [_p("garden.py")]


def test_the_real_repository_graph_finds_the_awkward_modules():
    """Pinned against the real tree: these are the shapes a name map misses.

    Asserted through select(), not build_graph(): `skills_engine` is reached
    through `generate_harness._load_skills_engine()`, so the edge is transitive
    and a direct-edge assertion would be wrong.
    """
    for module, expected in (
        ("skills_engine", "tools/test_generate_harness.py"),
        ("opencode_engine", "tools/test_opencode_delegate.py"),
        ("check_text_hygiene", "tools/test_text_hygiene.py"),
    ):
        paths, _ = affected_tests.select([f"tools/{module}.py"])
        assert expected in paths, f"{module} did not select {expected}"


def test_the_real_repository_never_under_selects():
    """Every test that declares a dependency must be selected for that module.

    Measured over all 62 production modules: zero violations. This is the check
    that would have caught the `from tools.x import y` hole.
    """
    tools = Path(affected_tests.TOOLS)
    modules = sorted(p for p in tools.glob("*.py") if not p.name.startswith("test_"))
    violations = []
    for module in modules:
        paths, _ = affected_tests.select([f"tools/{module.name}"])
        if not paths:
            continue
        selected = {Path(p).name for p in paths}
        for test_path in tools.glob("test_*.py"):
            if (
                module.stem in affected_tests.dependencies(test_path)
                and test_path.name not in selected
            ):
                violations.append((module.name, test_path.name))

    assert violations == []


def test_the_cli_takes_the_change_set_from_git(tree, capsys, monkeypatch):
    _write(tree / "garden.py", "x = 1\n")
    _write(tree / "test_garden.py", "import garden\n")
    monkeypatch.setattr(affected_tests, "staged_paths", lambda: [_p("garden.py")])
    monkeypatch.setattr(sys, "argv", ["affected_tests.py", "--staged"])

    assert affected_tests.main() == 0
    assert "tools/test_garden.py" in capsys.readouterr().out


def test_the_module_entry_point_exits_with_the_main_status(monkeypatch, capsys):
    """`python tools/affected_tests.py` must exit through main(), not fall off."""
    monkeypatch.setattr(sys, "argv", ["affected_tests.py", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(str(affected_tests.__file__), run_name="__main__")

    assert excinfo.value.code == 0
    assert "--changed" in capsys.readouterr().out


def test_the_cli_runs_pytest_on_the_selection(tree, monkeypatch):
    _write(tree / "garden.py", "x = 1\n")
    _write(tree / "test_garden.py", "import garden\n")
    calls = []
    monkeypatch.setattr(
        affected_tests.subprocess,
        "call",
        lambda argv, **kwargs: (calls.append(argv), 0)[1],
    )
    monkeypatch.setattr(
        sys, "argv", ["affected_tests.py", "--changed", _p("garden.py"), "--run"]
    )

    assert affected_tests.main() == 0
    assert "tools/test_garden.py" in calls[0]


def test_the_cli_prints_the_security_tests_for_a_guard_path(capsys, monkeypatch):
    """The real tree, as the review loop invokes it: the guard tests appear."""
    monkeypatch.setattr(
        sys, "argv", ["affected_tests.py", "--changed", "tools/protected_state.py"]
    )

    assert affected_tests.main() == 0

    out = capsys.readouterr().out
    for path in affected_tests.SECURITY_TEST_FILES:
        assert path in out


def test_a_mapped_module_beside_an_unlisted_file_forces_the_full_suite():
    """A short list that silently drops half the change set is the dangerous shape."""
    paths, reason = affected_tests.select([_p("garden.py"), ".ruff.toml"])

    assert paths == []
    assert ".ruff.toml" in reason


def test_an_ignored_prefix_beside_a_module_still_narrows():
    """Memory and docs are inputs to no test, so they must not force the full suite."""
    paths, _ = affected_tests.select([_p("garden.py"), ".kilo/memory/MEMORY.md"])

    assert paths != []


def test_the_dynamic_import_modules_force_the_full_suite():
    """Reached through importlib or a subprocess; the AST graph cannot see the edge."""
    for module in [
        _p("task_receipt.py"),
        _p("restore.py"),
        _p("session_control.py"),
        _p("kilo_server_manager.py"),
    ]:
        paths, reason = affected_tests.select([module])
        assert paths == [], module
        assert "full suite" in reason


def test_the_measuring_chain_forces_the_full_suite():
    """A change to the selector must not be judged by the selector."""
    for module in [
        _p("affected_tests.py"),
        _p("coverage_gate.py"),
        _p("hook_runner.py"),
    ]:
        paths, _ = affected_tests.select([module])
        assert paths == [], module
