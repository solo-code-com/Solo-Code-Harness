#!/usr/bin/env python3
"""Tests for tools/dead_code_audit.py -- the dead-code reference audit.

Each test builds a tiny temporary repository with tools/, .github/scripts/ or a
reference directory and runs the real audit over it. They pin the
classification boundaries: cross-file references keep a definition alive,
module-only references surface as self-only, entry points are never dead, and
scope exclusions (dunders, fixtures, test modules) stay silent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import dead_code_audit as audit_mod  # noqa: E402


def _write(root: Path, rel: str, content: str) -> Path:
    """Write a file into the mini repo and return its path."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _names(items: list[dict]) -> set[str]:
    return {item["name"] for item in items}


def _all_names(result: dict) -> set[str]:
    return (
        _names(result["dead"])
        | _names(result["self_only"])
        | _names(result["referenced"])
        | _names(result["entry_points"])
    )


def test_function_referenced_from_another_file_is_not_dead(tmp_path):
    _write(tmp_path, "tools/a.py", "def helper():\n    return 1\n")
    _write(tmp_path, "tools/b.py", "VALUE = helper()\n")

    result = audit_mod.audit(tmp_path)

    assert "helper" not in _names(result["dead"])
    refs = {item["name"]: item for item in result["referenced"]}
    assert refs["helper"]["file_count"] == 1
    assert refs["helper"]["mirror_only"] is False


def test_unreferenced_function_is_dead(tmp_path):
    _write(tmp_path, "tools/a.py", "def orphan():\n    return 1\n")

    result = audit_mod.audit(tmp_path)

    assert _names(result["dead"]) == {"orphan"}


def test_class_method_is_not_a_module_level_definition(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        "class Thing:\n    def method(self):\n        return 1\n",
    )

    result = audit_mod.audit(tmp_path)

    assert "method" not in _all_names(result)
    assert "Thing" in _names(result["dead"])


def test_constant_used_only_in_own_module_is_self_only(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        "LIMIT = 3\n\n\ndef read_limit():\n    return LIMIT + 1\n",
    )

    result = audit_mod.audit(tmp_path)

    assert _names(result["self_only"]) == {"LIMIT"}
    assert _names(result["dead"]) == {"read_limit"}


def test_same_line_self_reference_stays_self_only(tmp_path):
    _write(tmp_path, "tools/a.py", "SELF = SELF + 1\n")

    result = audit_mod.audit(tmp_path)

    assert _names(result["self_only"]) == {"SELF"}


def test_main_build_parser_and_main_guard_targets_are_entry_points(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        "def main():\n"
        "    return 0\n\n\n"
        "def build_parser():\n"
        "    return None\n\n\n"
        "def run():\n"
        "    return 1\n\n\n"
        'if __name__ == "__main__":\n'
        "    run()\n"
        "    raise SystemExit(main())\n",
    )

    result = audit_mod.audit(tmp_path)

    assert _names(result["entry_points"]) == {"main", "build_parser", "run"}
    reasons = {item["name"]: item["reason"] for item in result["entry_points"]}
    assert reasons == {
        "main": "name",
        "build_parser": "name",
        "run": "main-guard",
    }
    assert result["dead"] == []


def test_reversed_main_guard_is_recognized(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        'def run():\n    return 1\n\n\nif "__main__" == __name__:\n    run()\n',
    )

    result = audit_mod.audit(tmp_path)

    assert _names(result["entry_points"]) == {"run"}


def test_dunder_framework_fixture_and_test_files_are_not_reported(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        "def __wrapped__():\n"
        "    return 1\n\n\n"
        'pytest_plugins = ["demo"]\n'
        "pytestmark = []\n\n\n"
        "def wrap(fn):\n"
        "    return fn\n\n\n"
        "@wrap\n"
        "def decorated():\n"
        "    return 1\n\n\n"
        "@fixture\n"
        "def named_fixture():\n"
        "    return 2\n",
    )
    _write(tmp_path, "tools/test_a.py", "def orphan_in_test():\n    return 1\n")
    _write(tmp_path, "tools/conftest.py", "def conftest_helper():\n    return 1\n")
    _write(
        tmp_path,
        "tools/_delegate_test_helpers.py",
        "def helper():\n    return 1\n",
    )

    result = audit_mod.audit(tmp_path)

    assert "decorated" in _names(result["dead"])
    assert "wrap" in _names(result["self_only"])
    for excluded in (
        "__wrapped__",
        "pytest_plugins",
        "pytestmark",
        "named_fixture",
        "orphan_in_test",
        "conftest_helper",
        "helper",
    ):
        assert excluded not in _all_names(result)


def test_pytest_fixture_attribute_and_call_decorators_are_skipped(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        "import pytest\n\n\n"
        "@pytest.fixture\n"
        "def client():\n"
        "    return 1\n\n\n"
        '@pytest.fixture(scope="module")\n'
        "def db():\n"
        "    return 2\n",
    )

    result = audit_mod.audit(tmp_path)

    assert "client" not in _all_names(result)
    assert "db" not in _all_names(result)


def test_reference_only_from_mirror_directory_is_flagged(tmp_path):
    _write(tmp_path, "tools/a.py", "def mirrored():\n    return 1\n")
    _write(
        tmp_path,
        ".gemini/antigravity/skills/demo/SKILL.md",
        "Call mirrored() here.\n",
    )

    result = audit_mod.audit(tmp_path)

    refs = {item["name"]: item for item in result["referenced"]}
    assert refs["mirrored"]["mirror_only"] is True
    text = audit_mod.format_report(result)
    assert "1 mirror-only" in text
    assert "tools/a.py: mirrored" in text


def test_reference_from_source_tree_and_mirror_is_not_mirror_only(tmp_path):
    _write(tmp_path, "tools/a.py", "def shared():\n    return 1\n")
    _write(tmp_path, ".opencode/skills/demo/SKILL.md", "shared\n")
    _write(tmp_path, "docs/design.md", "shared()\n")

    result = audit_mod.audit(tmp_path)

    refs = {item["name"]: item for item in result["referenced"]}
    assert refs["shared"]["mirror_only"] is False
    assert refs["shared"]["file_count"] == 2


def test_module_level_definitions_inside_blocks_and_assignment_forms(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        "if True:\n"
        "    def conditional():\n"
        "        return 1\n"
        "else:\n"
        "    def conditional_else():\n"
        "        return 2\n\n"
        "try:\n"
        "    try_value = 1\n"
        "except ValueError:\n"
        "    handler_value = 2\n"
        "else:\n"
        "    else_value = 3\n"
        "finally:\n"
        "    final_value = 4\n\n"
        "async def async_function():\n"
        "    return 5\n\n"
        'with open("x"):\n'
        "    def inside_with():\n"
        "        return 6\n\n"
        'if __name__ != "__main__":\n'
        "    def not_main_guard():\n"
        "        return 7\n\n"
        'if __name__ == "other":\n'
        "    def wrong_main_value():\n"
        "        return 8\n\n"
        'if "x" == "__main__":\n'
        "    def no_name_side():\n"
        "        return 9\n\n"
        "TYPED: int = 7\n"
        "PAIR, OTHER = 1, 2\n"
        "[LIST_A, LIST_B] = 3, 4\n"
        "FIRST = SECOND = 5\n"
        "attribute_target = object()\n"
        "attribute_target.attr = 6\n",
    )

    result = audit_mod.audit(tmp_path)

    dead = _names(result["dead"])
    expected = {
        "conditional",
        "conditional_else",
        "try_value",
        "handler_value",
        "else_value",
        "final_value",
        "async_function",
        "inside_with",
        "not_main_guard",
        "wrong_main_value",
        "no_name_side",
        "TYPED",
        "PAIR",
        "OTHER",
        "LIST_A",
        "LIST_B",
        "FIRST",
        "SECOND",
    }
    assert expected <= dead
    assert "attr" not in dead
    assert "attribute_target" in _names(result["self_only"])
    assert result["entry_points"] == []


def test_unparsable_definition_file_is_reported(tmp_path):
    _write(tmp_path, "tools/broken.py", "def broken(:\n")

    result = audit_mod.audit(tmp_path)

    assert result["dead"] == []
    assert len(result["errors"]) == 1
    assert result["errors"][0]["file"] == "tools/broken.py"
    assert result["errors"][0]["error"]


def test_unreadable_definition_file_is_reported(tmp_path, monkeypatch):
    _write(tmp_path, "tools/bad.py", "def f():\n    return 1\n")
    original = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self.name == "bad.py":
            raise OSError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    result = audit_mod.audit(tmp_path)

    assert len(result["errors"]) == 1
    assert result["errors"][0]["file"] == "tools/bad.py"
    assert "denied" in result["errors"][0]["error"]


def test_unreadable_reference_file_is_reported(tmp_path, monkeypatch):
    _write(tmp_path, "tools/a.py", "VALUE = 1\n")
    _write(tmp_path, "docs/notes.md", "VALUE\n")
    original = Path.read_bytes

    def fake_read_bytes(self):
        if self.name == "notes.md":
            raise OSError("locked")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    result = audit_mod.audit(tmp_path)

    assert any(error["file"] == "docs/notes.md" for error in result["errors"])


def test_binary_files_and_skip_dirs_do_not_count_as_references(tmp_path):
    _write(tmp_path, "tools/a.py", "def needle():\n    return 1\n")
    (tmp_path / "tools" / "blob.bin").write_bytes(b"needle\x00binary")
    _write(tmp_path, "tools/node_modules/pkg/index.js", "needle()\n")
    _write(tmp_path, "README.md", "# docs\nneedle\n")

    result = audit_mod.audit(tmp_path)

    refs = {item["name"]: item for item in result["referenced"]}
    assert refs["needle"]["file_count"] == 1


def test_reference_files_and_root_markdown_count(tmp_path):
    _write(
        tmp_path,
        "tools/a.py",
        "def from_make():\n"
        "    return 1\n\n\n"
        "def from_verify():\n"
        "    return 2\n\n\n"
        "def from_pyproject():\n"
        "    return 3\n",
    )
    _write(tmp_path, "Makefile", "from_make:\n\techo hi\n")
    _write(tmp_path, "verify.sh", "from_verify\n")
    _write(tmp_path, "pyproject.toml", "name = 'from_pyproject'\n")
    _write(tmp_path, "README.md", "from_make\n")

    result = audit_mod.audit(tmp_path)

    refs = {item["name"]: item for item in result["referenced"]}
    assert set(refs) == {"from_make", "from_verify", "from_pyproject"}


def test_github_scripts_definitions_are_scanned(tmp_path):
    _write(
        tmp_path,
        ".github/scripts/helper.py",
        "def script_dead():\n    return 1\n",
    )

    result = audit_mod.audit(tmp_path)

    assert _names(result["dead"]) == {"script_dead"}
    assert result["dead"][0]["file"] == ".github/scripts/helper.py"


def test_json_output_has_documented_keys(tmp_path, capsys):
    _write(
        tmp_path,
        "tools/a.py",
        "def dead_one():\n    return 1\n\n\nLIMIT = 2\n",
    )

    assert audit_mod.main([str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {"dead", "self_only", "entry_points", "referenced"} <= set(payload)
    assert _names(payload["dead"]) == {"dead_one", "LIMIT"}


def test_text_report_prints_counts_and_per_file_lists(tmp_path, capsys):
    _write(
        tmp_path,
        "tools/a.py",
        "def dead_one():\n"
        "    return 1\n\n\n"
        "LIMIT = 2\n\n\n"
        "def read_limit():\n"
        "    return LIMIT\n",
    )

    assert audit_mod.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "dead candidates: 2" in out
    assert "self-only: 1" in out
    assert "tools/a.py: dead_one (function, line 1)" in out
    assert "Self-only names:" in out


def test_empty_root_has_empty_lists_and_clean_report(tmp_path, capsys):
    result = audit_mod.audit(tmp_path)

    assert result["dead"] == []
    assert result["self_only"] == []
    assert result["referenced"] == []
    assert result["entry_points"] == []
    assert result["errors"] == []

    assert audit_mod.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "(none)" in out
    assert "dead candidates: 0" in out


def test_report_lists_errors(tmp_path, capsys):
    _write(tmp_path, "tools/broken.py", "def broken(:\n")

    assert audit_mod.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "errors: 1" in out
    assert "tools/broken.py:" in out
