#!/usr/bin/env python3
"""
Master Checklist Runner
========================
Orchestrates validation checks in priority order.

Usage:
    python .github/scripts/checklist.py .                    # Core checks
    python .github/scripts/checklist.py . --url <URL>        # Include performance

Priority:
    P0: Security Scan | P1: Lint & Type | P2: Tests | P3: UX | P4: SEO | P5: Perf
"""

import argparse
import ast
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MIRROR_PROGRAM = (
    "import sys; from pathlib import Path\n"
    "root = Path({root})\n"
    "sys.path.insert(0, str(root))\n"
    "from tools import generate_harness\n"
    "sys.exit(generate_harness.ensure_mirrors_if_stale(root))\n"
)

#: The lint scope comes from `tools/check_lint_budget.harness_scope`, which reads
#: `.harness.lock`. It runs in a subprocess for the same reason the mirror repair does:
#: `.github/scripts/` is not on `sys.path` and must not be.
LINT_SCOPE_PROGRAM = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "root = Path({root})\n"
    "sys.path.insert(0, str(root))\n"
    "from tools import check_lint_budget\n"
    "scope = check_lint_budget.harness_scope(root)\n"
    "print(json.dumps(None if scope is None else [str(p) for p in scope]))\n"
)


def ensure_mirrors(project_path: Path) -> None:
    """Materialise the generated mirrors before any gate reads them.

    The mirror trees are build output and .gitignore keeps them out of the index, so a
    fresh clone or `git worktree add` has none. Every test builds its own fixtures and
    passes without them, but a gate that reads a mirror does not - and the checklist is
    the first thing a contributor runs.

    This runs as a subprocess for the same reason the fingerprint check does: the
    checklist lives in `.github/scripts/`, where neither the repository root nor `tools`
    is on `sys.path`. It is best-effort by design - a repair that fails must not fail
    the checklist, because the gate that needed the mirror will report the drift with
    its own message and its own evidence.

    Skipped when the project carries no `.kilo/`: that is a deployed target, where the
    mirrors are tracked and there is no generator to run.
    """
    if not (project_path / ".kilo").is_dir():
        return
    program = MIRROR_PROGRAM.format(root=repr(str(project_path)))
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        cwd=project_path,
    )


def lint_scope(project_path: Path) -> list[str] | None:
    """The files the Ruff gate should check.

    ``None`` means the whole project: the harness repo, where every file is the
    harness's own. A list means a deployed target, where only the Python files the lock
    declares harness-owned are the harness's business; the project lints its own code
    with its own rules. A governance-only target ships this checklist without
    `tools/check_lint_budget.py`, so its probe fails and the scope widens to the whole
    project - correct, but not narrowed. Any other probe failure also returns ``None``,
    so the gate falls back to the wider scope rather than silently linting nothing.
    """
    # Resolve first: the probe embeds this path AND runs with cwd=project_path, so a
    # relative argument would be resolved twice and land on a directory that does not
    # exist.
    project_path = project_path.resolve()
    program = LINT_SCOPE_PROGRAM.format(root=repr(str(project_path)))
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-c", program],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            cwd=project_path,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        value = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return None if value is None else [str(item) for item in value]


def ruff_step(project_path: Path, no_cache: bool = False) -> dict:
    """Run the Ruff gate over the harness-owned files, or the whole project.

    `--no-cache` is only passed when the caller asks for it: a local loop gets
    ruff's cache, while CI and `--full` runs always lint cold.
    """
    targets = lint_scope(project_path)
    if targets == []:
        print_warning("No harness Python files in this target, skipping Ruff")
        return {"name": "Ruff Linter", "passed": True, "output": "", "skipped": True}
    if targets is not None:
        print_warning(f"Ruff Linter: target mode, {len(targets)} harness file(s)")
    command = ["ruff", "check"]
    if no_cache:
        command.append("--no-cache")
    command.extend(targets or [str(project_path)])
    return run_check("Ruff Linter", command, timeout=120)


class Colors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"


# Detect if we need to fall back to ASCII symbols
# (e.g. on Windows with non-UTF-8 encoding)
try:
    "✓".encode(sys.stdout.encoding or "utf-8")
    SYM_OK = "✓"
    SYM_BAD = "✗"
    SYM_WARN = "~"
except UnicodeEncodeError:
    SYM_OK = "PASS"
    SYM_BAD = "FAIL"
    SYM_WARN = "SKIP"


#: Per-thread output capture. A parallel gate appends its lines here instead of
#: printing them, so the console keeps the sequential order: the worker is
#: replayed on the main thread once every future is collected. None means the
#: current thread prints directly, which is every call outside a batch worker.
_THREAD_LOG = threading.local()


def _emit(text: str) -> None:
    lines = getattr(_THREAD_LOG, "lines", None)
    if isinstance(lines, list):
        lines.append(text)
    else:
        print(text)


def print_header(text: str):
    _emit(f"\n{Colors.BOLD}{Colors.CYAN}{'=' * 60}{Colors.ENDC}")
    _emit(f"{Colors.BOLD}{Colors.CYAN}{text.center(60)}{Colors.ENDC}")
    _emit(f"{Colors.BOLD}{Colors.CYAN}{'=' * 60}{Colors.ENDC}\n")


def print_step(text: str):
    _emit(f"{Colors.BOLD}{Colors.BLUE}[ ] {text}{Colors.ENDC}")


def print_success(text: str):
    _emit(f"{Colors.GREEN}[{SYM_OK}] {text}{Colors.ENDC}")


def print_warning(text: str):
    _emit(f"{Colors.YELLOW}[{SYM_WARN}] {text}{Colors.ENDC}")


def print_error(text: str):
    _emit(f"{Colors.RED}[{SYM_BAD}] {text}{Colors.ENDC}")


# The coverage gate allows its inner coverage run 1800 seconds and then compares.
# The outer wait must sit above that, or the inner limit can never be reached on
# a slow machine and the gate fails on a timeout that says nothing about the code.
COVERAGE_GATE_TIMEOUT = 2100


def coverage_ratchet_check(project_path: Path, affected: bool = False) -> dict | None:
    """Run the coverage ratchet when the project has opted into one.

    Returns the run_check result, or None when the project carries no budget
    file -- a project that never opted in is not failed by this gate. Extracted
    from the P2 block so both branches are unit-testable without executing the
    real ratchet (which runs the whole suite under coverage).
    """
    gate = project_path / "tools" / "coverage_gate.py"
    budget = project_path / "tools" / "config" / "coverage-budget.json"
    if not (gate.exists() and budget.exists()):
        print_warning("No coverage budget found, skipping coverage ratchet")
        return None
    command = [sys.executable, str(gate)]
    if affected:
        command.append("--affected")
    return run_check(
        "Coverage Ratchet",
        command,
        # The gate allows its inner coverage run 1800s; the outer wait has to sit
        # above that, or the inner limit can never be reached on a slow machine.
        timeout=COVERAGE_GATE_TIMEOUT,
    )


#: Printed by tools/runtime_probe.py on stderr when every failure it saw backed
#: only advisory invariants. The checklist reads the marker instead of re-parsing
#: tools/config/runtime-gate.json: its precedence rules live in the probe, and a
#: second copy here would drift from them. `.github/scripts` is deliberately off
#: sys.path, so the string is repeated rather than imported.
RUNTIME_ADVISORY_MARKER = "[runtime_probe] advisory"


def runtime_contract_check(project_path: Path) -> dict | None:
    """Run the declared runtime probes when the project has a feature map.

    The probe decides per invariant: it resolves the mode from
    tools/config/runtime-gate.json and exits nonzero only when a failure blocks.
    A nonzero exit here is therefore a blocking failure. A zero exit that still
    printed the advisory marker is downgraded to a warning, so an advisory
    invariant's failure cannot turn a build red. Returns None when there is no
    contracts/feature-map.json, so a project without contracts is never governed.
    """
    gate = project_path / "tools" / "runtime_probe.py"
    feature_map = project_path / "contracts" / "feature-map.json"
    if not (gate.exists() and feature_map.exists()):
        print_warning("No runtime contracts, skipping Runtime Contract")
        return None
    result = run_check(
        "Runtime Contract",
        [sys.executable, str(gate), "--root", str(project_path), "--gate"],
        timeout=300,
    )
    if not result["passed"]:
        return result
    if RUNTIME_ADVISORY_MARKER in result.get("stderr", ""):
        print_warning("Runtime Contract: advisory invariant failure, not blocking")
        return {
            "name": "Runtime Contract",
            "passed": True,
            "output": result["output"],
            "skipped": True,
        }
    return result


def _pytest_parallel_args() -> list[str]:
    """Run pytest under xdist when it is installed, otherwise stay sequential."""
    if importlib.util.find_spec("xdist") is None:
        return []
    return ["-n", "auto", "--dist", "loadfile"]


def pytest_covered_by_ratchet(project_path: Path, fast: bool) -> bool:
    """True when coverage_gate.py runs the suite, so a second run is wasted.

    The ratchet invokes `pytest tools/` itself (tools/coverage_gate.py). Running
    it again here doubled every checklist from ~150 s to ~300 s, and the second run
    added no signal: on a red suite the ratchet now fails with TestRunFailed instead.
    A project with no budget file, or a --fast run, keeps its own Pytest check.
    """
    gate = project_path / "tools" / "coverage_gate.py"
    budget = project_path / "tools" / "config" / "coverage-budget.json"
    return not fast and gate.exists() and budget.exists()


def boundary_audit_check(project_path: Path) -> dict | None:
    """Run the boundary audit in strict mode.

    Strict is mandatory: without it every harness-dir finding is downgraded to a
    warning and the script returns 0, so the "Boundary Audit" gate could never
    fail. Its limit, stated rather than implied: findings are extension-shaped --
    a file whose extension is on the harness allowlist passes, and root-level
    files stay warnings in either mode. A project source file copied into a
    harness dir can therefore still slip through; this gate catches assets, not
    content.
    """
    auditor = project_path / ".github" / "scripts" / "boundary_audit.py"
    if not auditor.exists():
        print_warning("boundary_audit.py not found, skipping Boundary Audit")
        return None
    return run_check(
        "Boundary Audit",
        [sys.executable, str(auditor), str(project_path), "--strict"],
        timeout=60,
    )


def no_skips_check(project_path: Path) -> dict | None:
    """Run the no-skips policy when the project opted into one.

    `check_skips.py` is documented as a mandatory gate, but no runner invoked
    it, so an unjustified `@pytest.mark.skip` passed every automated gate.
    Returns None when the script is absent: a project without it never opted
    in, and this gate must not fail it.
    """
    script = project_path / ".github" / "scripts" / "check_skips.py"
    if not script.exists():
        print_warning("check_skips.py not found, skipping No-Skips Policy")
        return None
    return run_check(
        "No-Skips Policy",
        [sys.executable, str(script), str(project_path / "tools")],
        timeout=120,
    )


# Full garden took over 600 seconds here, and a gate nobody can afford gets
# deleted. This program calls only the fingerprint check; `-c` keeps the
# checklist dependency-free, with no import from tools/ at module level.
FINGERPRINT_PROGRAM = (
    "import sys; from pathlib import Path\n"
    "sys.path.insert(0, {root})\n"
    "from tools.garden import check_harness_fingerprint\n"
    "issues = check_harness_fingerprint(Path({root}))\n"
    "[print('  ' + i) for i in issues]\n"
    "sys.exit(1 if issues else 0)\n"
)


def harness_fingerprint_check(project_path: Path) -> dict | None:
    """Compare .harness.lock's fingerprint through garden's single check.

    Delegates to `tools.garden.check_harness_fingerprint` in a subprocess, so
    the checklist stays green only when the lock matches the shipped files. A
    non-root checkout has no lock to compare, so it warns and returns None
    rather than failing on an absent file.
    """
    garden = project_path / "tools" / "garden.py"
    lock = project_path / ".harness.lock"
    if not (garden.exists() and lock.exists()):
        print_warning("No .harness.lock found, skipping Harness Fingerprint")
        return None
    program = FINGERPRINT_PROGRAM.format(root=repr(str(project_path)))
    return run_check(
        "Harness Fingerprint",
        [sys.executable, "-c", program],
        timeout=120,
    )


# A failing check's only evidence is its own report, and pytest writes that to
# stdout -- dumping stderr alone left a red gate with nothing to debug. Bounded,
# because an unbounded dump from a chatty tool buries the summary it explains.
EVIDENCE_MAX_LINES = 30
EVIDENCE_MAX_CHARS = 4000
EVIDENCE_PREFIX = "  | "


def _bounded_evidence(text: str) -> str:
    """Return a prefixed tail of one captured stream, or "" when it is empty.

    Exists because `run_check` discarded stdout on failure, and pytest reports
    there: a red Pytest gate printed `FAILED` with zero evidence. The tail is
    kept, not the head, because a failing tool states its verdict last. Both the
    line budget and the character budget are counted with EVIDENCE_PREFIX
    included, and an over-long line keeps its end rather than its head, so the
    final line of the block is never clipped afterwards.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    budget = EVIDENCE_MAX_CHARS
    kept: list[str] = []
    for line in reversed(lines):
        if len(kept) >= EVIDENCE_MAX_LINES:
            break
        candidate = f"{EVIDENCE_PREFIX}{line}"
        if len(candidate) > budget:
            if budget > 0:
                kept.append(candidate[-budget:])
            break
        kept.append(candidate)
        # One char more than the line, for the newline that will rejoin them.
        budget -= len(candidate) + 1
    return "\n".join(reversed(kept))


def _print_failure_evidence(stdout: str, stderr: str) -> None:
    """Print a bounded, labelled tail of both streams after a failed check.

    Evidence carries check marks and Vietnamese text, so a console that cannot
    encode a character must not crash the gate mid-run: main() switches both
    streams to errors="replace", and this write path repeats the replacement for
    a stream that could not be reconfigured at all.
    """
    for label, text in (("stdout", stdout), ("stderr", stderr)):
        block = _bounded_evidence(text)
        if block:
            payload = f"  --- {label} (tail) ---\n{block}"
            try:
                _emit(payload)
            except UnicodeEncodeError:
                encoding = getattr(sys.stdout, "encoding", None) or "ascii"
                decoded = payload.encode(encoding, "replace").decode(encoding)
                print(decoded)


def run_check(
    name: str, command: list[str], timeout: int = 120, required: bool = True
) -> dict:
    """Run a validation check and capture results.

    ``required`` separates a mandatory tool from an optional one. A missing
    required tool is a FAILURE — the gate cannot verify what it claims to
    verify — while a missing optional tool is a clean SKIP. Both streams are
    returned: a gate that reports on stderr is still evidence its caller needs.
    """
    print_step(f"Running: {name}")
    try:
        result = subprocess.run(  # noqa: S603 -- internal gate argv list, no shell
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
        )
        passed = result.returncode == 0
        if passed:
            print_success(f"{name}: PASSED")
        else:
            print_error(f"{name}: FAILED")
            _print_failure_evidence(result.stdout, result.stderr)
        return {
            "name": name,
            "passed": passed,
            "output": result.stdout,
            "stderr": result.stderr,
            "skipped": False,
        }
    except subprocess.TimeoutExpired:
        print_error(f"{name}: TIMEOUT")
        return {
            "name": name,
            "passed": False,
            "output": "",
            "stderr": "",
            "skipped": False,
        }
    except FileNotFoundError:
        if required:
            print_error(f"{name}: required tool not found on PATH")
            return {
                "name": name,
                "passed": False,
                "output": "",
                "stderr": "",
                "skipped": False,
            }
        print_warning(f"{name}: optional tool not installed, skipping")
        return {
            "name": name,
            "passed": True,
            "output": "",
            "stderr": "",
            "skipped": True,
        }


#: The static gates are read-only and independent, so several at a time overlaps
#: their subprocess waits without starting an unbounded number of workers at once.
STATIC_GATE_WORKERS = min(8, os.cpu_count() or 4)


def run_check_batch(
    tasks: list[tuple[str, Callable[[], dict | None]]],
    *,
    sequential: bool = False,
    max_workers: int = STATIC_GATE_WORKERS,
) -> list[dict]:
    """Run independent gates concurrently and print them in task order.

    Each task is `(name, callable)`; the callable prints through the print_*
    helpers and returns a `run_check` dict, or None for a skipped gate.

    Output is captured on the worker thread and replayed on the main thread in
    TASK order, never completion order, so a parallel console run is
    byte-identical to `sequential=True`. `sequential=True` (or a single task) is
    the fallback: same order and no threads, for the case a gate misbehaves only
    under concurrency.

    Join is ALL. A raising task must not cancel the rest, because a gate that
    never ran reports nothing and the summary would silently lose it. The first
    exception is re-raised after every future has been collected; run
    `--sequential` to get the traceback at the point of failure instead.
    """
    if sequential or len(tasks) <= 1:
        results: list[dict] = []
        for _name, fn in tasks:
            result = fn()
            if result is not None:
                results.append(result)
        return results

    def _capture(fn: Callable[[], dict | None]) -> tuple[dict | None, list[str]]:
        _THREAD_LOG.lines = []
        try:
            result = fn()
        finally:
            lines = list(_THREAD_LOG.lines or [])
            _THREAD_LOG.lines = None
        return result, lines

    results = []
    first_error: BaseException | None = None
    with ThreadPoolExecutor(max_workers=min(max_workers, len(tasks))) as pool:
        futures = [pool.submit(_capture, fn) for _name, fn in tasks]
        for future in futures:
            try:
                result, lines = future.result()
            except BaseException as exc:  # noqa: BLE001 - re-raised after every task finished
                if first_error is None:
                    first_error = exc
                continue
            for line in lines:
                _emit(line)
            if result is not None:
                results.append(result)
    if first_error is not None:
        raise first_error
    return results


def print_summary(results: list[dict]) -> bool:
    """Print final summary report."""
    print_header("CHECKLIST SUMMARY")
    passed = sum(1 for r in results if r["passed"] and not r.get("skipped"))
    failed = sum(1 for r in results if not r["passed"] and not r.get("skipped"))
    skipped = sum(1 for r in results if r.get("skipped"))

    print(
        f"Total: {len(results)} "
        f"| {Colors.GREEN}Passed: {passed}{Colors.ENDC} "
        f"| {Colors.RED}Failed: {failed}{Colors.ENDC} "
        f"| {Colors.YELLOW}Skipped: {skipped}{Colors.ENDC}\n"
    )

    for r in results:
        icon = (
            f"{Colors.YELLOW}{SYM_WARN}{Colors.ENDC}"
            if r.get("skipped")
            else (
                f"{Colors.GREEN}{SYM_OK}{Colors.ENDC}"
                if r["passed"]
                else f"{Colors.RED}{SYM_BAD}{Colors.ENDC}"
            )
        )
        print(f"  {icon} {r['name']}")

    if failed > 0:
        print_error(f"\n{failed} check(s) FAILED — fix before proceeding")
        return False
    print_success("\nAll checks PASSED")
    return True


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, separate from main() so it can be tested without running
    the gate: checking that `--fast` exists and defaults correctly beats asserting
    it by executing a five-minute checklist."""
    parser = argparse.ArgumentParser(description="Master validation checklist")
    parser.add_argument("project", help="Project path to validate")
    parser.add_argument("--url", help="URL for performance checks")
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Skip the coverage ratchet (it re-runs the whole suite, ~3 min). Use "
        "while iterating; run the full gate before a commit.",
    )
    parser.add_argument(
        "--affected",
        action="store_true",
        help="Local loop only: run the subset tools/affected_tests.py selects and "
        "enforce coverage on the modules this change touched. Refused under CI. "
        "The default is the full gate.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="The complete gate: whole suite, full coverage ratchet. This is already "
        "the default; the flag exists so ship and CI can state it explicitly and "
        "cannot inherit a narrowed mode by accident.",
    )
    parser.add_argument(
        "--sequential",
        action="store_true",
        help="run static gates sequentially instead of in parallel",
    )
    return parser


def schema_validation_check(project_path: Path) -> dict | None:
    """Run the Agent Skills frontmatter validator as a required check.

    `make validate` ran it, but the checklist is what CI calls, so an agent without a
    description or a skill whose description exceeds the cap shipped green. No exists()
    guard: `run_check` treats a missing required tool as a failure, and a validator that
    quietly disappeared must not leave the gate green.
    """
    return run_check(
        "Validate Schemas",
        [sys.executable, str(project_path / "tools" / "validate_schemas.py")],
        timeout=120,
    )


def model_catalog_check(project_path: Path) -> dict | None:
    """Check that every declared model role resolves to a declared catalog id.

    Offline on purpose: the provider-listing half of `check_model_catalog.py` needs a key
    and a live endpoint, and CI has neither, but the roles block is static config - a role
    pointing at an id no catalog declares is drift whether or not the network is up. So
    this runs `--offline` and stays fast and key-free.
    """
    gate = project_path / "tools" / "check_model_catalog.py"
    if not gate.exists():
        print_warning("check_model_catalog.py not found, skipping Model Catalog")
        return None
    return run_check(
        "Model Catalog",
        [sys.executable, str(gate), "--offline"],
        timeout=60,
    )


def stdlib_only_check(project_path: Path) -> dict | None:
    """Run the SPEC section 4 gate: every harness script must be stdlib-only.

    Guarded like `boundary_audit_check`: the governance-only profile does not ship
    `check_stdlib_only.py` (measured: it is absent from `GOVERNANCE_PROFILE_FILES`), so a
    missing script is a legitimate SKIP there. Every other profile ships it, which is why
    this gate existing at all matters - it was red for weeks because nothing ran it.
    """
    gate = project_path / "tools" / "check_stdlib_only.py"
    if not gate.exists():
        print_warning("check_stdlib_only.py not found, skipping Stdlib Only")
        return None
    return run_check(
        "Stdlib Only",
        [sys.executable, str(gate), str(project_path)],
        timeout=120,
    )


def guard_hook_syntax_check(project_path: Path) -> dict | None:
    """Parse tools/guard_hook.py so a syntax error fails the gate.

    A deployed target on the governance profile ships no tools/guard_hook.py,
    so a missing file is a legitimate skip, not a failure. Parsing happens in
    process: a syntax error is one ast.parse call away and a subprocess only
    added start-up cost.
    """
    guard_hook = project_path / "tools" / "guard_hook.py"
    if not guard_hook.exists():
        print_warning("tools/guard_hook.py not found, skipping Guard Hook check")
        return None
    name = "Guard Hook Syntax"
    print_step(f"Running: {name}")
    try:
        ast.parse(guard_hook.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError, OSError) as exc:
        print_error(f"{name}: FAILED")
        return {
            "name": name,
            "passed": False,
            "output": str(exc),
            "stderr": "",
            "skipped": False,
        }
    print_success(f"{name}: PASSED")
    return {
        "name": name,
        "passed": True,
        "output": "",
        "stderr": "",
        "skipped": False,
    }


CI_ENV_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "GITHUB_WORKFLOW",
    "GITLAB_CI",
    "BUILDKITE",
    "TF_BUILD",
    "JENKINS_URL",
)


def ci_reason(environ: dict[str, str] | None = None) -> str | None:
    """Name the variable that marks this run as CI, or None for a local run.

    Refusing --affected is better than silently upgrading it: an agent that asked
    for the cheap path must be told it got the full gate, not left believing it ran
    a subset. The list covers the runners this harness is used from, plus the plain
    `CI` that most services set.
    """
    values = os.environ if environ is None else environ
    for name in CI_ENV_VARS:
        value = values.get(name)
        if value:
            return f"{name}={value}"
    return None


def main():
    # A non-UTF-8 console must not crash the gate part-way through a run: the
    # evidence of a failing check carries check marks and Vietnamese text.
    # Only undecodable characters change to "?"; the user's encoding stays.
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")
    parser = build_parser()
    args = parser.parse_args()

    if args.affected and args.full:
        print_error("--affected and --full are mutually exclusive")
        sys.exit(2)

    if args.affected:
        reason = ci_reason()
        if reason is not None:
            print_error(
                f"--affected refused: this looks like CI ({reason}). "
                "The full gate is the only valid mode here."
            )
            sys.exit(2)
        print_warning(
            "[LOCAL ONLY] affected mode: a subset of the tests, and coverage checked "
            "only on the modules this change touched. Not a ship gate."
        )

    project_path = Path(args.project).resolve()
    if not project_path.exists():
        print_error(f"Project path does not exist: {project_path}")
        sys.exit(1)

    ensure_mirrors(project_path)

    print_header("SOLO-CODE CHECKLIST")
    print(f"Project: {project_path}")

    npm = project_path / "package.json"

    # The static gates below are read-only and independent, so they run as one
    # batch. Each phase header is printed INSIDE the first task of that phase:
    # the batch replays a task's captured output in task order, so printing a
    # header before the batch would move it above the P0 gate's own lines.
    def secret_scan() -> dict | None:
        # P0: Security scan (scan for hardcoded secrets, exclude vendor dirs)
        print_header("P0: SECURITY")
        scanner = project_path / ".github/scripts/security_scan.py"
        if not scanner.exists():
            # A missing-script warning belongs to its own task, never to the
            # caller: printed before the batch it would land in the wrong place.
            print_warning("security_scan.py not found, skipping secret scan")
            return None
        return run_check(
            "Secret Scan",
            [sys.executable, str(scanner), str(project_path), "--strict"],
            timeout=120,
        )

    def ruff_gate() -> dict | None:
        # P1: Lint & Type Check
        print_header("P1: CODE QUALITY")
        return ruff_step(project_path, no_cache=args.full or ci_reason() is not None)

    def eslint_gate() -> dict | None:
        if not npm.exists():
            print_warning("No package.json found, skipping ESLint")
            return None
        return run_check(
            "ESLint",
            ["npx", "eslint", ".", "--max-warnings", "0"],
            timeout=120,
            required=False,
        )

    def fingerprint_gate() -> dict | None:
        # P2: Tests
        print_header("P2: TESTS")
        # Harness Fingerprint — the lock must match the shipped harness files
        return harness_fingerprint_check(project_path)

    def boundary_gate() -> dict | None:
        # Boundary Audit — ensure no project code leaked into harness dirs
        return boundary_audit_check(project_path)

    def stdlib_gate() -> dict | None:
        # Stdlib Only — SPEC section 4: no external dependency in any harness script
        return stdlib_only_check(project_path)

    def catalog_gate() -> dict | None:
        # Model Catalog — every declared model role must resolve offline
        return model_catalog_check(project_path)

    def text_gate() -> dict | None:
        # Text Hygiene — LF endings, no trailing space, final newline
        return text_hygiene_check(project_path)

    def bypass_gate() -> dict | None:
        # Bypass Claims — documented escape hatches must be read by code
        return bypass_claims_check(project_path)

    def eval_gate() -> dict | None:
        eval_script = project_path / ".github" / "scripts" / "eval_harness.py"
        if not eval_script.exists():
            print_warning("eval_harness.py not found, skipping Harness Eval")
            return None
        return run_check(
            "Harness Eval",
            [sys.executable, str(eval_script), str(project_path)],
            timeout=120,
        )

    def schema_gate() -> dict | None:
        return schema_validation_check(project_path)

    def guard_gate() -> dict | None:
        return guard_hook_syntax_check(project_path)

    def skips_gate() -> dict | None:
        # No-Skips Policy — an unjustified skip must fail the gate
        return no_skips_check(project_path)

    tasks: list[tuple[str, Callable[[], dict | None]]] = [
        ("Secret Scan", secret_scan),
        ("Ruff Linter", ruff_gate),
        ("ESLint", eslint_gate),
        ("Harness Fingerprint", fingerprint_gate),
        ("Boundary Audit", boundary_gate),
        ("Stdlib Only", stdlib_gate),
        ("Model Catalog", catalog_gate),
        ("Text Hygiene", text_gate),
        ("Bypass Claims", bypass_gate),
        ("Harness Eval", eval_gate),
        ("Validate Schemas", schema_gate),
        ("Guard Hook Syntax", guard_gate),
        ("No-Skips Policy", skips_gate),
    ]
    results = run_check_batch(tasks, sequential=args.sequential)

    # Python pytest suite under tools/. It normally runs once, inside the Coverage
    # Ratchet below; only a project the ratchet will not cover keeps this check.
    tools_dir = project_path / "tools"
    has_tests = tools_dir.is_dir() and any(tools_dir.rglob("test_*.py"))
    if has_tests and pytest_covered_by_ratchet(project_path, args.fast):
        print_warning(
            "Pytest: run by the Coverage Ratchet below (same command, same files) - "
            "not repeated here"
        )
    elif has_tests:
        # 1200 seconds, measured: five full runs of 2015 tests took 568 to 618 seconds,
        # so the previous 600 sat below the observed time and reported a false TIMEOUT.
        results.append(
            run_check(
                "Pytest",
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    str(tools_dir),
                    *_pytest_parallel_args(),
                ],
                timeout=1200,
            )
        )
    else:
        print_warning("No tools/ test suite found, skipping pytest")

    coverage_result = (
        None if args.fast else coverage_ratchet_check(project_path, args.affected)
    )
    if coverage_result is not None:
        results.append(coverage_result)

    # Runtime Contract — executable evidence for governed modules, advisory first
    runtime_result = runtime_contract_check(project_path)
    if runtime_result is not None:
        results.append(runtime_result)

    if npm.exists():
        results.append(
            run_check(
                "Tests",
                ["npm", "test", "--", "--passWithNoTests"],
                timeout=300,
                required=False,
            )
        )
    else:
        print_warning("No package.json found, skipping npm tests")

    # P3: Build check
    print_header("P3: BUILD")
    if npm.exists():
        results.append(
            run_check("Build", ["npm", "run", "build"], timeout=300, required=False)
        )

    all_passed = print_summary(results)
    sys.exit(0 if all_passed else 1)


def text_hygiene_check(project_path: Path) -> dict:
    """Run the text-hygiene gate: LF endings, no trailing space, final newline.

    Missing script is a legitimate SKIP (a deployed target may not carry it).
    """
    gate = project_path / "tools" / "check_text_hygiene.py"
    if not gate.exists():
        print_warning("check_text_hygiene.py not found, skipping Text Hygiene")
        return {"name": "Text Hygiene", "passed": True, "output": "", "skipped": True}
    return run_check(
        "Text Hygiene",
        [sys.executable, str(gate), str(project_path)],
        timeout=120,
    )


def bypass_claims_check(project_path: Path) -> dict:
    """Run the bypass-claims gate: documented escape hatches must be read by code.

    Missing script is a legitimate SKIP (a deployed target may not carry it).
    """
    gate = project_path / "tools" / "check_bypass_claims.py"
    if not gate.exists():
        print_warning("check_bypass_claims.py not found, skipping Bypass Claims")
        return {"name": "Bypass Claims", "passed": True, "output": "", "skipped": True}
    return run_check(
        "Bypass Claims",
        [sys.executable, str(gate), str(project_path)],
        timeout=120,
    )


if __name__ == "__main__":
    main()
