#!/usr/bin/env python3
"""
Coverage Gate — per-file coverage ratchet
==========================================
Tracks per-file coverage per platform; coverage may not regress except a drop
within COVERAGE_TOLERANCE (reported as a note). Test files are checked by
collected-test counts instead of numeric comparison.

Budget lives in `tools/config/coverage-budget.json`; platform sections are
independent because coverage percentages are not comparable across platforms.

Usage:
    python tools/coverage_gate.py             # enforce this platform's budget
    python tools/coverage_gate.py --update    # rewrite this platform's section
    python tools/coverage_gate.py --report    # show current coverage vs budget
    python tools/coverage_gate.py --capture   # emit a baseline when this platform has none
    python tools/coverage_gate.py --force-capture  # re-emit the baseline even when one exists
    python tools/coverage_gate.py --affected tools/garden.py  # ratchet the touched modules only
    python tools/coverage_gate.py --no-cache  # force a fresh whole-suite run
    python tools/coverage_gate.py --cache     # enable the local test cache (default offline CI off)
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    from tools import test_cache
except ImportError:  # pragma: no cover - script-dir import path
    import test_cache  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
BUDGET_FILE = ROOT / "tools" / "config" / "coverage-budget.json"

#: Overall percentage from the most recent whole-suite `run_coverage()` call,
#: read from coverage.json's `totals` block. None until a real run sets it, so a
#: caller that monkeypatched `run_coverage` leaves nothing stale behind.
LAST_TOTAL_COVERAGE: float | None = None
#: Production-only percentage from the most recent `run_coverage()` call:
#: 100 * sum(covered_lines) / sum(num_statements) over measured files whose
#: basename does not start with `test_`. None until a real run sets it.
LAST_PRODUCTION_COVERAGE: float | None = None
#: Collected-test counts from the most recent successful `run_coverage()` call,
#: stored together with the test paths that run selected (None = whole suite).
#: Cleared at the start of every run so a failed run never serves stale counts.
_COLLECTED_COUNTS_CACHE: tuple[list[str] | None, dict[str, int]] | None = None
COVERAGE_FILE = ROOT / ".coverage"

# Live-API tests: coverage depends on provider answers, so a drop says nothing
# about lost tests; exempt from the ratchet, never written by --update, still
# required to run.
RATCHET_EXEMPT = {"tools/test_e2e.py"}

# Percentage points a production file may lose before the ratchet fails. Files
# exercised through a subprocess are measured noisily (same commit measured 65.1%
# then 64.2% on CI), so a drop within tolerance is a note instead of a failure.
COVERAGE_TOLERANCE = 1.0

# A test file's percentage tracks platform skips, not test body content; a fall
# below this floor catches emptied bodies that still collect the same count.
TEST_FILE_COVERAGE_FLOOR = 20.0


class TestRunFailed(RuntimeError):  # noqa: N818 — the name pins the reported failure type
    """The suite ran but tests failed; reported separately from a coverage problem."""

    def __init__(self, summary: str, count: int):
        self.summary = summary
        self.count = count
        super().__init__(f"{count} test(s) failed: {summary}")


def is_test_file(path: str) -> bool:
    """A `test_` basename marks a test file, whatever directory holds it."""
    return Path(path).name.startswith("test_")


def load_budget(budget_file: Path = BUDGET_FILE) -> dict[str, dict[str, float]]:
    """Read the coverage budget as one section per platform.

    Returns {} when missing; an old flat `files` map is read as win32. Raises
    ValueError on malformed JSON or invalid percentages.
    """
    if not budget_file.exists():
        # `return` here made load_budget() return None, and --report then did
        # None.keys() -> AttributeError. Latent only while the budget file exists.
        return {}

    try:
        payload = json.loads(budget_file.read_text(encoding="utf-8"))
        platforms = payload.get("platforms")

        if platforms is None:
            # OLD shape: one flat map, measured on the Windows runner.
            files = payload.get("files", {})
            if not isinstance(files, dict):
                raise ValueError("budget must contain 'files' dict")
            platforms = {"win32": files} if files else {}

        if not isinstance(platforms, dict):
            raise ValueError("budget must contain 'platforms' dict")

        # Validate every platform section the same way
        for platform, files in platforms.items():
            if not isinstance(files, dict):
                raise ValueError(f"platform {platform} must map to a 'files' dict")
            for path, coverage in files.items():
                if (
                    not isinstance(coverage, int | float)
                    or coverage < 0
                    or coverage > 100
                ):
                    raise ValueError(
                        f"Invalid coverage for {platform}:{path}: {coverage} "
                        "(must be 0-100)"
                    )

        return platforms
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Malformed budget file: {exc}") from exc


def load_min_total(budget_file: Path = BUDGET_FILE) -> dict[str, float]:
    """Read the per-platform overall-coverage floor, or {} when none is set.

    Malformed input raises ValueError so a broken gate never silently drops its floor.
    """
    if not budget_file.exists():
        return {}
    try:
        payload = json.loads(budget_file.read_text(encoding="utf-8"))
        floors = payload.get("min_total")
        if floors is None:
            return {}
        if not isinstance(floors, dict):
            raise ValueError("min_total must map each platform to a percentage")
        for platform, floor in floors.items():
            if not isinstance(floor, int | float) or floor < 0 or floor > 100:
                raise ValueError(
                    f"Invalid min_total for {platform}: {floor} (must be 0-100)"
                )
        return {platform: float(f) for platform, f in floors.items()}
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Malformed budget file: {exc}") from exc


def load_test_counts(
    budget_file: Path = BUDGET_FILE,
) -> dict[str, dict[str, int]]:
    """Read collected-test baselines one section per platform, or {} if absent.

    Sibling of `platforms`; raises ValueError on malformed shapes or counts.
    """
    if not budget_file.exists():
        return {}

    try:
        payload = json.loads(budget_file.read_text(encoding="utf-8"))
        sections = payload.get("test_counts", {})

        if not isinstance(sections, dict):
            raise ValueError("budget must contain a 'test_counts' dict")

        for platform, counts in sections.items():
            if not isinstance(counts, dict):
                raise ValueError(
                    f"test_counts for {platform} must map to a 'file: count' dict"
                )
            for path, count in counts.items():
                # bool is an int subclass, so True would pass as a count of 1.
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    raise ValueError(
                        f"Invalid test count for {platform}:{path}: {count} "
                        "(must be a non-negative integer)"
                    )

        return sections
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Malformed budget file: {exc}") from exc


def save_budget(
    coverage_data: dict[str, float],
    budget_file: Path = BUDGET_FILE,
    platform: str | None = None,
    test_counts: dict[str, int] | None = None,
) -> None:
    """Save one platform's coverage budget, leaving other sections untouched.

    `test_counts` when given replaces this platform's counts; None preserves them.
    Refuses to overwrite a malformed budget; writes LF on every platform for git.
    """
    platform = platform or sys.platform
    budget_file.parent.mkdir(parents=True, exist_ok=True)

    platforms: dict[str, dict[str, float]] = {}
    counts: dict[str, dict[str, int]] = {}
    if budget_file.exists():
        # A malformed budget cannot be re-read, so the other platforms' sections are
        # unrecoverable from it. Refuse instead of rewriting from an empty dict: that
        # silently dropped every sibling section the file still held.
        try:
            platforms = load_budget(budget_file)
            counts = load_test_counts(budget_file)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"cannot update {budget_file}: {exc} - refusing to overwrite it"
            ) from exc
    platforms[platform] = dict(sorted(coverage_data.items()))
    if test_counts is not None:
        counts[platform] = dict(sorted(test_counts.items()))

    payload: dict[str, object] = {"platforms": platforms}
    if counts:
        payload["test_counts"] = counts

    # newline="\n": on Windows the default translation writes CRLF, which
    # contradicts .gitattributes (`* text=auto eol=lf`) and leaves the file
    # dirty until Git renormalises it. Write LF on every platform.
    budget_file.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _test_failure_detail(output: str) -> tuple[int, int, str]:
    """Extract (failed, collected, first failure) from pytest output; never silent pass."""
    failed = 0
    collected = 0
    reason = ""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("FAILED ") and not reason:
            reason = stripped[:200]
        match = re.search(r"(\d+)\s+failed.*?(\d+)\s+passed", stripped) or re.search(
            r"(\d+)\s+failed", stripped
        )
        if match and " in " in stripped:
            failed = int(match.group(1))
        passed_match = re.search(r"(\d+)\s+passed", stripped)
        if passed_match and " in " in stripped:
            collected += int(passed_match.group(1))
    return failed, collected + failed, reason or "the suite exited with an error"


def _coverage_env() -> dict[str, str]:
    """Environment for the main coverage run; enables sysmon on Python 3.12+."""
    env = dict(os.environ)
    if sys.version_info >= (3, 12) and "COVERAGE_CORE" not in os.environ:
        env["COVERAGE_CORE"] = "sysmon"
    return env


def _pytest_parallel_args() -> list[str]:
    """Run pytest under xdist when it is installed, otherwise stay sequential."""
    if importlib.util.find_spec("xdist") is None:
        return []
    return ["-n", "auto", "--dist", "loadfile"]


def cache_enabled_for_cli(argv: list[str] | None = None) -> bool:
    """Cache is on locally by default, off with --no-cache or under CI."""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--no-cache" in args:
        return False
    return not test_cache.is_ci()


def _invoke_run_coverage(cache_on: bool) -> dict[str, float]:
    """Call run_coverage(use_cache=...) without breaking zero-arg test stubs."""
    try:
        return run_coverage(use_cache=cache_on)
    except TypeError as exc:
        message = str(exc)
        if "use_cache" in message and "unexpected keyword" in message:
            return run_coverage()
        raise


def _to_posix_relative(path_value: object, root: Path | None = None) -> str:
    """Resolve a path value to a repo-relative POSIX path."""
    base = ROOT if root is None else Path(root)
    text = str(path_value).replace("\\", "/")
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(base.resolve()).as_posix()
        except (OSError, ValueError):
            return candidate.as_posix()
    while text.startswith("./"):
        text = text[2:]
    return text


#: A `test_` filename that is not a pytest suite: this module is imported by the
#: gate itself and holds no tests, so it must not be cached or counted.
NON_TEST_SUITE_FILES = frozenset({"test_cache.py"})


def _contains_tests(path: Path) -> bool:
    """True when the module defines a test function or a Test* class."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return True
    for node in ast.walk(tree):
        if isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef
        ) and node.name.startswith("test_"):
            return True
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            return True
    return False


def _enumerate_test_files() -> list[Path]:
    tools_dir = ROOT / "tools"
    try:
        return sorted(
            (
                path
                for path in tools_dir.glob("test_*.py")
                if path.is_file()
                and path.name not in NON_TEST_SUITE_FILES
                and _contains_tests(path)
            ),
            key=lambda path: path.as_posix(),
        )
    except OSError:
        return []


def _parse_coverage_report(
    payload: object,
) -> tuple[dict[str, int], dict[str, set[int]], dict[str, set[int]]] | None:
    """Parse statements, statement lines, and executed lines from coverage JSON."""
    raw_files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(raw_files, dict):
        return None
    statements: dict[str, int] = {}
    statement_lines: dict[str, set[int]] = {}
    executed_lines: dict[str, set[int]] = {}
    for raw_path, info in raw_files.items():
        if not isinstance(raw_path, str) or not isinstance(info, dict):
            continue
        summary_block = info.get("summary")
        if not isinstance(summary_block, dict):
            continue
        num_statements = summary_block.get("num_statements")
        if (
            isinstance(num_statements, bool)
            or not isinstance(num_statements, int)
            or num_statements < 0
        ):
            continue
        rel_path = _to_posix_relative(raw_path)
        statements[rel_path] = num_statements
        all_lines: set[int] = set()
        executed: set[int] = set()
        for field in ("executed_lines", "missing_lines"):
            raw_lines = info.get(field, [])
            if not isinstance(raw_lines, list):
                return None
            for line in raw_lines:
                if isinstance(line, bool) or not isinstance(line, int):
                    return None
                all_lines.add(line)
                if field == "executed_lines":
                    executed.add(line)
        statement_lines[rel_path] = all_lines
        executed_lines[rel_path] = executed
    if not statements:
        return None
    return statements, statement_lines, executed_lines


def _production_coverage_from_files(files: object) -> float | None:
    """Production-only coverage from coverage.json's per-file summaries."""
    if not isinstance(files, dict):
        return None
    covered = 0
    statements = 0
    for raw_path, info in files.items():
        if not isinstance(raw_path, str) or not isinstance(info, dict):
            continue
        if is_test_file(raw_path):
            continue
        summary = info.get("summary")
        if not isinstance(summary, dict):
            continue
        file_statements = summary.get("num_statements")
        file_covered = summary.get("covered_lines")
        if (
            isinstance(file_statements, bool)
            or not isinstance(file_statements, int)
            or file_statements <= 0
        ):
            continue
        if isinstance(file_covered, bool) or not isinstance(file_covered, int):
            continue
        statements += file_statements
        covered += file_covered
    if not statements:
        return None
    return round(100.0 * covered / statements, 2)


def _production_coverage_from_fragments(
    fragments: list[dict],
    extra_executed: dict[str, list[int]] | None = None,
    extra_statements: dict[str, int] | None = None,
) -> float | None:
    """Production-only coverage from cached per-test coverage fragments."""
    statements: dict[str, int] = {}
    executed: dict[str, set[int]] = {}
    for fragment in fragments:
        if not isinstance(fragment, dict):
            continue
        fragment_statements = fragment.get("statements") or {}
        fragment_executed = fragment.get("executed") or {}
        if isinstance(fragment_statements, dict):
            for path, count in fragment_statements.items():
                if (
                    isinstance(path, str)
                    and isinstance(count, int)
                    and not isinstance(count, bool)
                    and count > 0
                ):
                    statements[path] = count
        if isinstance(fragment_executed, dict):
            for path, lines in fragment_executed.items():
                if not isinstance(path, str) or not isinstance(lines, list):
                    continue
                bucket = executed.setdefault(path, set())
                for line in lines:
                    if isinstance(line, int) and not isinstance(line, bool):
                        bucket.add(line)
    if isinstance(extra_executed, dict):
        for path, lines in extra_executed.items():
            if not isinstance(path, str) or not isinstance(lines, list | set | tuple):
                continue
            bucket = executed.setdefault(path, set())
            for line in lines:
                if isinstance(line, int) and not isinstance(line, bool):
                    bucket.add(line)
    if isinstance(extra_statements, dict):
        for path, count in extra_statements.items():
            if (
                isinstance(path, str)
                and isinstance(count, int)
                and not isinstance(count, bool)
                and count >= 0
            ):
                statements[path] = count
    covered = 0
    total = 0
    for path, count in statements.items():
        if is_test_file(path):
            continue
        total += count
        covered += min(len(executed.get(path, set())), count)
    if not total:
        return None
    return round(100.0 * covered / total, 2)


def _run_cached_whole_suite() -> dict[str, float] | None:
    """Cached whole-suite path; None means fall back to the plain run."""
    global LAST_TOTAL_COVERAGE, LAST_PRODUCTION_COVERAGE, _COLLECTED_COUNTS_CACHE
    test_files = _enumerate_test_files()
    if not test_files:
        return None

    keys: dict[str, str] = {}
    hits: list[tuple[str, dict, dict]] = []
    to_run: list[str] = []
    # Compute at most once per run instead of global memoization so mid-process
    # edits never reuse a stale repo_tree_key, and skip git when no test needs it.
    repo_key_computed = False
    repo_key: str | None = None
    for path in test_files:
        rel = _to_posix_relative(path)
        if test_cache.is_uncacheable(path):
            to_run.append(rel)
            continue
        needs_repo_key = test_cache.is_repo_wide(path)
        if not needs_repo_key:
            affected_mod = test_cache._affected_tests_module()
            if hasattr(affected_mod, "has_dynamic_import"):
                needs_repo_key = affected_mod.has_dynamic_import(path)
        if needs_repo_key and not repo_key_computed:
            repo_key = test_cache.repo_tree_key(ROOT)
            repo_key_computed = True
        if needs_repo_key:
            key = test_cache.key_for(path, root=ROOT, repo_key=repo_key)
        else:
            key = test_cache.key_for(path, root=ROOT)
        if key is None:
            to_run.append(rel)
            continue
        keys[rel] = key
        hit = test_cache.lookup(rel, key)
        if hit is None:
            to_run.append(rel)
        else:
            entry, fragment = hit
            hits.append((rel, entry, fragment))

    total = len(test_files)
    if not to_run:
        fragments = [fragment for _, _, fragment in hits]
        files_coverage, overall, merged_counts = test_cache.merge_fragments(
            fragments,
            {rel: entry["collected_count"] for rel, entry, _ in hits},
        )
        LAST_TOTAL_COVERAGE = overall
        LAST_PRODUCTION_COVERAGE = _production_coverage_from_fragments(fragments)
        _COLLECTED_COUNTS_CACHE = (None, merged_counts)
        print(f"[CACHE] {len(hits)}/{total} test files reused from cache, 0 executed")
        return files_coverage

    fast_path = not any(rel in keys for rel in to_run)
    counts_fd, counts_name = tempfile.mkstemp(
        prefix="harness-test-counts-", suffix=".json"
    )
    os.close(counts_fd)
    counts_file = Path(counts_name)
    work_dir = Path(tempfile.mkdtemp(prefix="harness-test-cache-"))
    try:
        batch_json = work_dir / "coverage-batch.json"
        # The gate reads and cleans this exact path; pin the child env so an
        # inherited caller COVERAGE_FILE cannot redirect the batch data.
        data_file = ROOT / ".coverage"
        selected = list(to_run)
        ignores = ["--ignore=deepseek-harness-master"]
        covers = ["--cov=tools", "--cov=.claude", "--cov=.github/scripts"]
        argv = [
            sys.executable,
            "-m",
            "pytest",
            *selected,
            *ignores,
            *covers,
            *([] if fast_path else ["--cov-context=test"]),
            f"--cov-report=json:{batch_json}",
            "--cov-report=term-missing",
            "-q",
            *_pytest_parallel_args(),
        ]
        env = _coverage_env()
        env["HARNESS_TEST_COUNTS_OUT"] = str(counts_file)
        env["COVERAGE_FILE"] = str(data_file)
        # coverage 7.15 has no dynamic-context support under sysmon; the
        # context batch needs --cov-context=test, so force the working core.
        env["COVERAGE_CORE"] = "sysmon" if fast_path else "ctrace"
        started = time.perf_counter()
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            env=env,
            timeout=1800,
            check=False,
            cwd=ROOT,
        )
        duration = time.perf_counter() - started
        if (
            proc.returncode != 0
            and "no module named pytest" in (proc.stderr or "").lower()
        ):
            raise RuntimeError(
                "pytest not installed. Install with: pip install pytest pytest-cov"
            )
        if proc.returncode != 0:
            failed, collected, summary = _test_failure_detail(proc.stdout or "")
            if proc.returncode == 5 or collected == 0:
                raise TestRunFailed("no tests collected", 0)
            raise TestRunFailed(summary, failed or 1)

        if not batch_json.is_file() or (not fast_path and not data_file.is_file()):
            return None
        try:
            payload = json.loads(batch_json.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        parsed = _parse_coverage_report(payload)
        if parsed is None:
            return None
        statements, statement_lines, executed_lines = parsed

        try:
            raw_counts = json.loads(counts_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            raw_counts = {}
        fresh_counts: dict[str, int] = {}
        if isinstance(raw_counts, dict):
            for key_path, count in raw_counts.items():
                if (
                    isinstance(key_path, str)
                    and isinstance(count, int)
                    and not isinstance(count, bool)
                    and count > 0
                ):
                    fresh_counts[_to_posix_relative(key_path)] = count
        if not fresh_counts:
            return None
        # A candidate that collected zero tests is a helper module, not a suite:
        # drop it from fragments/merge/store but keep it in to_run next run so
        # a real suite cannot silently vanish.
        active_to_run = [rel for rel in to_run if rel in fresh_counts]
        combined_counts: dict[str, int] = {}
        for rel, entry, _ in hits:
            count = entry.get("collected_count")
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                combined_counts[rel] = count
        for rel in active_to_run:
            combined_counts[rel] = fresh_counts[rel]

        if fast_path:
            fragments = [fragment for _, _, fragment in hits]
            files_coverage, overall, merged_counts = test_cache.merge_fragments(
                fragments,
                combined_counts,
                extra_executed=executed_lines,
                extra_statements=statements,
            )
            LAST_TOTAL_COVERAGE = overall
            LAST_PRODUCTION_COVERAGE = _production_coverage_from_fragments(
                fragments,
                extra_executed=executed_lines,
                extra_statements=statements,
            )
            _COLLECTED_COUNTS_CACHE = (None, merged_counts)
            suite_total = len(hits) + len(active_to_run)
            print(
                f"[CACHE] {len(hits)}/{suite_total} test files reused from cache, "
                f"{len(active_to_run)} executed"
            )
            return files_coverage

        split = test_cache.split_coverage_data(
            data_file, statements, root=ROOT, statement_lines=statement_lines
        )
        if not split:
            return None
        fresh_fragments: list[dict] = []
        for rel in active_to_run:
            fragment = split.get(rel)
            if fragment is None:
                return None
            fresh_fragments.append(fragment)
        to_run_set = set(to_run)
        for extra_rel, fragment in split.items():
            if extra_rel not in to_run_set:
                fresh_fragments.append(fragment)

        hit_fragments = test_cache.filter_stale_fragments(
            [fragment for _, _, fragment in hits],
            statements,
        )
        merged_fragments = hit_fragments + fresh_fragments
        try:
            files_coverage, overall, merged_counts = test_cache.merge_fragments(
                merged_fragments,
                combined_counts,
            )
        except ValueError as exc:
            print(f"[CACHE] stale fragment mismatch ({exc}); falling back to plain run")
            return None
        for rel in active_to_run:
            if rel not in keys:
                continue
            count = fresh_counts[rel]
            test_cache.store(rel, keys[rel], split[rel], count, duration_s=duration)

        LAST_TOTAL_COVERAGE = overall
        LAST_PRODUCTION_COVERAGE = _production_coverage_from_fragments(merged_fragments)
        _COLLECTED_COUNTS_CACHE = (None, merged_counts)
        suite_total = len(hits) + len(active_to_run)
        print(
            f"[CACHE] {len(hits)}/{suite_total} test files reused from cache, "
            f"{len(active_to_run)} executed"
        )
        return files_coverage
    finally:
        counts_file.unlink(missing_ok=True)
        shutil.rmtree(work_dir, ignore_errors=True)
        with contextlib.suppress(OSError):
            (ROOT / "coverage.json").unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            COVERAGE_FILE.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            (ROOT / ".coverage").unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            for shard in ROOT.glob(".coverage.*"):
                shard.unlink(missing_ok=True)


def run_coverage(
    test_paths: list[str] | None = None,
    cov_targets: list[str] | None = None,
    use_cache: bool = False,
) -> dict[str, float]:
    """Run pytest with coverage and return per-file coverage percentages.

    Whole-suite by default; subsets pass DOTTED `cov_targets` because `--cov=path`
    makes pytest-cov write no coverage.json. Records collected test counts through
    `HARNESS_TEST_COUNTS_OUT` and stores overall coverage in LAST_TOTAL_COVERAGE.
    Cache applies only to the whole-suite run and is never used under CI.
    """
    global LAST_TOTAL_COVERAGE, LAST_PRODUCTION_COVERAGE, _COLLECTED_COUNTS_CACHE
    LAST_TOTAL_COVERAGE = None
    LAST_PRODUCTION_COVERAGE = None
    _COLLECTED_COUNTS_CACHE = None

    if use_cache and test_paths is None and cov_targets is None:
        if test_cache.is_ci():
            use_cache = False
        else:
            try:
                cached = _run_cached_whole_suite()
            except TestRunFailed:
                raise
            except Exception:  # noqa: BLE001 - cache is fail-open: fall back to plain run
                cached = None
            if cached is not None:
                return cached
            LAST_TOTAL_COVERAGE = None
            LAST_PRODUCTION_COVERAGE = None
            _COLLECTED_COUNTS_CACHE = None

    selected = ["tools/"] if test_paths is None else list(test_paths)
    ignores = [] if test_paths is not None else ["--ignore=deepseek-harness-master"]
    covers = (
        ["--cov=tools", "--cov=.claude", "--cov=.github/scripts"]
        if cov_targets is None
        else [f"--cov={target}" for target in cov_targets]
    )
    argv = [
        sys.executable,
        "-m",
        "pytest",
        *selected,
        *ignores,
        *covers,
        "--cov-report=json",
        "--cov-report=term-missing",
        "-q",
        *_pytest_parallel_args(),
    ]

    counts_fd, counts_name = tempfile.mkstemp(
        prefix="harness-test-counts-", suffix=".json"
    )
    os.close(counts_fd)
    counts_file = Path(counts_name)
    env = _coverage_env()
    env["HARNESS_TEST_COUNTS_OUT"] = str(counts_file)

    try:
        # Run pytest with coverage
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            env=env,
            # The suite measured ~866s locally (1935 tests) before the coverage
            # instrumentation, which adds roughly half again. 1800 leaves room for a
            # slower runner and still finishes inside the outer budget in checklist.py,
            # which must stay above this number or the inner limit can never be reached.
            timeout=1800,
            check=False,
            cwd=ROOT,
        )

        # A missing pytest module is reported as a failed run with the standard
        # "No module named pytest" message; name the install command instead of
        # blaming the tests. Case-insensitive because the wording varies by Python.
        if (
            proc.returncode != 0
            and "no module named pytest" in (proc.stderr or "").lower()
        ):
            raise RuntimeError(
                "pytest not installed. Install with: pip install pytest pytest-cov"
            )

        # A red suite still writes coverage.json, so measuring after this point would
        # report a green ratchet over a failing run. Exit codes 1 means "tests failed";
        # 5 means "no tests collected", which is its own failure here, because a budget
        # whose tests vanished must not read as maintained.
        if proc.returncode != 0:
            failed, collected, summary = _test_failure_detail(proc.stdout or "")
            if proc.returncode == 5 or collected == 0:
                raise TestRunFailed("no tests collected", 0)
            raise TestRunFailed(summary, failed or 1)

        # Coverage writes to coverage.json by default
        coverage_json = ROOT / "coverage.json"

        if not coverage_json.exists():
            # Check if pytest-cov is the issue
            if "--cov" in proc.stderr or "unrecognized arguments" in proc.stderr:
                raise RuntimeError(
                    "pytest-cov not installed. Install with: pip install pytest-cov"
                )
            raise RuntimeError(
                f"coverage.json not found. pytest output:\n{proc.stdout}\n{proc.stderr}"
            )

        try:
            data = json.loads(coverage_json.read_text(encoding="utf-8"))
            totals = data.get("totals")
            if isinstance(totals, dict) and "percent_covered" in totals:
                LAST_TOTAL_COVERAGE = round(float(totals["percent_covered"]), 2)
            LAST_PRODUCTION_COVERAGE = _production_coverage_from_files(
                data.get("files", {})
            )
        finally:
            # Clean up coverage files
            coverage_json.unlink(missing_ok=True)
            COVERAGE_FILE.unlink(missing_ok=True)
            # xdist workers write one shard per worker (`.coverage.hostname.pid`).
            try:
                for shard in ROOT.glob(".coverage.*"):
                    shard.unlink(missing_ok=True)
            except OSError:
                pass

        # The hook writes the collected counts during this same run; a missing or
        # unreadable file means the hook did not run, so collect_test_counts() falls
        # back to its own collect-only subprocess.
        try:
            collected_counts = json.loads(counts_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            collected_counts = {}
        if isinstance(collected_counts, dict) and collected_counts:
            _COLLECTED_COUNTS_CACHE = (
                None if test_paths is None else list(test_paths),
                collected_counts,
            )
    finally:
        counts_file.unlink(missing_ok=True)

    # Extract per-file coverage
    files_coverage = {}
    for file_path, file_data in data.get("files", {}).items():
        summary = file_data.get("summary", {})
        percent = summary.get("percent_covered", 0.0)

        # Normalize path to relative from ROOT
        try:
            rel_path = Path(file_path).relative_to(ROOT).as_posix()
        except ValueError:
            # coverage.py writes relative paths when run from ROOT, so there is
            # nothing to strip. Keep the POSIX form anyway: on Windows the native
            # form (`tools\gate.py`) matches none of the committed budget keys.
            rel_path = Path(file_path).as_posix()

        files_coverage[rel_path] = round(percent, 2)

    return files_coverage


def staged_change_set() -> list[str]:
    """Return staged paths, or [] outside a repository."""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", "diff", "--cached", "--name-only"],  # noqa: S607 - resolved via PATH
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=ROOT,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]


def affected_coverage(changed: list[str]) -> int:
    """Ratchet only the budgeted modules touched by `changed`, in one pytest run.

    Returns 0 maintained, 1 regression/unmeasurable, 2 cannot narrow (caller falls
    back to the full ratchet). The subset runs once with `--cov` already applied.
    """
    sys.path.insert(0, str(ROOT / "tools"))
    import affected_tests  # sibling tool, imported where it is used

    if not changed:
        print("[SKIP] affected: nothing staged, so nothing to narrow")
        return 2

    paths, reason = affected_tests.select(changed)
    if not paths:
        print(f"[SKIP] affected cannot narrow this change: {reason}")
        return 2

    budget_platform = load_budget().get(sys.platform, {})
    test_counts = load_test_counts().get(sys.platform)

    production = [
        path
        for path in changed
        if path.replace("\\", "/").startswith("tools/")
        and path.replace("\\", "/").endswith(".py")
        and "/test_" not in path.replace("\\", "/")
        and not path.replace("\\", "/").split("/")[-1].startswith("test_")
        and path.replace("\\", "/") in budget_platform
    ]
    cov_targets = [
        path.replace("\\", "/")[:-3].replace("/", ".") for path in production
    ]

    print(f"Running affected coverage on {len(paths)} test file(s)...")
    try:
        current = run_coverage(paths, cov_targets or None)
    except TestRunFailed as exc:
        print(f"[FAIL] tests failed, so coverage cannot be enforced: {exc.summary}")
        print(
            f"       {exc.count} failing test(s). Fix the tests; "
            "the coverage budget is not the problem."
        )
        return 1
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"[FAIL] affected coverage run: {exc}")
        return 1

    violations: list[str] = []
    checked = 0
    for module in production:
        old = budget_platform[module]
        new = current.get(module)
        if new is None:
            violations.append(
                f"  {module}: budgeted at {old:.2f}% but did not run - the selected "
                "tests no longer import it"
            )
            continue
        checked += 1
        if new < old:
            violations.append(
                f"  {module}: {old:.2f}% -> {new:.2f}% (-{old - new:.2f}%)"
            )

    # test_counts is how a deleted test body is caught, and it costs nothing here:
    # the subset already ran, so collect from that same subset.
    touched_tests = {
        path.replace("\\", "/")
        for path in changed
        if path.replace("\\", "/").split("/")[-1].startswith("test_")
    }
    if test_counts and touched_tests:
        collected = collect_test_counts(paths)
        counts_ok, count_violations = check_test_counts(
            {k: v for k, v in test_counts.items() if k in touched_tests}, collected
        )
        violations.extend(count_violations)

    skipped = len(budget_platform) - len(production)
    print(
        f"[AFFECTED] coverage checked on {checked} module(s); {len(paths)} test file(s)"
    )
    print(
        f"[AFFECTED] {skipped} budgeted file(s) not run - the full ratchet covers them"
    )
    print("[AFFECTED] full ratchet: --full, the ship command, and CI")
    if violations:
        print(f"\n[FAIL] {len(violations)} affected coverage violation(s):")
        for violation in violations:
            print(violation)
        return 1
    print("\n[OK] Affected coverage maintained.")
    return 0


def collect_test_counts(test_paths: list[str] | None = None) -> dict[str, int]:
    """Count tests each test file collects on this platform.

    Reuses counts cached by a matching successful `run_coverage()`; otherwise runs
    `pytest --collect-only -q -p no:cacheprovider`. A failed collection returns {}.
    `test_paths` narrows to specific files; None keeps whole-suite behaviour.
    """
    if _COLLECTED_COUNTS_CACHE is not None:
        cached_selected, cached_counts = _COLLECTED_COUNTS_CACHE
        if test_paths is None:
            if cached_selected is None:
                return dict(cached_counts)
        elif cached_selected is not None and list(test_paths) == cached_selected:
            requested = {Path(path).as_posix() for path in test_paths}
            return {
                path: count
                for path, count in cached_counts.items()
                if path in requested
            }

    selected = ["tools/"] if test_paths is None else list(test_paths)
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                sys.executable,
                "-m",
                "pytest",
                *selected,
                "--collect-only",
                "-q",
                "-p",
                "no:cacheprovider",
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            cwd=ROOT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[WARN] test collection failed: {exc} - test counts were not verified")
        return {}

    if proc.returncode != 0:
        print(
            f"[WARN] test collection failed (exit {proc.returncode}) - "
            "test counts were not verified"
        )
        return {}

    counts: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        if "::" not in line:
            continue
        path = Path(line.split("::", 1)[0].strip()).as_posix()
        counts[path] = counts.get(path, 0) + 1
    return counts


def check_ratchet(
    platforms: dict[str, dict[str, float]],
    current: dict[str, float],
    notes: list[str] | None = None,
    test_files: set[str] | None = None,
) -> tuple[bool, list[str]]:
    """Check per-file coverage on the current platform against its budget.

    Only `platforms[sys.platform]` is compared. Drops within COVERAGE_TOLERANCE
    are notes; test files are not compared numerically except a collapse below
    TEST_FILE_COVERAGE_FLOOR. Missing test/exempt files still fail (deleted tests).
    Returns (passed, violations).
    """
    if notes is None:
        notes = []
    violations = []

    budget = platforms.get(sys.platform)
    if budget is None:
        return True, []

    # Exempt files are not compared, so an oscillating live-API file can neither
    # raise a violation nor be counted as a path-mismatch casualty. It must still
    # run, though: an absent entry means its tests were deleted or failed to collect.
    # Test files are skipped for the same reason: their number tracks which tests
    # this platform executed, not how much production code the suite reaches.
    tracked = {
        path: old_coverage
        for path, old_coverage in budget.items()
        if path not in RATCHET_EXEMPT and not is_test_file(path)
    }
    for path in sorted(budget):
        if path in RATCHET_EXEMPT and path not in current:
            violations.append(
                f"{path} is exempt from coverage, but it did not run at all - "
                "deleted tests, or a collection error?"
            )
        elif is_test_file(path) and path not in current:
            violations.append(
                f"{path} is a test file, so its coverage is not compared, but it "
                "did not run at all - deleted tests, or a collection error?"
            )

    # A whole-platform separator difference shows up as "every file dropped to
    # 0%". A genuine regression removes one or two files, never half of them, so
    # below that threshold the per-file report is still authoritative. When the
    # threshold trips, the present files are still compared: the diagnostic
    # explains the missing majority, not why a surviving file fell.
    missing = [path for path in tracked if path not in current]
    mismatch = bool(tracked) and len(missing) * 2 > len(tracked)
    if mismatch:
        violations.append(
            f"path mismatch: {len(missing)} of {len(tracked)} budget entries are "
            "missing from this run (Windows vs POSIX separators?) - run "
            "python tools/coverage_gate.py --update"
        )

    for file_path, old_coverage in tracked.items():
        if mismatch and file_path not in current:
            continue
        new_coverage = current.get(file_path, 0.0)

        if new_coverage < old_coverage:
            diff = old_coverage - new_coverage
            if diff <= COVERAGE_TOLERANCE:
                notes.append(
                    f"  [NOTE] {file_path}: {old_coverage:.1f}% -> "
                    f"{new_coverage:.1f}% (-{diff:.1f}%, within tolerance)"
                )
            else:
                violations.append(
                    f"  {file_path}: {old_coverage:.1f}% -> {new_coverage:.1f}% "
                    f"(-{diff:.1f}%)"
                )

    # A test file whose bodies were deleted still collects and still appears in the
    # run, so it never reaches the "did not run at all" message. Its percentage
    # collapses instead, which is the only signal left - the count check catches a
    # deleted function, this catches emptied bodies.
    test_paths = (
        test_files
        if test_files is not None
        else {path for path in budget if is_test_file(path)}
    )
    for file_path in sorted(test_paths):
        # The live-API exemption covers the floor too: its percentage tracks the
        # provider, not the suite, so it is never floored.
        if file_path in RATCHET_EXEMPT or file_path not in budget:
            continue
        if file_path not in current:
            continue
        old_coverage = budget[file_path]
        new_coverage = current[file_path]
        if new_coverage < TEST_FILE_COVERAGE_FLOOR < old_coverage:
            violations.append(
                f"  {file_path}: {old_coverage:.1f}% -> {new_coverage:.1f}% "
                f"(below the {TEST_FILE_COVERAGE_FLOOR:.0f}% test-file floor) - "
                "test bodies were deleted, not skipped"
            )

    return len(violations) == 0, violations


def check_floor(
    floor: float | None,
    total: float | None,
    notes: list[str],
) -> tuple[bool, list[str]]:
    """Compare overall suite coverage with the configured floor.

    No floor, or no total measured, returns a note rather than a silent pass.
    """
    if floor is None:
        return True, []
    if total is None:
        notes.append(
            "[SKIP] overall coverage total was not measured; the global floor "
            f"of {floor:.1f}% was not enforced"
        )
        return True, []
    if total < floor:
        return False, [f"overall coverage {total:.2f}% is below the {floor:.1f}% floor"]
    return True, []


def check_test_counts(
    recorded: dict[str, int] | None,
    collected: dict[str, int],
    notes: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """Check no test file collects fewer tests than its recorded baseline.

    `recorded` None means counts are not configured for this platform (a note, not
    a failure). Returns (passed, violations) naming files that lost tests.
    """
    if notes is None:
        notes = []
    if recorded is None:
        notes.append(
            f"  [NOTE] test-count enforcement is not configured for {sys.platform} - "
            "run python tools/coverage_gate.py --update to record it"
        )
        return True, []

    violations = []
    for path in sorted(recorded):
        old_count = recorded[path]
        # A recorded file missing from the run collects zero tests: same failure,
        # and the message names both numbers so the -N is the drop that was seen.
        new_count = collected.get(path, 0)
        if new_count < old_count:
            violations.append(
                f"  {path}: {old_count} collected tests -> {new_count} "
                f"(-{old_count - new_count}) - tests were deleted"
            )

    return len(violations) == 0, violations


def check_budget_paths(
    platforms: dict[str, dict[str, float]],
    root: Path = ROOT,
) -> tuple[bool, list[str]]:
    """Verify every budgeted path in every platform section exists on disk."""
    violations: list[str] = []
    for platform in sorted(platforms):
        for path in sorted(platforms[platform]):
            if not (root / path).exists():
                violations.append(
                    f"  {platform}: {path} does not exist on disk - "
                    "remove the key or restore the file"
                )
    return len(violations) == 0, violations


BASELINE_CHUNK_SIZE = 3000
"""Characters per emitted baseline chunk; GitHub truncates annotations at 4096."""


def chunk_baseline(
    section: dict[str, float | int], chunk_size: int = BASELINE_CHUNK_SIZE
) -> list[str]:
    """Split compact JSON into annotation-safe slices that concatenate exactly."""
    payload = json.dumps(section, separators=(",", ":"), sort_keys=True)
    return [
        payload[offset : offset + chunk_size]
        for offset in range(0, len(payload), chunk_size)
    ] or [payload]


def harness_tests_present(root: Path) -> bool:
    """Does this checkout contain the harness's own tests (`tools/test_*.py`)?"""
    return any((root / "tools").glob("test_*.py"))


def main() -> int:
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__.strip())
        return 0

    if "--affected" in sys.argv:
        index = sys.argv.index("--affected")
        changed = [item for item in sys.argv[index + 1 :] if not item.startswith("--")]
        if not changed:
            changed = staged_change_set()
        if changed:
            print(f"[AFFECTED] change set: {', '.join(sorted(changed))}")
        code = affected_coverage(changed)
        if code == 2:
            print("[FALLBACK] running the full ratchet instead")
            code = _full_ratchet()
        return code

    if "--update" in sys.argv:
        # Read the existing budget before paying for a coverage run: a malformed
        # file must fail here and stay untouched, not after the suite has run.
        # A missing file is a first run, and load_budget() returns {} for it.
        try:
            existing = load_budget().get(sys.platform, {})
            # Validate the sibling section too, so a malformed test_counts refuses
            # here, before the suite runs, rather than at save time.
            load_test_counts()
        except (OSError, ValueError) as exc:
            print(f"[FAIL] coverage budget {BUDGET_FILE}: {exc}")
            return 1

        print("Running coverage...")
        try:
            current = _invoke_run_coverage(cache_enabled_for_cli())
        except TestRunFailed as exc:
            print(f"[FAIL] tests failed, so coverage cannot be enforced: {exc.summary}")
            print(
                f"       {exc.count} failing test(s). Fix the tests; "
                "the coverage budget is not the problem."
            )
            return 1
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            print(f"[FAIL] coverage run: {exc}")
            return 1

        # A live-API file's coverage tracks the network, not the suite, so it is
        # never a baseline. Drop it from this run, and re-add a pre-existing entry
        # only when the file actually ran: a deleted file must not outlive itself.
        # The other platforms' sections are not measured by this run, so only
        # this platform's baseline is refreshed; save_budget() keeps the rest.
        skipped = [path for path in current if path in RATCHET_EXEMPT]
        for path in skipped:
            del current[path]
        for path, saved_coverage in existing.items():
            if path in RATCHET_EXEMPT and path in skipped:
                current[path] = saved_coverage

        # Counted after coverage because the coverage run takes minutes, and a
        # failed collection must not replace a recorded baseline with {}.
        counts = collect_test_counts()

        try:
            save_budget(current, test_counts=counts or None)
        except (OSError, ValueError) as exc:
            print(f"[FAIL] saving budget: {exc}")
            return 1
        if skipped:
            print(
                f"[SKIP] {len(skipped)} live-API file(s) not written to the budget: "
                "coverage depends on whether the provider answered"
            )
        print(f"[OK] Updated budget: {len(current)} files tracked")
        if counts:
            print(f"     Test counts recorded for {len(counts)} file(s)")
        else:
            print("     Test counts NOT recorded: collection failed")
        print(f"     Saved to: {BUDGET_FILE}")
        return 0

    if "--report" in sys.argv:
        try:
            # Another platform's baselines would read as mass regressions here.
            budget = load_budget().get(sys.platform, {})
            current = _invoke_run_coverage(cache_enabled_for_cli())
        except TestRunFailed as exc:
            print(f"[FAIL] tests failed, so coverage cannot be enforced: {exc.summary}")
            print(
                f"       {exc.count} failing test(s). Fix the tests; "
                "the coverage budget is not the problem."
            )
            return 1
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"[FAIL] coverage report: {exc}")
            return 1

        print("File Coverage Report")
        print("=" * 70)
        if LAST_TOTAL_COVERAGE is not None:
            print(f"Overall coverage    : {LAST_TOTAL_COVERAGE:.2f}%")
        if LAST_PRODUCTION_COVERAGE is not None:
            print(f"Production-only coverage: {LAST_PRODUCTION_COVERAGE:.2f}%")

        all_files = sorted(set(budget.keys()) | set(current.keys()))

        for file_path in all_files:
            # --report must not call an exempt file a regression while enforcement
            # passes it.
            if file_path in RATCHET_EXEMPT:
                continue

            old = budget.get(file_path)
            new = current.get(file_path)

            if old is None:
                print(f"  [NEW]  {file_path}: {new:.1f}%")
            elif new is None:
                print(f"  [GONE] {file_path}: was {old:.1f}%")
            elif new < old:
                print(
                    f"  [DOWN] {file_path}: {old:.1f}% -> {new:.1f}% (-{old - new:.1f}%)"
                )
            elif new > old:
                print(
                    f"  [UP]   {file_path}: {old:.1f}% -> {new:.1f}% (+{new - old:.1f}%)"
                )
            else:
                print(f"  [OK]   {file_path}: {new:.1f}%")

        return 0

    # `--force-capture` (or `--capture --force`) re-measures a platform that already
    # has a baseline. The committed baseline goes stale when the code it was measured
    # against changes: the ratchet then fails, and the plain --capture stays silent
    # because a baseline is present, so the new numbers never reach the log.
    force_capture = "--force-capture" in sys.argv or (
        "--capture" in sys.argv and "--force" in sys.argv
    )
    if "--capture" in sys.argv or force_capture:
        try:
            platforms = load_budget()
            recorded_counts = load_test_counts()
        except (OSError, ValueError) as exc:
            print(f"[FAIL] coverage budget: {exc}")
            return 1

        # A workflow cannot commit, so an unbudgeted runner hands its measured
        # baseline back through the log for a human to paste into the budget. The
        # two sections are captured independently: a platform can have coverage but
        # no counts (the section was added later), and that half is still useful.
        has_baseline = sys.platform in platforms
        has_counts = recorded_counts.get(sys.platform) is not None

        if has_baseline and has_counts and not force_capture:
            return 0

        if force_capture or not has_baseline:
            try:
                current = _invoke_run_coverage(cache_enabled_for_cli())
            except TestRunFailed as exc:
                print(
                    f"[FAIL] tests failed, so coverage cannot be enforced: {exc.summary}"
                )
                print(
                    f"       {exc.count} failing test(s). Fix the tests; "
                    "the coverage budget is not the problem."
                )
                return 1
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                print(f"[FAIL] coverage run: {exc}")
                return 1

            # The set --update would write for a platform with no history: a
            # live-API file stays out, because its number tracks the provider, not
            # the suite.
            for path in [path for path in current if path in RATCHET_EXEMPT]:
                del current[path]

            chunks = chunk_baseline(current)
            count = len(chunks)
            for index, chunk in enumerate(chunks, start=1):
                print(f"COVERAGE_BASELINE {sys.platform} {index}/{count} {chunk}")

        if not has_counts:
            counts = collect_test_counts()
            # {} means collection failed: collect_test_counts() already warned, and
            # emitting an empty baseline would claim the platform collects no tests.
            if counts:
                chunks = chunk_baseline(counts)
                count = len(chunks)
                for index, chunk in enumerate(chunks, start=1):
                    print(f"TEST_COUNTS {sys.platform} {index}/{count} {chunk}")

        return 0

    # Default: enforce budget
    return _full_ratchet()


def _full_ratchet() -> int:
    """Enforce every budgeted file; a deployed runtime copy with no tests skips."""

    if not harness_tests_present(ROOT):
        print(
            "[SKIP] No tools/test_*.py in this checkout: a deployed runtime copy has no harness"
        )
        print(
            "       tests, so the coverage baselines do not apply here. Nothing to enforce."
        )
        return 0

    try:
        platforms = load_budget()
        test_counts = load_test_counts()
        min_total = load_min_total()
    except (OSError, ValueError) as exc:
        print(f"[FAIL] coverage budget: {exc}")
        return 1

    if not platforms:
        print("[WARN] No coverage budget found. Run with --update to create one.")
        return 0

    if sys.platform not in platforms:
        enforced = ", ".join(sorted(platforms))
        print(
            f"[SKIP] no coverage baseline for {sys.platform}; the enforced "
            f"baselines are: {enforced}. Run --update on this platform to add one."
        )
        return 0

    # An empty section enforces nothing, so a green [OK] would claim a guarantee the
    # budget does not hold. Fail instead, and name the command that fills it.
    if not platforms[sys.platform]:
        print(
            f"[FAIL] the baseline for {sys.platform} is empty - "
            "run --update on this platform"
        )
        return 1

    paths_ok, stale_violations = check_budget_paths(platforms, ROOT)
    if not paths_ok:
        for violation in stale_violations:
            print(violation)
        print(
            f"[FAIL] {len(stale_violations)} stale budget key(s) reference missing files."
        )
        return 1

    print("Running coverage...")
    try:
        current = _invoke_run_coverage(cache_enabled_for_cli())
    except TestRunFailed as exc:
        print(f"[FAIL] tests failed, so coverage cannot be enforced: {exc.summary}")
        print(
            f"       {exc.count} failing test(s). Fix the tests; "
            "the coverage budget is not the problem."
        )
        return 1
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"[FAIL] coverage run: {exc}")
        return 1

    notes: list[str] = []
    tracked_test_files = {
        path for path in platforms[sys.platform] if is_test_file(path)
    }
    passed, violations = check_ratchet(platforms, current, notes, tracked_test_files)

    floor = min_total.get(sys.platform)
    floor_passed, floor_violations = check_floor(floor, LAST_TOTAL_COVERAGE, notes)
    passed = passed and floor_passed
    violations.extend(floor_violations)

    recorded_test_counts = test_counts.get(sys.platform)
    collected_test_counts = collect_test_counts()
    counts_passed, count_violations = check_test_counts(
        recorded_test_counts, collected_test_counts, notes
    )
    passed = passed and counts_passed
    violations.extend(count_violations)

    print(f"Files tracked       : {len(platforms[sys.platform])}")
    print(f"Files in current run: {len(current)}")
    if LAST_TOTAL_COVERAGE is not None:
        floor_label = f" (floor {floor:.1f}%)" if floor is not None else ""
        print(f"Overall coverage    : {LAST_TOTAL_COVERAGE:.2f}%{floor_label}")
    if LAST_PRODUCTION_COVERAGE is not None:
        print(f"Production-only coverage: {LAST_PRODUCTION_COVERAGE:.2f}%")
    if recorded_test_counts is not None:
        print(f"Test files tracked  : {len(recorded_test_counts)}")

    for note in notes:
        print(note)

    if not passed:
        print(f"\n[FAIL] {len(violations)} coverage/test-count violation(s):")
        for violation in violations:
            print(violation)
        print(
            "\nFix the coverage regressions, or run with --update to accept "
            "the new baseline (requires justification in review)."
        )
        return 1

    # Check for improvements
    improvements = []
    for file_path, new_coverage in current.items():
        old_coverage = platforms[sys.platform].get(file_path, 0.0)
        if new_coverage > old_coverage:
            diff = new_coverage - old_coverage
            improvements.append(f"  {file_path}: +{diff:.1f}%")

    if improvements:
        print(f"\n[OK] Coverage improved for {len(improvements)} file(s):")
        for imp in improvements[:5]:  # Show first 5
            print(imp)
        if len(improvements) > 5:
            print(f"  ... and {len(improvements) - 5} more")
        print("\nRun with --update to lock in these gains.")
        return 0

    print("\n[OK] Coverage maintained.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
