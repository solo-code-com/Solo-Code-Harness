"""Tests for tools/test_cache.py and its coverage_gate integration."""

from __future__ import annotations

import ast
import hashlib
import os
import sqlite3
import sys
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import coverage_gate, test_cache  # noqa: E402

_CONFTEST = """\
import json
import os
from pathlib import Path


def pytest_collection_finish(session):
    out = os.environ.get("HARNESS_TEST_COUNTS_OUT")
    if not out:
        return
    workerinput = getattr(session.config, "workerinput", None)
    if workerinput is not None and workerinput.get("workerid") != "gw0":
        return
    counts = {}
    for item in session.items:
        path = item.nodeid.split("::", 1)[0].replace("\\\\", "/")
        counts[path] = counts.get(path, 0) + 1
    Path(out).write_text(json.dumps(counts), encoding="utf-8")
"""

_FAST_A = """\
def _decorate(func):
    return func


@_decorate
def test_a_one():
    value = (
        1
        + 1
    )
    assert value == 2


def test_a_two():
    assert "a".upper() == "A"
"""

_FAST_B = """\
def test_b_one():
    assert 2 * 3 == 6
"""


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _clear_ci(monkeypatch) -> None:
    for name in test_cache.CI_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _minimal_root(tmp_path: Path, tests: dict[str, str]) -> Path:
    root = tmp_path / "proj"
    _write(root / "pyproject.toml", "[tool.pytest.ini_options]\n")
    _write(root / ".harness.lock", 'version = "1"\n')
    _write(root / "tools" / "conftest.py", _CONFTEST)
    _write(root / "tools" / "_common.py", "x = 1\n")
    _write(root / "tools" / "_delegate_test_helpers.py", "y = 1\n")
    _write(root / "tools" / "affected_tests.py", "# placeholder\n")
    _write(root / "tools" / "config" / "coverage-budget.json", "{}\n")
    _write(root / ".claude" / "helper.py", "VALUE = 1\n")
    _write(root / ".github" / "scripts" / "helper.py", "VALUE = 1\n")
    for name, content in tests.items():
        _write(root / "tools" / name, content)
    return root


def _configure_gate(monkeypatch, root: Path) -> None:
    monkeypatch.setattr(coverage_gate, "ROOT", root)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", root / ".coverage")
    monkeypatch.setattr(coverage_gate, "_pytest_parallel_args", lambda: [])
    monkeypatch.setattr(test_cache, "ROOT", root)
    monkeypatch.setattr(test_cache, "CACHE_DIR", root / ".solocode" / "test-cache")


def test_child_coverage_file_is_isolated_from_the_repo(tmp_path, monkeypatch):
    current = Path(os.environ["COVERAGE_FILE"])
    assert current.name == "child-coverage-file"
    assert not current.resolve().is_relative_to(ROOT.resolve())

    override = tmp_path / "override-coverage"
    monkeypatch.setenv("COVERAGE_FILE", str(override))
    assert os.environ["COVERAGE_FILE"] == str(override)


def test_cache_hit_avoids_pytest_and_matches_no_cache(tmp_path, monkeypatch, capsys):
    _clear_ci(monkeypatch)
    root = _minimal_root(
        tmp_path, {"test_fast_a.py": _FAST_A, "test_fast_b.py": _FAST_B}
    )
    _configure_gate(monkeypatch, root)

    baseline = coverage_gate.run_coverage(use_cache=False)
    baseline_total = coverage_gate.LAST_TOTAL_COVERAGE
    capsys.readouterr()

    cold = coverage_gate.run_coverage(use_cache=True)
    cold_out = capsys.readouterr().out
    assert "[CACHE]" in cold_out
    assert "0/2 test files reused from cache, 2 executed" in cold_out
    assert cold.keys() == baseline.keys()
    assert cold == baseline

    def no_pytest(*args, **kwargs):
        raise AssertionError("a cache hit must not invoke pytest")

    monkeypatch.setattr(coverage_gate.subprocess, "run", no_pytest)
    warm = coverage_gate.run_coverage(use_cache=True)
    warm_out = capsys.readouterr().out
    assert "2/2 test files reused from cache, 0 executed" in warm_out
    assert warm == baseline
    assert baseline_total is not None
    assert baseline_total == coverage_gate.LAST_TOTAL_COVERAGE


def test_cached_run_ignores_inherited_coverage_file(tmp_path, monkeypatch, capsys):
    _clear_ci(monkeypatch)
    root = _minimal_root(
        tmp_path, {"test_fast_a.py": _FAST_A, "test_fast_b.py": _FAST_B}
    )
    _configure_gate(monkeypatch, root)
    unrelated = tmp_path / "caller-coverage"
    unrelated.write_text("sentinel", encoding="utf-8")
    monkeypatch.setenv("COVERAGE_FILE", str(unrelated))

    real_run = coverage_gate.subprocess.run
    calls: list[list[str]] = []

    def counting_run(cmd, **kwargs):
        calls.append(list(cmd))
        assert kwargs["env"]["COVERAGE_FILE"] == str(root / ".coverage")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(coverage_gate.subprocess, "run", counting_run)
    cold = coverage_gate.run_coverage(use_cache=True)
    assert cold
    assert len(calls) == 1
    capsys.readouterr()

    def no_pytest(*args, **kwargs):
        raise AssertionError("a cache hit must not invoke pytest")

    monkeypatch.setattr(coverage_gate.subprocess, "run", no_pytest)
    warm = coverage_gate.run_coverage(use_cache=True)
    out = capsys.readouterr().out
    assert "2/2 test files reused from cache, 0 executed" in out
    assert warm == cold
    assert unrelated.read_text(encoding="utf-8") == "sentinel"


def test_corrupt_entry_json_and_cov_fragment_fall_back_to_real_run(
    tmp_path, monkeypatch, capsys
):
    _clear_ci(monkeypatch)
    root = _minimal_root(
        tmp_path, {"test_fast_a.py": _FAST_A, "test_fast_b.py": _FAST_B}
    )
    _configure_gate(monkeypatch, root)
    coverage_gate.run_coverage(use_cache=True)
    capsys.readouterr()

    cache_dir = root / ".solocode" / "test-cache"
    entry_files = sorted(cache_dir.glob("*/*.json"))
    assert len(entry_files) == 2
    entry_files[0].write_text("{not json", encoding="utf-8")
    cov_file = entry_files[1].with_name(entry_files[1].name[: -len(".json")] + ".cov.z")
    cov_file.write_bytes(b"not zlib data")

    real_run = coverage_gate.subprocess.run
    calls: list[list[str]] = []

    def counting_run(cmd, **kwargs):
        calls.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(coverage_gate.subprocess, "run", counting_run)
    result = coverage_gate.run_coverage(use_cache=True)
    out = capsys.readouterr().out
    assert result
    assert "[CACHE]" in out
    assert "0/2 test files reused from cache, 2 executed" in out
    assert len(calls) == 1
    joined = " ".join(calls[0])
    assert "tools/test_fast_a.py" in joined
    assert "tools/test_fast_b.py" in joined


def test_zero_test_helper_is_not_stored_and_does_not_force_fallback(
    tmp_path, monkeypatch, capsys
):
    _clear_ci(monkeypatch)
    root = _minimal_root(
        tmp_path,
        {
            "test_fast_a.py": _FAST_A,
            "test_helper.py": "HELPER = 1\n",
        },
    )
    _configure_gate(monkeypatch, root)
    real_run = coverage_gate.subprocess.run
    calls: list[list[str]] = []

    def counting_run(cmd, **kwargs):
        calls.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(coverage_gate.subprocess, "run", counting_run)

    first = coverage_gate.run_coverage(use_cache=True)
    out = capsys.readouterr().out
    assert first
    assert len(calls) == 1
    assert "[CACHE]" in out
    assert "0/1 test files reused from cache, 1 executed" in out
    cache_dir = root / ".solocode" / "test-cache"
    assert len(list(cache_dir.glob("*/*.json"))) == 1

    _write(root / "tools" / "test_fast_b.py", _FAST_B)
    second = coverage_gate.run_coverage(use_cache=True)
    out = capsys.readouterr().out
    assert second
    assert len(calls) == 2
    assert "1/2 test files reused from cache, 1 executed" in out
    second_call = " ".join(calls[1])
    assert "tools/test_helper.py" not in second_call
    assert len(list(cache_dir.glob("*/*.json"))) == 2


def test_enumerate_test_files_skips_test_helpers(tmp_path, monkeypatch):
    root = tmp_path / "enum"
    _write(root / "tools" / "test_real.py", "def test_ok():\n    assert True\n")
    _write(
        root / "tools" / "test_async.py",
        "async def test_ok():\n    assert True\n",
    )
    _write(root / "tools" / "test_class.py", "class TestThing:\n    pass\n")
    _write(root / "tools" / "test_helper.py", "VALUE = 1\n")
    _write(root / "tools" / "test_broken.py", "def broken(:\n")
    _write(root / "tools" / "test_cache.py", "def test_ignored():\n    pass\n")
    monkeypatch.setattr(coverage_gate, "ROOT", root)

    names = {path.name for path in coverage_gate._enumerate_test_files()}

    assert names == {
        "test_real.py",
        "test_async.py",
        "test_class.py",
        "test_broken.py",
    }


def test_missing_fragment_for_a_real_suite_forces_fallback(
    tmp_path, monkeypatch, capsys
):
    _clear_ci(monkeypatch)
    root = _minimal_root(
        tmp_path, {"test_fast_a.py": _FAST_A, "test_fast_b.py": _FAST_B}
    )
    _configure_gate(monkeypatch, root)
    original_split = test_cache.split_coverage_data

    def dropping_split(data_path, statements=None, root=None):
        result = original_split(data_path, statements, root=root)
        if isinstance(result, dict):
            result = dict(result)
            result.pop("tools/test_fast_b.py", None)
        return result

    monkeypatch.setattr(test_cache, "split_coverage_data", dropping_split)
    real_run = coverage_gate.subprocess.run
    calls: list[list[str]] = []

    def counting_run(cmd, **kwargs):
        calls.append(list(cmd))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(coverage_gate.subprocess, "run", counting_run)

    result = coverage_gate.run_coverage(use_cache=True)
    out = capsys.readouterr().out
    assert result
    assert len(calls) == 2
    assert "[CACHE]" not in out
    cache_dir = root / ".solocode" / "test-cache"
    assert not list(cache_dir.glob("*/*.json"))


def test_store_lookup_roundtrip_and_corrupt_artifacts_are_misses(tmp_path):
    fragment = {
        "statements": {"tools/mod.py": 10},
        "executed": {"tools/mod.py": [1, 2, 3]},
    }
    key = "ab" + "0" * 62
    cache_dir = tmp_path / "cache"
    test_cache.store(
        "tools/test_x.py",
        key,
        fragment,
        2,
        duration_s=0.1,
        cache_dir=cache_dir,
    )
    hit = test_cache.lookup("tools/test_x.py", key, cache_dir=cache_dir)
    assert hit is not None
    entry, loaded = hit
    assert entry["schema"] == 3
    assert entry["status"] == "PASS"
    assert loaded["statements"] == fragment["statements"]
    assert loaded["executed"] == fragment["executed"]

    entry_path = cache_dir / key[:2] / f"{key}.json"
    cov_path = cache_dir / key[:2] / f"{key}.cov.z"
    original_entry = entry_path.read_text(encoding="utf-8")
    entry_path.write_text("{not json", encoding="utf-8")
    assert test_cache.lookup("tools/test_x.py", key, cache_dir=cache_dir) is None
    entry_path.write_text(original_entry, encoding="utf-8")
    cov_path.write_bytes(b"not zlib")
    assert test_cache.lookup("tools/test_x.py", key, cache_dir=cache_dir) is None
    cov_path.write_bytes(zlib.compress(b"{bad", 6))
    assert test_cache.lookup("tools/test_x.py", key, cache_dir=cache_dir) is None


def test_every_repo_test_file_has_a_distinct_key():
    test_files = sorted((ROOT / "tools").glob("test_*.py"))
    assert test_files
    test_cache.clear_repo_tree_cache()

    keys = {
        path.relative_to(ROOT).as_posix(): test_cache.key_for(path, root=ROOT)
        for path in test_files
    }

    assert all(key is not None for key in keys.values())
    duplicates = {
        key: [name for name, value in keys.items() if value == key]
        for key in set(keys.values())
        if list(keys.values()).count(key) > 1
    }
    assert duplicates == {}


def test_level_two_dependency_change_changes_the_key(tmp_path):
    root = tmp_path
    _write(
        root / "tools" / "test_dep.py",
        "import level_one\n\n\ndef test_ok():\n    assert level_one.VALUE\n",
    )
    _write(
        root / "tools" / "level_one.py",
        "import level_two\n\nVALUE = level_two.VALUE\n",
    )
    _write(root / "tools" / "level_two.py", "VALUE = 1\n")
    test_path = root / "tools" / "test_dep.py"

    before = test_cache.key_for(test_path, root=root)
    _write(root / "tools" / "level_two.py", "VALUE = 2\n")
    after = test_cache.key_for(test_path, root=root)

    assert before != after


def test_global_input_change_invalidates_every_key(tmp_path):
    root = tmp_path
    _write(root / "pyproject.toml", "[project]\nname = 'x'\n")
    _write(root / "tools" / "conftest.py", "# conftest\n")
    _write(root / ".harness.lock", 'version = "1"\n')
    _write(root / "tools" / "test_a.py", "def test_a():\n    assert True\n")
    _write(root / "tools" / "test_b.py", "def test_b():\n    assert True\n")
    tests = [root / "tools" / "test_a.py", root / "tools" / "test_b.py"]

    for rel in ("pyproject.toml", "tools/conftest.py"):
        before = {path.name: test_cache.key_for(path, root=root) for path in tests}
        target = root / rel
        target.write_text(
            target.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8"
        )
        after = {path.name: test_cache.key_for(path, root=root) for path in tests}
        for name in before:
            assert before[name] != after[name]


def test_ci_env_var_disables_cache_even_with_cache_flag(tmp_path, monkeypatch):
    _clear_ci(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--cache"])
    assert coverage_gate.cache_enabled_for_cli() is True
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert coverage_gate.cache_enabled_for_cli() is False
    monkeypatch.setattr(sys, "argv", ["coverage_gate.py", "--no-cache"])
    assert coverage_gate.cache_enabled_for_cli() is False

    monkeypatch.setattr(
        coverage_gate,
        "_run_cached_whole_suite",
        lambda: pytest.fail("CI must disable the cache"),
    )

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        (tmp_path / "coverage.json").write_text('{"files": {}}', encoding="utf-8")
        return _Proc()

    monkeypatch.setattr(coverage_gate.subprocess, "run", fake_run)
    monkeypatch.setattr(coverage_gate, "ROOT", tmp_path)
    monkeypatch.setattr(coverage_gate, "COVERAGE_FILE", tmp_path / ".coverage")

    assert coverage_gate.run_coverage(use_cache=True) == {}


def test_ci_env_vars_match_checklist_source():
    source = (ROOT / ".github" / "scripts" / "checklist.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    values = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "CI_ENV_VARS"
            for target in node.targets
        ):
            values = ast.literal_eval(node.value)
    assert values is not None
    assert values == test_cache.CI_ENV_VARS


def test_prune_keeps_the_newest_500_entries(tmp_path):
    cache_dir = tmp_path / "cache"
    base_time = 1_700_000_000
    for index in range(505):
        key = f"{index:064x}"
        prefix = cache_dir / key[:2]
        prefix.mkdir(parents=True, exist_ok=True)
        entry_path = prefix / f"{key}.json"
        cov_path = prefix / f"{key}.cov.z"
        entry_path.write_text("{}", encoding="utf-8")
        cov_path.write_bytes(b"x")
        timestamp = base_time + index
        os.utime(entry_path, (timestamp, timestamp))
        os.utime(cov_path, (timestamp, timestamp))

    test_cache.prune(max_entries=500, cache_dir=cache_dir)

    assert len(list(cache_dir.glob("*/*.json"))) == 500
    assert len(list(cache_dir.glob("*/*.cov.z"))) == 500
    for index in range(5):
        key = f"{index:064x}"
        assert not (cache_dir / key[:2] / f"{key}.json").exists()
        assert not (cache_dir / key[:2] / f"{key}.cov.z").exists()
    for index in (5, 504):
        key = f"{index:064x}"
        assert (cache_dir / key[:2] / f"{key}.json").exists()
        assert (cache_dir / key[:2] / f"{key}.cov.z").exists()


def test_decode_numbits_maps_bits_to_line_numbers():
    assert test_cache.decode_numbits(bytes([0x96, 0x03])) == [1, 2, 4, 7, 8, 9]
    assert test_cache.decode_numbits(bytes([0b00000010, 0b00000001])) == [1, 8]
    assert test_cache.decode_numbits(b"") == []


def test_split_filters_traced_lines_to_statement_lines(tmp_path):
    data_path = tmp_path / ".coverage"
    mod = tmp_path / "tools" / "mod.py"
    other = tmp_path / "tools" / "other.py"
    empty = tmp_path / "tools" / "empty.py"
    for path in (mod, other, empty):
        _write(path, "x = 1\n")
    connection = sqlite3.connect(data_path)
    try:
        connection.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
        connection.execute(
            "CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)"
        )
        connection.execute(
            "CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB)"
        )
        for row_id, path in ((1, mod), (2, other), (3, empty)):
            connection.execute(
                "INSERT INTO file (id, path) VALUES (?, ?)", (row_id, str(path))
            )
        connection.execute(
            "INSERT INTO context (id, context) VALUES (1, ?)",
            ("tools/test_mod.py::test_one|run",),
        )
        blob = bytes([0b00111110])  # lines 1..5; 2 and 4 are not statements
        for file_id in (1, 2, 3):
            connection.execute(
                "INSERT INTO line_bits VALUES (?, 1, ?)", (file_id, blob)
            )
        connection.commit()
    finally:
        connection.close()

    statements = {"tools/mod.py": 4, "tools/empty.py": 0}
    statement_lines = {
        "tools/mod.py": {1, 3, 5, 7},
        "tools/empty.py": set(),
    }
    split = test_cache.split_coverage_data(
        data_path, statements, root=tmp_path, statement_lines=statement_lines
    )
    assert split is not None
    executed = split["tools/test_mod.py"]["executed"]
    assert executed == {
        "tools/mod.py": [1, 3, 5],
        "tools/empty.py": [1, 2, 3, 4, 5],
    }
    assert "tools/other.py" not in executed
    files_coverage, overall, _counts = test_cache.merge_fragments(
        [split["tools/test_mod.py"]]
    )
    assert len(executed["tools/mod.py"]) == 3
    assert files_coverage["tools/mod.py"] == 75.0
    assert files_coverage["tools/empty.py"] == 100.0
    assert overall == 75.0


def test_split_canonicalises_multiline_statement_lines(tmp_path):
    """Continuation lines traced by coverage map to the multi-line statement start."""
    data_path = tmp_path / ".coverage"
    source = tmp_path / "tools" / "multi.py"
    _write(
        source,
        "value = (\n    1\n    + 2\n)\n",
    )
    connection = sqlite3.connect(data_path)
    try:
        connection.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
        connection.execute(
            "CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)"
        )
        connection.execute(
            "CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB)"
        )
        connection.execute("INSERT INTO file (id, path) VALUES (1, ?)", (str(source),))
        connection.execute(
            "INSERT INTO context (id, context) VALUES (1, ?)",
            ("tools/test_multi.py::test_one|run",),
        )
        # Continuation lines 2 and 3 were traced; line 1 is the statement start.
        connection.execute(
            "INSERT INTO line_bits VALUES (1, 1, ?)",
            (bytes([0b00001100]),),
        )
        connection.commit()
    finally:
        connection.close()

    statements = {"tools/multi.py": 1}
    statement_lines = {"tools/multi.py": {1}}
    split = test_cache.split_coverage_data(
        data_path, statements, root=tmp_path, statement_lines=statement_lines
    )
    assert split is not None
    executed = split["tools/test_multi.py"]["executed"]
    assert executed == {"tools/multi.py": [1]}
    assert 2 not in executed["tools/multi.py"]
    files_coverage, overall, _counts = test_cache.merge_fragments(
        [split["tools/test_multi.py"]]
    )
    assert files_coverage["tools/multi.py"] == 100.0
    assert overall == 100.0


def test_merge_fragments_unions_lines_and_returns_counts():
    first = {
        "statements": {"a.py": 4, "b.py": 0},
        "executed": {"a.py": [1, 2], "b.py": [1]},
    }
    second = {"statements": {"a.py": 4}, "executed": {"a.py": [2, 3, 4]}}

    files_coverage, overall, counts = test_cache.merge_fragments(
        [first, second], {"tools/test_x.py": 2, "tools/test_zero.py": 0}
    )

    assert files_coverage["a.py"] == 100.0
    assert files_coverage["b.py"] == 100.0
    assert overall == 100.0
    assert counts == {"tools/test_x.py": 2}


def test_merge_fragments_rejects_covered_lines_above_statements():
    fragment = {"statements": {"a.py": 2}, "executed": {"a.py": [1, 2, 3]}}

    with pytest.raises(ValueError, match="exceed"):
        test_cache.merge_fragments([fragment])


def test_repo_wide_and_uncacheable_helpers():
    expected = {
        "test_garden.py",
        "test_security_scan_rules.py",
        "test_deploy.py",
        "test_repo_ignore_rules.py",
        "test_check_lint_budget.py",
        "test_stdlib_only.py",
        "test_text_hygiene.py",
        "test_bypass_claims.py",
    }
    assert expected == test_cache.REPO_WIDE_TEST_FILES
    assert test_cache.is_repo_wide("tools/test_garden.py")
    assert test_cache.is_repo_wide("somewhere/test_deploy.py")
    assert not test_cache.is_repo_wide("tools/test_cache.py")
    assert not test_cache.is_uncacheable("tools/test_garden.py")
    assert not test_cache.is_uncacheable("tools/test_cache.py")


def test_repo_wide_keys_follow_the_repo_tree_and_differ_per_file(tmp_path):
    root = tmp_path / "repo"
    for name in sorted(test_cache.REPO_WIDE_TEST_FILES):
        _write(root / "tools" / name, f"# {name}\n")
    _write(root / "data.txt", "one\n")
    test_cache.clear_repo_tree_cache()

    tree_key = test_cache.repo_tree_key(root)
    assert tree_key is not None
    keys = {}
    for name in sorted(test_cache.REPO_WIDE_TEST_FILES):
        rel = f"tools/{name}"
        key = test_cache.key_for(root / "tools" / name, root=root)
        assert key is not None
        expected = hashlib.sha256(
            "\n".join(["repo-wide", tree_key, rel]).encode("utf-8")
        ).hexdigest()
        assert key == expected
        keys[name] = key
    assert len(set(keys.values())) == len(test_cache.REPO_WIDE_TEST_FILES) == 8

    # Nothing changed -> the same key, even after dropping the memo.
    test_cache.clear_repo_tree_cache()
    assert test_cache.repo_tree_key(root) == tree_key

    # Editing one repo byte changes the tree key and every repo-wide key.
    _write(root / "data.txt", "two\n")
    test_cache.clear_repo_tree_cache()
    edited_tree_key = test_cache.repo_tree_key(root)
    assert edited_tree_key is not None and edited_tree_key != tree_key
    for name, old_key in keys.items():
        rel = f"tools/{name}"
        new_key = test_cache.key_for(root / "tools" / name, root=root)
        assert new_key is not None and new_key != old_key
        expected = hashlib.sha256(
            "\n".join(["repo-wide", edited_tree_key, rel]).encode("utf-8")
        ).hexdigest()
        assert new_key == expected

    # Adding a file changes the tree key too.
    _write(root / "added.txt", "new\n")
    test_cache.clear_repo_tree_cache()
    added_tree_key = test_cache.repo_tree_key(root)
    assert added_tree_key is not None and added_tree_key != edited_tree_key


def test_harness_lock_changes_repo_wide_and_lock_reading_keys_only(tmp_path):
    root = tmp_path / "repo_lock"
    _write(root / ".harness.lock", 'version = "1"\n')
    _write(root / "tools" / "lock_helper.py", 'LOCK = ".harness.lock"\n')
    _write(
        root / "tools" / "test_imports_helper.py",
        "import lock_helper\n\n\ndef test_ok():\n    assert lock_helper.LOCK\n",
    )
    _write(
        root / "tools" / "test_reads_lock.py",
        'def test_lock_ref():\n    assert ".harness.lock"\n',
    )
    _write(
        root / "tools" / "test_independent.py",
        "def test_plain():\n    assert 1 == 1\n",
    )
    _write(root / "tools" / "test_garden.py", _FAST_B)
    test_cache.clear_repo_tree_cache()

    tree_before = test_cache.repo_tree_key(root)
    reads_before = test_cache.key_for(root / "tools" / "test_reads_lock.py", root=root)
    imports_before = test_cache.key_for(
        root / "tools" / "test_imports_helper.py", root=root
    )
    independent_before = test_cache.key_for(
        root / "tools" / "test_independent.py", root=root
    )
    repo_wide_before = test_cache.key_for(root / "tools" / "test_garden.py", root=root)
    assert tree_before is not None
    assert reads_before is not None
    assert imports_before is not None
    assert independent_before is not None
    assert repo_wide_before is not None

    _write(root / ".harness.lock", 'version = "2"\n')
    test_cache.clear_repo_tree_cache()

    tree_after = test_cache.repo_tree_key(root)
    assert tree_after is not None and tree_after != tree_before
    assert (
        test_cache.key_for(root / "tools" / "test_reads_lock.py", root=root)
        != reads_before
    )
    assert (
        test_cache.key_for(root / "tools" / "test_imports_helper.py", root=root)
        == imports_before
    )
    assert (
        test_cache.key_for(root / "tools" / "test_independent.py", root=root)
        == independent_before
    )
    assert (
        test_cache.key_for(root / "tools" / "test_garden.py", root=root)
        != repo_wide_before
    )


def test_repository_keys_cover_lock_only_for_test_files_mentioning_it(monkeypatch):
    test_cache.clear_repo_tree_cache()
    mentioning = ROOT / "tools" / "test_affected_tests.py"
    closure_mentions = ROOT / "tools" / "test_antigravity_delegate.py"
    independent = ROOT / "tools" / "test_meter.py"
    repo_wide = ROOT / "tools" / "test_deploy.py"
    assert b".harness.lock" in mentioning.read_bytes()
    assert b".harness.lock" not in closure_mentions.read_bytes()
    assert any(
        b".harness.lock" in path.read_bytes()
        for path in test_cache.dependency_files(closure_mentions, ROOT)
    )

    tree_before = test_cache.repo_tree_key(ROOT)
    mentioning_before = test_cache.key_for(mentioning, root=ROOT)
    closure_mentions_before = test_cache.key_for(closure_mentions, root=ROOT)
    independent_before = test_cache.key_for(independent, root=ROOT)
    repo_wide_before = test_cache.key_for(repo_wide, root=ROOT)
    assert tree_before is not None
    assert mentioning_before is not None
    assert closure_mentions_before is not None
    assert independent_before is not None
    assert repo_wide_before is not None

    original = test_cache._digest_or_marker

    def fake_digest(path):
        if Path(path).name == ".harness.lock":
            return "sentinel-lock-digest"
        return original(path)

    monkeypatch.setattr(test_cache, "_digest_or_marker", fake_digest)
    test_cache.clear_repo_tree_cache()

    assert test_cache.repo_tree_key(ROOT) != tree_before
    assert test_cache.key_for(mentioning, root=ROOT) != mentioning_before
    assert test_cache.key_for(closure_mentions, root=ROOT) == closure_mentions_before
    assert test_cache.key_for(independent, root=ROOT) == independent_before
    assert test_cache.key_for(repo_wide, root=ROOT) != repo_wide_before


def test_repo_tree_key_ignores_volatile_harness_files(tmp_path):
    root = tmp_path / "repo_volatile"
    _write(root / "tools" / "test_garden.py", _FAST_B)
    _write(root / "data.txt", "stable\n")
    test_cache.clear_repo_tree_cache()
    key = test_cache.repo_tree_key(root)
    assert key is not None

    _write(root / ".harness-tmp" / "tool-output" / "out-1.txt", "noise\n")
    test_cache.clear_repo_tree_cache()
    assert test_cache.repo_tree_key(root) == key

    _write(root / ".harness-tmp" / "tool-output" / "out-1.txt", "noise changed\n")
    test_cache.clear_repo_tree_cache()
    assert test_cache.repo_tree_key(root) == key

    _write(root / "new_doc.md", "new authored file\n")
    test_cache.clear_repo_tree_cache()
    changed = test_cache.repo_tree_key(root)
    assert changed is not None and changed != key


def test_repo_wide_hit_when_unchanged_and_miss_after_tree_change(tmp_path):
    root = tmp_path / "repo_hit"
    name = "test_garden.py"
    _write(root / "tools" / name, _FAST_B)
    _write(root / "data.txt", "one\n")
    test_cache.clear_repo_tree_cache()

    test_path = root / "tools" / name
    key = test_cache.key_for(test_path, root=root)
    assert key is not None
    cache_dir = tmp_path / "cache"
    fragment = {
        "statements": {"tools/mod.py": 1},
        "executed": {"tools/mod.py": [1]},
    }
    test_cache.store(f"tools/{name}", key, fragment, 1, cache_dir=cache_dir)
    assert test_cache.lookup(f"tools/{name}", key, cache_dir=cache_dir) is not None
    assert test_cache.key_for(test_path, root=root) == key

    _write(root / "data.txt", "one changed\n")
    test_cache.clear_repo_tree_cache()
    new_key = test_cache.key_for(test_path, root=root)
    assert new_key is not None and new_key != key
    assert test_cache.lookup(f"tools/{name}", new_key, cache_dir=cache_dir) is None


def test_sysmon_fast_path_merge_matches_context_fragment_merge():
    hit = {
        "statements": {"a.py": 4, "b.py": 2},
        "executed": {"a.py": [1, 2]},
    }
    json_statements = {"a.py": 4, "b.py": 2}
    json_executed = {"a.py": {3}, "b.py": {1}}

    fast_files, fast_overall, _ = test_cache.merge_fragments(
        [hit],
        extra_executed=json_executed,
        extra_statements=json_statements,
    )
    context_fragment = {
        "statements": json_statements,
        "executed": {"a.py": [3], "b.py": [1]},
    }
    context_files, context_overall, _ = test_cache.merge_fragments(
        [hit, context_fragment]
    )

    assert fast_files == context_files
    assert fast_overall == context_overall
    assert fast_files["a.py"] == 75.0
    assert fast_files["b.py"] == 50.0
    assert fast_overall == 66.67


def test_filter_stale_fragments_drops_mismatched_statement_counts():
    stale_hit = {
        "statements": {"target.py": 2, "other.py": 4},
        "executed": {"target.py": [10, 20], "other.py": [1, 2]},
    }
    fresh_fragment = {
        "statements": {"target.py": 3, "other.py": 4},
        "executed": {"target.py": [1, 2, 3], "other.py": [3]},
    }
    current_statements = {"target.py": 3, "other.py": 4}

    cleaned_hits = test_cache.filter_stale_fragments([stale_hit], current_statements)
    files_coverage, overall, _ = test_cache.merge_fragments(
        cleaned_hits + [fresh_fragment]
    )

    assert files_coverage["target.py"] == 100.0
    assert files_coverage["other.py"] == 75.0
    assert overall == 85.71


def test_affected_tests_literal_dynamic_loaders_and_has_dynamic_import(tmp_path):
    from tools import affected_tests

    static_file = tmp_path / "static_mod.py"
    static_file.write_text(
        "import importlib\n"
        'importlib.import_module("tools.router")\n'
        'load_sibling("meter")\n'
        '_load_sibling("log_miner")\n',
        encoding="utf-8",
    )
    deps = affected_tests._dependencies_uncached(static_file)
    assert {"router", "meter", "log_miner"} <= deps
    assert affected_tests.has_dynamic_import(static_file) is False

    dyn_file = tmp_path / "dyn_mod.py"
    dyn_file.write_text(
        "import importlib\ndef load(name):\n    return importlib.import_module(name)\n",
        encoding="utf-8",
    )
    assert affected_tests.has_dynamic_import(dyn_file) is True


def test_key_for_dynamic_import_uses_repo_tree_key_without_memoization(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    test_file = tools / "test_dyn.py"
    test_file.write_text(
        "import importlib\n"
        "def test_x(name='router'):\n"
        "    importlib.import_module(name)\n",
        encoding="utf-8",
    )
    unrelated = tmp_path / "notes.txt"
    unrelated.write_text("v1", encoding="utf-8")

    k1 = test_cache.key_for(test_file, root=tmp_path)
    unrelated.write_text("v2", encoding="utf-8")
    k2 = test_cache.key_for(test_file, root=tmp_path)

    assert k1 is not None and k2 is not None
    assert k1 != k2


def test_runtime_solocode_and_coverage_do_not_bust_repo_tree_key_while_prod_edit_does(
    tmp_path,
):
    tools = tmp_path / "tools"
    tools.mkdir()
    prod = tools / "mod.py"
    prod.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = tools / "test_mod.py"
    test_file.write_text(
        "from tools import mod\ndef test_x(): assert mod.VALUE == 1\n", encoding="utf-8"
    )

    # Runtime artifacts under .solocode/ and .coverage must not change repo_tree_key
    k1 = test_cache.repo_tree_key(root=tmp_path)
    (tmp_path / ".solocode" / "test-cache").mkdir(parents=True)
    (tmp_path / ".solocode" / "test-cache" / "entry.json").write_text(
        "{}", encoding="utf-8"
    )
    (tmp_path / ".coverage.123").write_text("data", encoding="utf-8")
    k2 = test_cache.repo_tree_key(root=tmp_path)
    assert k1 == k2

    # Editing a production module must always invalidate key_for(test_file)
    tk1 = test_cache.key_for(test_file, root=tmp_path)
    prod.write_text("VALUE = 2\n", encoding="utf-8")
    tk2 = test_cache.key_for(test_file, root=tmp_path)
    assert tk1 != tk2
