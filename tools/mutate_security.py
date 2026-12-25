#!/usr/bin/env python3
"""mutate_security.py - AST mutation testing for the six security guard files.

Why: the security gates are only as strong as the tests that fail when a guard
is weakened. A mutation flips one comparison, one boolean, one constant, one
deny/exit, one boundary or one guard branch, then runs the affected tests in an
isolated copy of the repository. A mutant that survives is a hole in the tests,
not in the guard.

Six operators, named exactly as they appear in a mutant id:

  * cmp_flip           Eq<->NotEq, Lt<->LtE, Gt<->GtE, Is<->IsNot, In<->NotIn
  * bool_flip          True<->False constants and BoolOp And<->Or
  * const_flip         numeric n -> n+1, string -> empty string
  * deny_neuter        deny(...)/sys.exit(...)/raise SystemExit(...) -> pass
  * boundary_nudge     integer literals inside a Compare -> n+1
  * guard_branch_drop  an If body replaced by a single pass

Skipped on purpose: docstrings, type annotations (arg, returns, AnnAssign) and
any ``if __name__ == "__main__":`` block, so a mutant never edits documentation
or the CLI entry point when the guard logic is what is being tested.

Each mutant gets a stable id: ``<file>:<line>:<operator>:<occurrence>``. The
occurrence index counts sites of the same operator on the same line.

Every mutant runs in a fresh copy of the repository under the OS temp dir,
deleted in a finally block. The working tree is never modified.

Each mutant is checked in two fast-fail stages. Stage 1 runs only the direct
unit test file(s) for the target module. Only when the mutant survives stage 1
does stage 2 run the rest of the selected tests (the affected tests for the
target plus the adversarial suite) with the stage 1 files removed. A target
with no stage 1 files falls back to running the full selection as stage 1.

The default per-mutant timeout is 150 seconds. The slowest stage 1 test file
(tools/test_review_receipt.py) takes about 43 seconds on its own, and a mutant
that survives stage 1 then runs stage 2, so 45 seconds cut off real survivors
and misreported a slow kill as a timeout.

The JSON report records both rates. ``kill_rate_pct`` is ``killed / total``
only and is what ``--min-kill-rate`` compares against. ``detected_pct`` is
``(killed + timeout) / total``: a hang is a detection in standard mutation
testing, so a slow test cut off by the per-mutant timeout is reported there
and listed under ``timeouts`` rather than counted as a survivor.

``--limit N`` selects a deterministic stratified sample instead of the first N
mutants of the file. Mutants are grouped by operator, both the operator order
and each operator's mutant list are shuffled with ``random.Random(seed)``, and
the sample is chosen round-robin across operators until N are picked. The same
seed and limit always choose the same mutants; a different seed changes the
sample. ``--limit 0`` or no limit keeps the full list in its existing order.

Usage:
    python tools/mutate_security.py --limit 20 --seed 20261224
    python tools/mutate_security.py --file tools/guard_hook.py --json out.json
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import random
import shutil
import subprocess  # noqa: S404 - fixed pytest argv, no shell
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import affected_tests  # noqa: E402

DEFAULT_TARGETS = (
    "tools/guard_hook.py",
    "tools/guard_rules.py",
    "tools/protected_state.py",
    "tools/control_paths.py",
    "tools/post_run_checks.py",
    "tools/review_receipt.py",
)

OPERATORS = (
    "cmp_flip",
    "bool_flip",
    "const_flip",
    "deny_neuter",
    "boundary_nudge",
    "guard_branch_drop",
)

ALWAYS_TESTS = ("tools/test_adversarial_harness.py",)

#: Direct unit test files per target module, run as stage 1 before the rest of
#: the selection. A target absent here falls back to the full selection.
STAGE1_TESTS: dict[str, tuple[str, ...]] = {
    "tools/guard_hook.py": (
        "tools/test_guard.py",
        "tools/test_claude_guard.py",
    ),
    "tools/guard_rules.py": (
        "tools/test_guard.py",
        "tools/test_claude_guard.py",
    ),
    "tools/protected_state.py": ("tools/test_protected_state.py",),
    "tools/control_paths.py": ("tools/test_control_paths.py",),
    "tools/post_run_checks.py": ("tools/test_post_run_checks.py",),
    "tools/review_receipt.py": ("tools/test_review_receipt.py",),
}

DEFAULT_SEED = 20261224

#: Names never copied into a mutant's isolated tree. These are build output,
#: caches and editor/tool state, none of which the affected tests read.
COPY_IGNORE = (
    ".git",
    ".venv",
    ".solocode",
    ".pytest_cache",
    ".ruff_cache",
    ".harness-tmp",
    "__pycache__",
    "node_modules",
)

#: Prefix for the per-mutant temp tree; tests use it to prove cleanup happened.
TEMP_PREFIX = "mutate-security-"

_CMP_FLIP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

_SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


class Mutant:
    """One generated mutation: its stable id, location and mutated source."""

    __slots__ = (
        "id",
        "file",
        "line",
        "operator",
        "occurrence",
        "snippet",
        "source",
    )

    def __init__(
        self,
        mutant_id: str,
        file: str,
        line: int,
        operator: str,
        occurrence: int,
        snippet: str,
        source: str,
    ) -> None:
        self.id = mutant_id
        self.file = file
        self.line = line
        self.operator = operator
        self.occurrence = occurrence
        self.snippet = snippet
        self.source = source


def _is_docstring(node: ast.AST) -> bool:
    """True for a bare string-constant Expr, the shape a docstring body has."""
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_main_guard(node: ast.AST) -> bool:
    """True for `if __name__ == "__main__":` (either side may hold the name)."""
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare):
        return False
    if len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]

    def _name(n: ast.AST) -> bool:
        return isinstance(n, ast.Name) and n.id == "__name__"

    def _main(n: ast.AST) -> bool:
        return isinstance(n, ast.Constant) and n.value == "__main__"

    return (_name(left) and _main(right)) or (_main(left) and _name(right))


def _is_deny_call(call: ast.Call) -> bool:
    """True when the call is `deny(...)` or `something.deny(...)`."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == "deny"
    return isinstance(func, ast.Attribute) and func.attr == "deny"


def _is_sys_exit_call(call: ast.Call) -> bool:
    """True when the call is `sys.exit(...)`."""
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "exit"
        and isinstance(func.value, ast.Name)
        and func.value.id == "sys"
    )


def _is_system_exit_raise(node: ast.Raise) -> bool:
    """True for `raise SystemExit(...)`."""
    exc = node.exc
    return (
        isinstance(exc, ast.Call)
        and isinstance(exc.func, ast.Name)
        and exc.func.id == "SystemExit"
    )


class _Collector:
    """Walk an AST in source order and record every mutation site.

    The walk is shared shape-for-shape with `_apply_site`: a site is a path of
    `(field, index|None)` segments from the module root, so applying one site
    re-parses the source, resolves the same path and changes only that node.
    """

    def __init__(self) -> None:
        self.sites: list[dict[str, object]] = []

    def collect(self, tree: ast.Module) -> None:
        self._walk(tree, ())

    def _add(
        self,
        operator: str,
        lineno: int,
        path: tuple[tuple[str, int | None], ...],
        op_index: int = 0,
    ) -> None:
        self.sites.append(
            {
                "operator": operator,
                "lineno": lineno,
                "path": path,
                "op_index": op_index,
            }
        )

    def _walk(
        self,
        node: ast.AST,
        path: tuple[tuple[str, int | None], ...],
        in_compare: bool = False,
    ) -> None:
        if _is_main_guard(node):
            return

        if isinstance(node, ast.Compare):
            for index, op in enumerate(node.ops):
                if type(op) in _CMP_FLIP:
                    self._add("cmp_flip", node.lineno, path, index)
        elif isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                self._add("bool_flip", node.lineno, path)
            elif isinstance(value, int | float | complex):
                self._add("const_flip", node.lineno, path)
                if in_compare and isinstance(value, int):
                    self._add("boundary_nudge", node.lineno, path)
            elif isinstance(value, str):
                self._add("const_flip", node.lineno, path)
        elif isinstance(node, ast.BoolOp):
            self._add("bool_flip", node.lineno, path)
        elif isinstance(node, ast.Expr):
            if isinstance(node.value, ast.Call) and (
                _is_deny_call(node.value) or _is_sys_exit_call(node.value)
            ):
                self._add("deny_neuter", node.lineno, path)
        elif isinstance(node, ast.Raise):
            if _is_system_exit_raise(node):
                self._add("deny_neuter", node.lineno, path)
        elif isinstance(node, ast.If):
            self._add("guard_branch_drop", node.lineno, path)

        child_in_compare = in_compare or isinstance(node, ast.Compare)
        skip_fields: set[str] = set()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            skip_fields.add("returns")
        elif isinstance(node, ast.AnnAssign | ast.arg):
            skip_fields.add("annotation")

        for field, value in ast.iter_fields(node):
            if field in skip_fields:
                continue
            if isinstance(value, ast.AST):
                self._walk(value, path + ((field, None),), child_in_compare)
                continue
            if not isinstance(value, list):
                continue
            skip_first = (
                field == "body"
                and isinstance(node, _SCOPES)
                and bool(value)
                and _is_docstring(value[0])
            )
            for index, item in enumerate(value):
                if skip_first and index == 0:
                    continue
                if isinstance(item, ast.AST):
                    self._walk(item, path + ((field, index),), child_in_compare)


def _resolve(tree: ast.Module, path: tuple[tuple[str, int | None], ...]) -> ast.AST:
    """Return the node at `path` inside `tree`."""
    node: ast.AST = tree
    for field, index in path:
        value = getattr(node, field)
        node = value if index is None else value[index]
    return node


def _apply_site(source: str, site: dict[str, object]) -> str:
    """Apply one mutation site to `source` and return the unparsed mutant."""
    tree = ast.parse(source)
    operator = str(site["operator"])
    path = site["path"]
    op_index = int(site["op_index"])

    if operator == "cmp_flip":
        compare = _resolve(tree, path)
        assert isinstance(compare, ast.Compare)
        compare.ops[op_index] = _CMP_FLIP[type(compare.ops[op_index])]()
    elif operator == "bool_flip":
        node = _resolve(tree, path)
        if isinstance(node, ast.BoolOp):
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        else:
            assert isinstance(node, ast.Constant)
            node.value = not node.value
    elif operator == "const_flip":
        node = _resolve(tree, path)
        assert isinstance(node, ast.Constant)
        if isinstance(node.value, str):
            node.value = ""
        else:
            node.value = node.value + 1
    elif operator == "deny_neuter":
        parent = _resolve(tree, path[:-1])
        field, index = path[-1]
        assert index is not None
        getattr(parent, field)[index] = ast.Pass()
    elif operator == "boundary_nudge":
        node = _resolve(tree, path)
        assert isinstance(node, ast.Constant)
        node.value = node.value + 1
    elif operator == "guard_branch_drop":
        node = _resolve(tree, path)
        assert isinstance(node, ast.If)
        node.body = [ast.Pass()]
    else:
        raise ValueError(f"unknown operator: {operator}")
    return ast.unparse(tree) + "\n"


def _sample_mutants(mutants: list[Mutant], limit: int, seed: int) -> list[Mutant]:
    """Deterministic stratified round-robin sample across the six operators."""
    if limit >= len(mutants):
        return mutants
    grouped: dict[str, list[Mutant]] = {op: [] for op in OPERATORS}
    for mutant in mutants:
        grouped[mutant.operator].append(mutant)
    rng = random.Random(seed)  # noqa: S311 - deterministic sampling, not crypto
    order = list(OPERATORS)
    rng.shuffle(order)
    for op in order:
        rng.shuffle(grouped[op])
    chosen: list[Mutant] = []
    index = 0
    while len(chosen) < limit:
        added = False
        for op in order:
            group = grouped[op]
            if index >= len(group):
                continue
            chosen.append(group[index])
            added = True
            if len(chosen) >= limit:
                break
        if not added:
            break
        index += 1
    return chosen


def generate_mutants(
    source: str,
    file: str,
    limit: int | None = None,
    seed: int = DEFAULT_SEED,
) -> list[Mutant]:
    """Return the mutants for one source file, sampled to `limit` if given."""
    tree = ast.parse(source)
    collector = _Collector()
    collector.collect(tree)
    lines = source.splitlines()
    occurrences: dict[tuple[str, int], int] = {}
    mutants: list[Mutant] = []
    for site in collector.sites:
        operator = str(site["operator"])
        lineno = int(site["lineno"])
        key = (operator, lineno)
        occurrence = occurrences.get(key, 0)
        occurrences[key] = occurrence + 1
        mutated = _apply_site(source, site)
        snippet = lines[lineno - 1].strip() if 1 <= lineno <= len(lines) else ""
        mutant_id = f"{file}:{lineno}:{operator}:{occurrence}"
        mutants.append(
            Mutant(
                mutant_id,
                file,
                lineno,
                operator,
                occurrence,
                snippet,
                mutated,
            )
        )
    if limit is not None and limit > 0:
        return _sample_mutants(mutants, limit, seed)
    return mutants


def stage_one_tests(target: str) -> list[str]:
    """Direct unit test files for `target`, or empty when unmapped."""
    return list(STAGE1_TESTS.get(target, ()))


def select_tests(target: str) -> list[str]:
    """Tests for `target` from affected_tests, plus the adversarial suite."""
    selected, _reason = affected_tests.select([target])
    return sorted(set(selected) | set(ALWAYS_TESTS))


def _classify(returncode: int, output: str) -> str:
    """Map a pytest exit code to killed/survived/error for one mutant."""
    if returncode == 0:
        return "survived"
    if returncode == 1:
        return "killed"
    if returncode == 2 and " failed" in output.lower():
        return "killed"
    return "error"


def _run_pytest(copy_root: Path, tests: list[str], timeout: float) -> str:
    """Run pytest for `tests` inside `copy_root`; return its outcome string."""
    env = os.environ.copy()
    env["CI"] = "1"
    env.pop("HARNESS_TEST_COUNTS_OUT", None)
    argv = [
        sys.executable,
        "-m",
        "pytest",
        "-x",
        "-q",
        "--no-cov",
        "-o",
        "addopts=",
        *tests,
    ]
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            argv,
            cwd=copy_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    return _classify(completed.returncode, completed.stdout + completed.stderr)


def run_mutant(
    mutant: Mutant,
    root: Path,
    tests: list[str],
    timeout: float,
    stage2_tests: list[str] | None = None,
) -> str:
    """Run one mutant in an isolated copy; return its outcome string.

    `tests` is stage 1. `stage2_tests`, when given, runs only if stage 1
    survived. A timeout or error in either stage is returned immediately.
    """
    if not tests:
        return "error"
    temp_root = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
    try:
        copy_root = temp_root / "repo"
        shutil.copytree(
            root,
            copy_root,
            ignore=shutil.ignore_patterns(*COPY_IGNORE),
        )
        target = copy_root / mutant.file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(mutant.source, encoding="utf-8")
        outcome = _run_pytest(copy_root, tests, timeout)
        if outcome == "survived" and stage2_tests:
            outcome = _run_pytest(copy_root, stage2_tests, timeout)
        return outcome
    except (OSError, shutil.Error, ValueError):
        return "error"
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def _stage_tests(target: str) -> tuple[list[str], list[str]]:
    """Return (stage1, stage2) test lists for `target`."""
    selected = select_tests(target)
    stage1 = stage_one_tests(target)
    if not stage1:
        return selected, []
    stage1_set = set(stage1)
    stage2 = [test for test in selected if test not in stage1_set]
    return stage1, stage2


def run_mutants(
    mutants: list[Mutant],
    root: Path = ROOT,
    timeout: float = 150.0,
    workers: int = 1,
) -> list[tuple[Mutant, str]]:
    """Run every mutant in its own copy; return (mutant, outcome) in order."""
    if not mutants:
        return []
    stages_by_file: dict[str, tuple[list[str], list[str]]] = {}
    for mutant in mutants:
        if mutant.file not in stages_by_file:
            stages_by_file[mutant.file] = _stage_tests(mutant.file)

    def _run_one(mutant: Mutant) -> str:
        stage1, stage2 = stages_by_file[mutant.file]
        return run_mutant(
            mutant,
            root=root,
            tests=stage1,
            timeout=timeout,
            stage2_tests=stage2,
        )

    if workers <= 1:
        return [(mutant, _run_one(mutant)) for mutant in mutants]
    with ThreadPoolExecutor(max_workers=workers) as executor:
        outcomes = list(executor.map(_run_one, mutants))
    return [
        (mutant, outcome) for mutant, outcome in zip(mutants, outcomes, strict=True)
    ]


def build_report(results: list[tuple[Mutant, str]]) -> dict[str, object]:
    """Build the JSON-ready report from the per-mutant outcomes."""
    counts = {"killed": 0, "survived": 0, "timeout": 0, "error": 0}
    survivors: list[dict[str, object]] = []
    timeouts: list[dict[str, object]] = []
    for mutant, outcome in results:
        counts[outcome] += 1
        entry = {
            "id": mutant.id,
            "file": mutant.file,
            "line": mutant.line,
            "operator": mutant.operator,
            "snippet": mutant.snippet,
        }
        if outcome == "survived":
            survivors.append(entry)
        elif outcome == "timeout":
            timeouts.append(entry)
    total = len(results)
    kill_rate = 100.0 * counts["killed"] / total if total else 0.0
    detected = 100.0 * (counts["killed"] + counts["timeout"]) / total if total else 0.0
    return {
        "total": total,
        "killed": counts["killed"],
        "survived": counts["survived"],
        "timeout": counts["timeout"],
        "error": counts["error"],
        "kill_rate_pct": kill_rate,
        "detected_pct": detected,
        "survivors": survivors,
        "timeouts": timeouts,
    }


def _print_summary(
    results: list[tuple[Mutant, str]],
    report: dict[str, object],
    min_kill_rate: float,
) -> None:
    """Print a compact per-operator table and the surviving mutants."""
    rows: dict[str, dict[str, int]] = {}
    for mutant, outcome in results:
        row = rows.setdefault(
            mutant.operator,
            {"total": 0, "killed": 0, "survived": 0, "timeout": 0, "error": 0},
        )
        row["total"] += 1
        row[outcome] += 1
    print(
        f"{'operator':<18} {'total':>5} {'killed':>6} "
        f"{'survived':>8} {'timeout':>7} {'error':>5}"
    )
    for operator in OPERATORS:
        row = rows.get(operator)
        if not row:
            continue
        print(
            f"{operator:<18} {row['total']:>5} {row['killed']:>6} "
            f"{row['survived']:>8} {row['timeout']:>7} {row['error']:>5}"
        )
    print(
        f"{'total':<18} {report['total']:>5} {report['killed']:>6} "
        f"{report['survived']:>8} {report['timeout']:>7} {report['error']:>5}"
    )
    print(f"kill rate: {report['kill_rate_pct']:.2f}% (min {min_kill_rate:.2f}%)")
    print(f"detected: {report['detected_pct']:.2f}%")
    timeout_items = report["timeouts"]
    assert isinstance(timeout_items, list)
    timeout_ids = [str(item["id"]) for item in timeout_items]
    print("timeouts: " + (" ".join(timeout_ids) if timeout_ids else "(none)"))
    print("survived:")
    survivors = report["survivors"]
    assert isinstance(survivors, list)
    if not survivors:
        print("  (none)")
        return
    for item in survivors:
        print(f"  {item['id']}  {item['snippet']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run AST mutation testing against the security guard files.",
    )
    parser.add_argument(
        "--file",
        action="append",
        dest="files",
        metavar="PATH",
        help="Target file (repeatable). Defaults to the six security guards.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Maximum mutants per file, chosen as a deterministic stratified "
            "round-robin sample across the six operators. 0 or unset keeps "
            "all mutants in file order."
        ),
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        metavar="INT",
        help=(f"Seed for the --limit stratified sample (default: {DEFAULT_SEED})."),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        metavar="N",
        help="Parallel mutant runs (default: min(4, cpu_count)).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=150.0,
        metavar="SECONDS",
        help=(
            "Timeout per mutant pytest run in seconds (default: 150). "
            "Raised from 45 because the slowest stage 1 test file takes "
            "about 43s and stage 2 runs after a stage 1 survivor, so a "
            "45s cutoff misreports a slow kill as a timeout."
        ),
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        metavar="OUT_PATH",
        help="Write the JSON report to this path.",
    )
    parser.add_argument(
        "--min-kill-rate",
        type=float,
        default=95.0,
        metavar="FLOAT",
        help="Exit 1 when kill_rate_pct is below this (default: 95.0).",
    )
    return parser


def _normalise_target(value: str, root: Path) -> str:
    """Repo-relative posix path for a target argument."""
    path = Path(value)
    if path.is_absolute():
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()
    return path.as_posix()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    workers = args.workers if args.workers is not None else min(4, os.cpu_count() or 1)
    if workers < 1:
        parser.error("--workers must be at least 1")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be non-negative")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    mutants: list[Mutant] = []
    for target in args.files or list(DEFAULT_TARGETS):
        rel = _normalise_target(target, ROOT)
        path = ROOT / rel
        try:
            source = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            print(f"[mutate] cannot read {rel}: {exc}", file=sys.stderr)
            continue
        try:
            mutants.extend(
                generate_mutants(source, rel, limit=args.limit, seed=args.seed)
            )
        except SyntaxError as exc:
            print(f"[mutate] cannot parse {rel}: {exc}", file=sys.stderr)

    results = run_mutants(
        mutants,
        root=ROOT,
        timeout=args.timeout,
        workers=workers,
    )
    report = build_report(results)
    _print_summary(results, report, args.min_kill_rate)

    if args.json_path:
        Path(args.json_path).write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )

    return 0 if report["kill_rate_pct"] >= args.min_kill_rate else 1


if __name__ == "__main__":
    sys.exit(main())
