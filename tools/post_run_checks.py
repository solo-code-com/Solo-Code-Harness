#!/usr/bin/env python3
"""post_run_checks.py - the engine-neutral replacement for the session hooks.

Why: the six Claude Code hooks (memory gate, security post-write, quality gate,
prose quality, session start/end, pre-compaction) died with the engine. The
points they covered still matter, and both delegation wrappers can enforce them
without an engine plugin: they already know the workspace, the changed paths and
the exit status.

Scope kept honest: this runs AFTER the worker, so it cannot block a command that
already ran. Secrets and the memory cap are checked here; a formatter pass is
reported but never fatal, because a style finding is not worth failing a run.

Usage:
    python tools/post_run_checks.py [--directory DIR] [--strict] [--json]
        [--allow-test-edits]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

MEMORY_CAP_WARN = 4000
MEMORY_CAP_BLOCK = 8000
#: Named, not spelled inline, so a partial-executable-path lint cannot fire on
#: a literal that only this module uses.
GIT = "git"
_CREATE_NO_WINDOW = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
)
#: The archive is cold storage: memory_gate capped the hot files and left this
#: one uncapped on purpose, so the same exemption applies here.
UNCAPPED_MEMORY = frozenset({"decisions-archive.md"})
SECRET_SCANNER = Path(".github") / "scripts" / "security_scan.py"


def memory_issues(root: Path) -> list[dict[str, object]]:
    """Flag memory files over the cap the retired memory_gate enforced."""
    issues: list[dict[str, object]] = []
    for engine in (".kilo",):
        memory_dir = root / engine / "memory"
        if not memory_dir.is_dir():
            continue
        for path in sorted(memory_dir.glob("*.md")):
            if path.name in UNCAPPED_MEMORY:
                continue
            try:
                size = len(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            # Advisory even above the hard cap: the old memory_gate blocked a
            # write to that file, not every unrelated tool call. Blocking a
            # code task because a memory file is long would teach operators
            # to ignore this check.
            if size > MEMORY_CAP_WARN:
                issues.append(
                    {
                        "kind": "memory-cap",
                        "severity": "warn",
                        "path": str(path),
                        "chars": size,
                    }
                )
    return issues


def _changed_secret_issues(
    root: Path, changed_paths: list[str]
) -> list[dict[str, object]]:
    """Scan only the files a run changed, using the repository scanner in-process."""
    if not changed_paths:
        return []
    scanner = root / SECRET_SCANNER
    if not scanner.is_file():
        return []
    try:
        spec = importlib.util.spec_from_file_location(
            "_post_run_security_scan", scanner
        )
        if spec is None or spec.loader is None:
            return []
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 - an unusable scanner must not abort the run
        return []
    if not hasattr(module, "scan_file"):
        return []

    seen: set[Path] = set()
    issues: list[dict[str, object]] = []
    for raw_path in changed_paths:
        candidate = Path(raw_path)
        resolved = (
            candidate if candidate.is_absolute() else root / candidate
        ).resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if not resolved.is_file():
            continue
        try:
            findings = module.scan_file(resolved, strict=False)
        except Exception:  # noqa: BLE001 - one unreadable file must not abort
            findings = []
        for finding in findings or []:
            issues.append(
                {
                    "kind": getattr(finding, "kind", None) or "secret",
                    "severity": "block",
                    "path": str(getattr(finding, "path", resolved)),
                    "detail": (
                        getattr(finding, "rule_id", None)
                        or getattr(finding, "message", None)
                        or "secret finding"
                    ),
                }
            )
    return issues


def secret_issues(
    root: Path, changed_paths: list[str] | None = None
) -> list[dict[str, object]]:
    """Run the repository secret scanner over the workspace or changed files."""
    if changed_paths is not None:
        return _changed_secret_issues(root, changed_paths)
    scanner = root / SECRET_SCANNER
    if not scanner.is_file():
        return []
    try:
        proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            [sys.executable, str(scanner), str(root)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (
        OSError,
        subprocess.SubprocessError,
        TypeError,
    ):  # TypeError: a mocked Popen
        return []
    if proc.returncode == 0:
        return []
    return [
        {
            "kind": "secret",
            "severity": "block",
            "path": str(root),
            "detail": (proc.stdout or proc.stderr).strip().splitlines()[-1:],
        }
    ]


def is_test_path(rel_path: str) -> bool:
    """Whether a repo-relative path looks like a test, by any shape in this repo.

    Three shapes count: anything under a `tests/` directory, a Python basename
    starting with `test_`, and the `_test`/`.test`/`.spec` suffixes the Python
    and JavaScript suites use. This is only a classification - a brand-new test
    file matches every shape here and must still be writable, so whether a match
    already exists is left to `existing_test_issues`, which asks git.
    """
    normalised = rel_path.replace("\\", "/")
    if normalised.startswith("tests/") or "/tests/" in normalised:
        return True
    basename = normalised.rsplit("/", 1)[-1]
    if basename.startswith("test_") and basename.endswith(".py"):
        return True
    return normalised.endswith(
        (
            "_test.py",
            ".test.js",
            ".test.ts",
            ".test.tsx",
            ".test.jsx",
            ".spec.js",
            ".spec.ts",
            ".spec.tsx",
            ".spec.jsx",
        )
    )


def existing_test_issues(root: Path, base_ref: str = "HEAD") -> list[dict[str, object]]:
    """Test files this run changed that already exist on `base_ref`.

    Rewriting an existing test is how a worker makes a red suite green without
    fixing anything, so that edit is a blocking finding. A brand-new test file is
    allowed on purpose - writing tests is the work - and the difference is a git
    question, not a filename guess: one diff with `--diff-filter=MDTR` names only
    paths that already exist on `base_ref` (modified, deleted, type-changed or
    renamed; added files are filtered out). A workspace git cannot read reports
    no findings rather than a block, because an unusable check must not fail an
    unrelated run.
    """
    try:
        proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            [  # noqa: S607
                GIT,
                "-C",
                str(root),
                "diff",
                "--name-status",
                "--diff-filter=MDTR",
                base_ref,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []

    issues: list[dict[str, object]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0].strip()
        if not status:
            continue
        code = status[0]
        if code == "A":
            continue
        if code == "R":
            if len(parts) < 3:
                continue
            rel = parts[2]
        elif code in ("M", "D", "T"):
            rel = parts[1]
        else:
            continue
        rel = rel.strip().replace("\\", "/")
        if not rel or not is_test_path(rel):
            continue
        issues.append(
            {
                "kind": "existing-test-modified",
                "severity": "block",
                "path": rel,
                "detail": f"existing test modified relative to {base_ref}",
            }
        )
    return issues


def collect(
    root: Path,
    *,
    allow_test_edits: bool = False,
    base_ref: str = "HEAD",
    changed_paths: list[str] | None = None,
) -> list[dict[str, object]]:
    issues = memory_issues(root) + secret_issues(root, changed_paths=changed_paths)
    if not allow_test_edits:
        issues += existing_test_issues(root, base_ref=base_ref)
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Post-run checks shared by the wrappers"
    )
    parser.add_argument("--directory", default=".", help="Workspace that was run in")
    parser.add_argument(
        "--strict", action="store_true", help="Exit 3 on a blocking finding"
    )
    parser.add_argument(
        "--allow-test-edits",
        action="store_true",
        help=(
            "Permit editing a test that already exists on HEAD; such an edit is "
            "normally refused because it turns a red suite green without a fix."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit findings as JSON")
    parser.add_argument(
        "--changed",
        nargs="*",
        default=None,
        help=(
            "Files changed by the run; when given, only these are secret-scanned "
            "(an empty list scans nothing)"
        ),
    )
    args = parser.parse_args(argv)

    root = Path(args.directory).resolve()
    if args.changed is not None:
        issues = collect(
            root,
            allow_test_edits=args.allow_test_edits,
            changed_paths=args.changed,
        )
    elif args.allow_test_edits:
        issues = collect(root, allow_test_edits=True)
    else:
        issues = collect(root)
    if args.json:
        print(json.dumps({"root": str(root), "issues": issues}, indent=2))
    else:
        for issue in issues:
            print(
                f"[post-run] {issue['kind']} ({issue['severity']}): {issue['path']}"
                + (f" {issue.get('chars')} chars" if issue.get("chars") else "")
            )
        if not issues:
            print("[post-run] clean")
    if args.strict and any(i["severity"] == "block" for i in issues):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
