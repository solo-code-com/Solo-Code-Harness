#!/usr/bin/env python3
"""Dead-code audit -- module-level definitions with no textual references.

Scans every non-test module under ``tools/`` and ``.github/scripts/`` for
module-level functions, classes and assignments, then searches the repository
text for word-boundary occurrences of each name. Definitions with no
occurrence outside their own definition line are reported as dead candidates;
names referenced only inside their defining module are reported separately as
self-only names worth review.

Entry points (``main``, ``build_parser`` and anything referenced from an
``if __name__ == "__main__":`` guard), dunder names and pytest fixtures are
never reported as dead.

Usage:
    python tools/dead_code_audit.py [root] [--json]
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFINITION_DIRS = ("tools", ".github/scripts")
DEFINITION_FILES_EXCLUDED = frozenset({"conftest.py", "_delegate_test_helpers.py"})

REFERENCE_DIRS = (
    "tools",
    ".github/scripts",
    ".kilo",
    ".opencode",
    ".gemini",
    "contracts",
    "integrations",
    "docs",
)
REFERENCE_FILES = ("Makefile", "verify.sh", "pyproject.toml")
MIRROR_DIRS = (".opencode", ".gemini")

SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        ".solocode",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".harness-tmp",
        "node_modules",
    }
)

ENTRY_NAMES = frozenset({"main", "build_parser"})
FRAMEWORK_NAMES = frozenset({"pytest_plugins", "pytestmark"})
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _is_test_module(name: str) -> bool:
    """Whether a module is test support code whose definitions are not audited."""
    return name.startswith("test_") or name in DEFINITION_FILES_EXCLUDED


def _is_dunder(name: str) -> bool:
    """Whether a name is a Python dunder (injected or protocol-provided)."""
    return name.startswith("__") and name.endswith("__")


def _definition_files(root: Path) -> list[Path]:
    """Non-test Python files directly under the audited definition dirs."""
    files: list[Path] = []
    for rel_dir in DEFINITION_DIRS:
        directory = root / rel_dir
        if directory.is_dir():
            files.extend(
                path
                for path in sorted(directory.glob("*.py"))
                if not _is_test_module(path.name)
            )
    return files


def _is_fixture(node: ast.AST) -> bool:
    """Whether a function is decorated as a pytest fixture."""
    for decorator in getattr(node, "decorator_list", ()):
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == "fixture":
            return True
        if isinstance(target, ast.Name) and target.id == "fixture":
            return True
    return False


def _is_main_guard(node: ast.AST) -> bool:
    """Whether a test expression is ``__name__ == "__main__"`` (either order)."""
    if not isinstance(node, ast.Compare):
        return False
    if not isinstance(node.ops[0], ast.Eq):
        return False
    sides = [node.left, *node.comparators]
    has_name = any(isinstance(s, ast.Name) and s.id == "__name__" for s in sides)
    has_main = any(isinstance(s, ast.Constant) and s.value == "__main__" for s in sides)
    return has_name and has_main


def _guard_references(tree: ast.Module) -> set[str]:
    """Names referenced inside top-level ``__main__`` guard blocks."""
    names: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.If) and _is_main_guard(stmt.test):
            for child in stmt.body:
                for node in ast.walk(child):
                    if isinstance(node, ast.Name):
                        names.add(node.id)
    return names


def _module_statements(statements: list[ast.stmt]):
    """Yield module-level statements, descending into if/try/with blocks."""
    for stmt in statements:
        yield stmt
        if isinstance(stmt, ast.If):
            yield from _module_statements(stmt.body)
            yield from _module_statements(stmt.orelse)
        elif isinstance(stmt, ast.Try):
            yield from _module_statements(stmt.body)
            for handler in stmt.handlers:
                yield from _module_statements(handler.body)
            yield from _module_statements(stmt.orelse)
            yield from _module_statements(stmt.finalbody)
        elif isinstance(stmt, ast.With):
            yield from _module_statements(stmt.body)


def _target_names(target: ast.AST) -> list[str]:
    """Names bound by an assignment target (including tuple/list unpacking)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple | ast.List):
        names: list[str] = []
        for element in target.elts:
            names.extend(_target_names(element))
        return names
    return []


def _definitions_in(tree: ast.Module, rel: str) -> list[dict]:
    """Extract audited module-level definitions from one parsed module."""
    definitions: list[dict] = []
    for stmt in _module_statements(tree.body):
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            if _is_fixture(stmt):
                continue
            definitions.append(
                {
                    "name": stmt.name,
                    "file": rel,
                    "line": stmt.lineno,
                    "kind": "function",
                }
            )
        elif isinstance(stmt, ast.ClassDef):
            definitions.append(
                {
                    "name": stmt.name,
                    "file": rel,
                    "line": stmt.lineno,
                    "kind": "class",
                }
            )
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                for name in _target_names(target):
                    definitions.append(
                        {
                            "name": name,
                            "file": rel,
                            "line": stmt.lineno,
                            "kind": "constant",
                        }
                    )
        elif isinstance(stmt, ast.AnnAssign):
            for name in _target_names(stmt.target):
                definitions.append(
                    {
                        "name": name,
                        "file": rel,
                        "line": stmt.lineno,
                        "kind": "constant",
                    }
                )
    return [
        definition
        for definition in definitions
        if not _is_dunder(definition["name"])
        and definition["name"] not in FRAMEWORK_NAMES
    ]


def _load_definitions(
    root: Path, errors: list[dict]
) -> tuple[list[dict], dict[str, set[str]]]:
    """Parse definition files; collect parse/read errors instead of crashing."""
    definitions: list[dict] = []
    guard_names: dict[str, set[str]] = {}
    for path in _definition_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8-sig")
            tree = ast.parse(text, filename=str(path))
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            errors.append({"file": rel, "error": str(exc)})
            continue
        guard_names[rel] = _guard_references(tree)
        definitions.extend(_definitions_in(tree, rel))
    return definitions, guard_names


def _iter_reference_files(root: Path) -> list[Path]:
    """All text files whose identifiers count as references, deterministically."""
    files: list[Path] = []
    for rel_dir in REFERENCE_DIRS:
        directory = root / rel_dir
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            parts = path.relative_to(root).parts
            if any(part in SKIP_DIR_NAMES for part in parts):
                continue
            files.append(path)
    for name in REFERENCE_FILES:
        path = root / name
        if path.is_file():
            files.append(path)
    for path in sorted(root.glob("*.md")):
        if path.is_file():
            files.append(path)
    return files


def _scan_references(
    root: Path, names: set[str], errors: list[dict]
) -> dict[str, dict[tuple[str, int], int]]:
    """Count word-boundary occurrences of each name as {(file, line): count}."""
    found: dict[str, dict[tuple[str, int], int]] = {name: {} for name in names}
    for path in _iter_reference_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            data = path.read_bytes()
        except OSError as exc:
            errors.append({"file": rel, "error": str(exc)})
            continue
        if b"\x00" in data[:1024]:
            continue
        text = data.decode("utf-8-sig", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in IDENTIFIER.finditer(line):
                token = match.group(0)
                if token not in names:
                    continue
                bucket = found[token]
                key = (rel, lineno)
                bucket[key] = bucket.get(key, 0) + 1
    return found


def _is_mirror_path(rel: str) -> bool:
    """Whether a repo-relative path lives in a generated mirror directory."""
    return rel.split("/", 1)[0] in MIRROR_DIRS


def _record_key(record: dict) -> tuple[str, int, str, str]:
    return (record["file"], record["line"], record["name"], record["kind"])


def _classify(
    definitions: list[dict],
    guard_names: dict[str, set[str]],
    found: dict[str, dict[tuple[str, int], int]],
) -> dict:
    """Sort every definition into dead, self-only, entry point or referenced."""
    dead: list[dict] = []
    self_only: list[dict] = []
    referenced: list[dict] = []
    entry_points: list[dict] = []
    for definition in definitions:
        name = definition["name"]
        file = definition["file"]
        line = definition["line"]
        record = {
            "name": name,
            "file": file,
            "line": line,
            "kind": definition["kind"],
        }
        if name in ENTRY_NAMES:
            entry_points.append({**record, "reason": "name"})
            continue
        if name in guard_names.get(file, set()):
            entry_points.append({**record, "reason": "main-guard"})
            continue
        counts = dict(found.get(name, {}))
        def_key = (file, line)
        own = counts.get(def_key, 0) - 1
        if own > 0:
            counts[def_key] = own
        else:
            counts.pop(def_key, None)
        if not counts:
            dead.append(record)
            continue
        files = {rel for (rel, _lineno), count in counts.items() if count > 0}
        if files == {file}:
            self_only.append(record)
            continue
        outside = files - {file}
        mirror_only = bool(outside) and all(_is_mirror_path(rel) for rel in outside)
        referenced.append(
            {**record, "file_count": len(files), "mirror_only": mirror_only}
        )
    return {
        "dead": sorted(dead, key=_record_key),
        "self_only": sorted(self_only, key=_record_key),
        "entry_points": sorted(entry_points, key=_record_key),
        "referenced": sorted(referenced, key=_record_key),
    }


def audit(root: Path) -> dict:
    """Run the dead-code audit on ``root`` and return the full JSON-ready report."""
    errors: list[dict] = []
    definitions, guard_names = _load_definitions(root, errors)
    names = {definition["name"] for definition in definitions}
    found = _scan_references(root, names, errors)
    result = _classify(definitions, guard_names, found)
    unique_errors = sorted(
        {(error["file"], error["error"]): error for error in errors}.values(),
        key=lambda error: (error["file"], error["error"]),
    )
    result["errors"] = unique_errors
    return result


def _format_group(title: str, items: list[dict]) -> list[str]:
    lines = [f"{title}:"]
    if not items:
        lines.append("  (none)")
        return lines
    grouped: dict[str, list[str]] = {}
    for item in items:
        grouped.setdefault(item["file"], []).append(
            f"{item['name']} ({item['kind']}, line {item['line']})"
        )
    for file in sorted(grouped):
        lines.append(f"  {file}: {', '.join(grouped[file])}")
    return lines


def format_report(result: dict) -> str:
    """Render the concise human-readable report."""
    referenced = result["referenced"]
    mirror_only = [item for item in referenced if item.get("mirror_only")]
    errors = result.get("errors", [])
    lines = [
        f"dead candidates: {len(result['dead'])}",
        f"self-only: {len(result['self_only'])}",
        f"referenced: {len(referenced)} ({len(mirror_only)} mirror-only)",
        f"entry points: {len(result['entry_points'])}",
    ]
    if errors:
        lines.append(f"errors: {len(errors)}")
    lines.append("")
    lines.extend(_format_group("Dead candidates", result["dead"]))
    lines.append("")
    lines.extend(_format_group("Self-only names", result["self_only"]))
    lines.append("")
    lines.extend(_format_group("Mirror-only references", mirror_only))
    if errors:
        lines.append("")
        lines.append("Errors:")
        lines.extend(f"  {error['file']}: {error['error']}" for error in errors)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: print the report or JSON and always exit 0."""
    parser = argparse.ArgumentParser(
        description="audit module-level definitions for dead-code candidates"
    )
    parser.add_argument("root", nargs="?", default=str(ROOT), help="repository root")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    args = parser.parse_args(argv)
    result = audit(Path(args.root))
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(format_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
