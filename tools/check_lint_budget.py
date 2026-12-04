#!/usr/bin/env python3
"""
Lint Budget — ratchet for rules not yet in `.ruff.toml`
=======================================================
`ruff check .` reports "All checks passed" while 38 security/robustness
findings sit in the tree, because `.ruff.toml`'s `select` list omits the `S`
(bandit) and `BLE` (blind-except) rule families. Twenty `# noqa: S603` /
`# noqa: BLE001` comments are scattered through the repo suppressing rules
that were never enabled -- inert comments that read like a security check is
running.

Turning the families on outright is not available: `.ruff.toml` is protected
config (see CLAUDE.md), and a 38-error gate would just be switched off. So
this gate runs the extra families itself and holds the count under a budget
that is lowered as findings are fixed -- the count can only go down.

Budget lives in `tools/config/lint-budget.json`.

Usage:
    python tools/check_lint_budget.py            # enforce the budget
    python tools/check_lint_budget.py --list     # show current findings
    python tools/check_lint_budget.py --scope all # force the whole tree

`--scope auto` (the default) checks the whole tree in the harness repo and only
the declared harness files in a deployed target.
"""

from __future__ import annotations

import json
import subprocess  # noqa: S404 — runs this repo's own pinned linter
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUDGET_FILE = ROOT / "tools" / "config" / "lint-budget.json"

sys.path.insert(0, str(ROOT))

from tools.harness_fingerprint import lock_shared_paths, lock_value  # noqa: E402

# Rule families deliberately absent from `.ruff.toml`'s `select`, so `ruff
# check .` cannot see them. S101 (assert) is excluded because pytest asserts
# are correct usage, not a finding -- including it would add ~324 lines of
# noise that can never reach zero.
EXTRA_SELECT = "S,BLE"
EXTRA_IGNORE = "S101"


def load_budget(budget_file: Path = BUDGET_FILE) -> int:
    """Read maxFindings. Raises on a missing or malformed budget.

    Deliberately strict: a budget file that silently defaults to a large
    number is a gate that passes for the wrong reason.
    """
    payload = json.loads(budget_file.read_text(encoding="utf-8"))
    value = payload.get("maxFindings")
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(
            f"{budget_file.name} must define a non-negative integer maxFindings"
        )
    return value


def count_findings(
    root: Path = ROOT, targets: list[Path] | None = None
) -> tuple[int, str]:
    """Return (finding count, raw ruff output).

    `targets` is the scope: ``None`` checks `root` as a whole, a list checks exactly
    those paths. An empty list is a legitimate target scope - a lock that declares
    no Python - and reports zero without invoking ruff.

    ruff exits 1 when it finds violations, which is the expected case here --
    only a hard failure (exit >1, e.g. bad config) is an error worth raising.

    `concise` output is one line per finding. The default `full` format adds
    source-context lines, which counted 381 for the same 38 findings.
    """
    if targets is not None and not targets:
        return 0, ""
    argv = [
        "check",
        "--config",
        str(ROOT / ".ruff.toml"),
        "--select",
        EXTRA_SELECT,
        "--ignore",
        EXTRA_IGNORE,
        "--output-format",
        "concise",
        "--quiet",
        "--no-cache",
    ]
    if targets is None:
        argv.append(str(root))
    else:
        argv.extend(str(path) for path in targets)
    # The executable stays a literal at the call site on purpose: ruff's S607
    # (partial executable path) is one of the findings the budget counts, and
    # folding "ruff" into `argv` would hide it and drop the shipped 22 to 21.
    proc = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["ruff", *argv],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if proc.returncode > 1:
        raise RuntimeError(f"ruff failed: {proc.stderr.strip()}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return len(lines), proc.stdout


SCOPE_CHOICES = ("auto", "harness", "all")


def scope_mode(argv: list[str]) -> str:
    """`--scope auto|harness|all`, default `auto`. A bad value stops the run."""
    for index, item in enumerate(argv):
        if item == "--scope":
            value = argv[index + 1] if index + 1 < len(argv) else ""
        elif item.startswith("--scope="):
            value = item.split("=", 1)[1]
        else:
            continue
        if value not in SCOPE_CHOICES:
            raise SystemExit(f"--scope must be one of {', '.join(SCOPE_CHOICES)}")
        return value
    return "auto"


def harness_scope(root: Path = ROOT, *, force: bool = False) -> list[Path] | None:
    """``None`` checks the whole tree; a list checks exactly those files.

    The budget ratchets the harness's own S/BLE findings, so it has to count the
    harness's files and nothing else. In the harness repo (`mode = "root"`) the
    whole tree is the harness, and scanning it is what keeps 22/22 meaningful. A
    deployed target (`mode = "target"`) has its own code in the same tree, so the
    scope becomes the Python files `[shared_files] paths` declares: the exact set
    the fingerprint covers, and the set deploy shipped.

    Boundary dirs are deliberately not added. `.gemini/antigravity/skills/` is a
    generated, gitignored mirror, and passing it to ruff explicitly overrides the
    `.gitignore` that a whole-tree walk honours - which lifted the count from 22 to
    25. A lock that cannot be read falls back to the whole tree, the same way garden
    fails closed toward more checking.
    """
    try:
        text = (root / ".harness.lock").read_text(encoding="utf-8")
    except OSError:
        return None
    if not force and lock_value(text, "harness", "mode") != "target":
        return None
    paths = lock_shared_paths(text)
    if paths is None:
        return None
    return [
        root / path
        for path in paths
        if path.endswith((".py", ".pyi")) and (root / path).is_file()
    ]


def main() -> int:
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__.strip())
        return 0

    mode = scope_mode(sys.argv)
    targets = None if mode == "all" else harness_scope(ROOT, force=mode == "harness")

    if "--list" in sys.argv:
        _, raw = count_findings(ROOT, targets)
        print(raw or "(no findings)")
        return 0

    import shutil

    if shutil.which("ruff") is None:
        print("[SKIP] lint budget: ruff not installed on PATH")
        return 0

    try:
        budget = load_budget()
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] lint budget: {exc}")
        return 1

    try:
        actual, _ = count_findings(ROOT, targets)
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"[FAIL] lint budget: {exc}")
        return 1

    scope_label = "whole tree" if targets is None else f"{len(targets)} harness file(s)"
    print(f"Extra rule families : {EXTRA_SELECT} (ignoring {EXTRA_IGNORE})")
    print(f"Scope               : {scope_label}")
    print(f"Findings            : {actual}")
    print(f"Budget              : {budget}")

    if actual > budget:
        print(
            f"\n[FAIL] {actual - budget} finding(s) over budget.\n"
            f"  See them: python tools/check_lint_budget.py --list\n"
            f"  Fix them, or justify a raise in {BUDGET_FILE.name} in review."
        )
        return 1

    if actual < budget:
        if targets is None:
            print(
                f"\n[OK] Under budget. Lower maxFindings to {actual} in "
                f"{BUDGET_FILE.name} so the gain cannot be silently lost."
            )
        else:
            print(f"\n[OK] Under budget: {actual} of {budget} in the harness files.")
        return 0

    print("\n[OK] At budget.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
