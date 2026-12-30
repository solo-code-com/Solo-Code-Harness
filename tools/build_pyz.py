#!/usr/bin/env python3
"""Build the single-file `solocode.pyz` executable using stdlib `zipapp`.

Packages production Python modules from `tools/`, configuration files from
`tools/config/`, and core governance scripts from `.github/scripts/` into a
single compressed zipapp archive (default `.solocode/dist/solocode.pyz`).

Never writes a binary archive into tracked git directories.

Stdlib-only (SPEC §4).

Usage:
    python tools/build_pyz.py
    python tools/build_pyz.py --output /path/to/solocode.pyz
    python tools/build_pyz.py --check
"""

from __future__ import annotations

import argparse
import ast
import shutil
import subprocess
import sys
import tempfile
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / ".solocode" / "dist" / "solocode.pyz"
MAX_SIZE_BYTES = 400 * 1024  # 400 KB target ceiling

ENTRY_TOOL_MODULES = (
    "__init__.py",
    "__main__.py",
    "_common.py",
    "_version.py",
    "guard_hook.py",
    "post_run_checks.py",
    "restore.py",
    "retention.py",
    "router.py",
    "meter.py",
    "log_miner.py",
    "context_pack.py",
    "decision_check.py",
    "mailbox.py",
    "evolve_loop.py",
)

EXCLUDED_TOOL_FILES = frozenset(
    {
        "mutate_security.py",
        "fuzz_guard_parity.py",
        "dead_code_audit.py",
        "build_pyz.py",
        "_delegate_core.py",
    }
)

GITHUB_SCRIPTS = (
    "security_scan.py",
    "boundary_audit.py",
    "check_skips.py",
    "checklist.py",
)

ROOT_MAIN_STUB = """\
import sys
from tools.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
"""


def _local_imports(py_file: Path, available: set[str]) -> set[str]:
    """Return sibling module stems referenced by AST imports or load_sibling calls."""
    try:
        tree = ast.parse(py_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return set()
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.split(".", 1)[0]
                if head in available:
                    found.add(head)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "tools":
                for alias in node.names:
                    if alias.name in available:
                        found.add(alias.name)
            elif mod.startswith("tools."):
                stem = mod.split(".", 2)[1]
                if stem in available:
                    found.add(stem)
            else:
                head = mod.split(".", 1)[0]
                if head in available:
                    found.add(head)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute | ast.Name)
            and (
                (
                    isinstance(node.func, ast.Name)
                    and node.func.id in ("load_sibling", "_load_sibling")
                )
                or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("load_sibling", "_load_sibling")
                )
            )
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value in available
        ):
            found.add(node.args[0].value)
    return found


def _is_included_tool(path: Path) -> bool:
    name = path.name
    if not path.is_file() or not name.endswith(".py"):
        return False
    if name.startswith(("test_", "bench_", "benchmark_")):
        return False
    return name not in EXCLUDED_TOOL_FILES


def collect_sources(root: Path = ROOT) -> tuple[list[Path], list[Path], list[Path]]:
    """Return (tool_modules, config_files, github_scripts) via import closure."""
    tools_dir = root / "tools"
    candidates = {p.stem: p for p in tools_dir.iterdir() if _is_included_tool(p)}
    available = set(candidates)
    selected: set[str] = set()
    queue = [
        Path(name).stem for name in ENTRY_TOOL_MODULES if Path(name).stem in available
    ]
    while queue:
        stem = queue.pop()
        if stem in selected:
            continue
        selected.add(stem)
        for dep in _local_imports(candidates[stem], available):
            if dep not in selected:
                queue.append(dep)
    tool_modules = sorted(candidates[stem] for stem in selected)
    config_dir = tools_dir / "config"
    config_files = (
        sorted(p for p in config_dir.iterdir() if p.is_file())
        if config_dir.is_dir()
        else []
    )
    scripts_dir = root / ".github" / "scripts"
    github_scripts = [
        scripts_dir / name for name in GITHUB_SCRIPTS if (scripts_dir / name).is_file()
    ]
    return tool_modules, config_files, github_scripts


def build_pyz(
    output: Path = DEFAULT_OUTPUT,
    *,
    root: Path = ROOT,
    compressed: bool = True,
) -> dict[str, object]:
    """Assemble `solocode.pyz` at `output` and return build metadata."""
    tool_modules, config_files, github_scripts = collect_sources(root)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)

    staging = Path(tempfile.mkdtemp(prefix="solocode-pyz-"))
    try:
        pkg_tools = staging / "tools"
        pkg_config = pkg_tools / "config"
        pkg_scripts = staging / "_github_scripts"
        pkg_tools.mkdir(parents=True)
        pkg_config.mkdir(parents=True)
        pkg_scripts.mkdir(parents=True)

        for src in tool_modules:
            shutil.copy2(src, pkg_tools / src.name)
        if not (pkg_tools / "__init__.py").is_file():
            (pkg_tools / "__init__.py").write_text("", encoding="utf-8")

        for cfg in config_files:
            shutil.copy2(cfg, pkg_config / cfg.name)

        (pkg_scripts / "__init__.py").write_text("", encoding="utf-8")
        for script in github_scripts:
            shutil.copy2(script, pkg_scripts / script.name)

        (staging / "__main__.py").write_text(ROOT_MAIN_STUB, encoding="utf-8")

        zipapp.create_archive(
            staging,
            target=output,
            interpreter="/usr/bin/env python3",
            compressed=compressed,
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    size_bytes = output.stat().st_size
    return {
        "output": str(output),
        "size_bytes": size_bytes,
        "size_kb": round(size_bytes / 1024.0, 2),
        "tool_modules": len(tool_modules),
        "config_files": len(config_files),
        "github_scripts": len(github_scripts),
        "total_files": len(tool_modules) + len(config_files) + len(github_scripts),
    }


def check_pyz(
    archive: Path,
    *,
    max_bytes: int = MAX_SIZE_BYTES,
) -> tuple[bool, list[str]]:
    """Verify `archive` exists, fits under `max_bytes`, and answers `--help`."""
    errors: list[str] = []
    if not archive.is_file():
        return False, [f"archive not found: {archive}"]
    size = archive.stat().st_size
    if size > max_bytes:
        errors.append(
            f"archive too large: {size} bytes ({size / 1024.0:.2f} KB) > "
            f"{max_bytes / 1024.0:.0f} KB"
        )
    with tempfile.TemporaryDirectory(prefix="solocode-pyz-check-") as tmp:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, str(archive.resolve()), "--help"],
            cwd=tmp,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        router_proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                sys.executable,
                str(archive.resolve()),
                "router",
                "fix login",
                "--dry-run",
            ],
            cwd=tmp,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    if proc.returncode != 0:
        errors.append(f"--help exited {proc.returncode}: {proc.stderr.strip()}")
    if "usage: solocode.pyz" not in proc.stdout:
        errors.append("--help output missing usage header")
    if router_proc.returncode != 0:
        errors.append(
            f"router exited {router_proc.returncode}: {router_proc.stderr.strip()}"
        )
    if "model-roles:unreadable" in router_proc.stdout:
        errors.append("router reported model-roles:unreadable inside zipapp")
    return not errors, errors


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build the single-file solocode.pyz zipapp executable."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Destination path for solocode.pyz (default: .solocode/dist/solocode.pyz).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify archive size (< 400 KB) and run `--help` in an isolated temp dir.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    meta = build_pyz(args.output)
    print(
        f"[OK] Built {meta['output']} — {meta['size_kb']} KB "
        f"({meta['tool_modules']} tool modules, {meta['config_files']} configs, "
        f"{meta['github_scripts']} scripts, {meta['total_files']} total)"
    )
    if args.check:
        ok, errors = check_pyz(args.output)
        if not ok:
            for err in errors:
                print(f"[FAIL] {err}", file=sys.stderr)
            return 1
        print(
            f"[OK] Check passed: {meta['size_kb']} KB < "
            f"{MAX_SIZE_BYTES // 1024} KB and `--help` succeeded"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
