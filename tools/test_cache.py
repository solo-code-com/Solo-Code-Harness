#!/usr/bin/env python3
"""Content-addressed test and coverage cache for the coverage gate.

A test file's result and its slice of the coverage data are stored under a key
derived from the file, its transitive local imports, the interpreter/platform,
and the global inputs that can change every run. A warm cache lets the coverage
gate skip the files whose inputs have not changed.

Everything here is deterministic, stdlib-only, and fail-open: a corrupt or
unreadable cache artifact is a miss, never an exception.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess  # noqa: S404 - fixed git argv, no shell
import sys
import tempfile
import token
import tokenize
import zlib
from pathlib import Path

try:
    from tools import workspace_snapshot
except ImportError:  # pragma: no cover - script-dir import path
    import workspace_snapshot  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
CACHE_DIR = ROOT / ".solocode" / "test-cache"

SCHEMA = 3
MAX_ENTRIES = 500

CI_ENV_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "GITHUB_WORKFLOW",
    "GITLAB_CI",
    "BUILDKITE",
    "TF_BUILD",
    "JENKINS_URL",
)

GLOBAL_INPUTS = (
    "pyproject.toml",
    "tools/conftest.py",
    "tools/_common.py",
    "tools/_delegate_test_helpers.py",
    "tools/coverage_gate.py",
    "tools/test_cache.py",
    "tools/affected_tests.py",
)

REPO_WIDE_TEST_FILES = frozenset(
    {
        "test_garden.py",
        "test_security_scan_rules.py",
        "test_deploy.py",
        "test_repo_ignore_rules.py",
        "test_check_lint_budget.py",
        "test_stdlib_only.py",
        "test_text_hygiene.py",
        "test_bypass_claims.py",
    }
)

# Volatile paths excluded from repo_tree_key: .harness-tmp/ holds tool output
# rewritten while a run is in progress, and caches/bytecode are regenerated noise.
REPO_TREE_SKIP = (
    ".harness-tmp/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".solocode/",
    ".venv/",
    "__pycache__/",
    ".coverage",
    ".pyc",
)

_AFFECTED_MODULE = None


def is_ci(environ: dict[str, str] | None = None) -> bool:
    """True when any CI marker variable is set and non-empty."""
    values = os.environ if environ is None else environ
    return any(values.get(name) for name in CI_ENV_VARS)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return


def is_repo_wide(test_file: Path | str) -> bool:
    """True for the repo-wide suites keyed by the whole repo tree."""
    return Path(str(test_file)).name in REPO_WIDE_TEST_FILES


def is_uncacheable(test_file: Path | str) -> bool:
    """No test file is uncacheable any more; repo-wide suites are cached."""
    return False


def clear_repo_tree_cache() -> None:
    """No-op kept for backward compatibility (repo_tree_key is never memoized)."""
    return None


def _git_head(base: Path) -> str | None:
    """Return HEAD sha, a fixed marker outside git, or None on call failure."""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed git argv, no shell
            ["git", "-C", str(base), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return "no-git-head"
    head = (proc.stdout or "").strip()
    return head or "no-git-head"


def repo_tree_key(root: Path | None = None) -> str | None:
    """Key over the whole repo tree, git HEAD, and global inputs (never memoized)."""
    base = ROOT if root is None else Path(root)
    try:
        snapshot = workspace_snapshot.snapshot_workspace(base)
    except Exception:  # noqa: BLE001 - cache keys are fail-open, never crash
        return None
    if not isinstance(snapshot, dict):
        return None
    head = _git_head(base)
    if head is None:
        return None
    lines = []
    for path, digest in sorted(snapshot.items()):
        normalized = str(path).replace("\\", "/")
        if any(
            (
                normalized.startswith(pattern)
                or normalized == pattern.rstrip("/")
                or f"/{pattern}" in normalized
            )
            if pattern.endswith("/")
            else (
                normalized.endswith(pattern)
                or Path(normalized).name.startswith(".coverage")
            )
            for pattern in REPO_TREE_SKIP
        ):
            continue
        lines.append(f"{normalized}:{digest}")
    lines.append(f"lock={_digest_or_marker(base / '.harness.lock')}")
    lines.append(f"head={head}")
    lines.append(f"global={global_digest(base)}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


repo_tree_key.cache_clear = clear_repo_tree_cache


def _digest_or_marker(path: Path) -> str:
    """sha256 of the file bytes, or a missing/unreadable marker."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        try:
            exists = path.exists()
        except OSError:
            exists = False
        return "unreadable" if exists else "missing"


def global_digest(root: Path | None = None) -> str:
    """Digest of every global input; any change invalidates every key."""
    base = ROOT if root is None else Path(root)
    entries: dict[str, str] = {}
    for rel in GLOBAL_INPUTS:
        entries[rel] = _digest_or_marker(base / rel)
    config_dir = base / "tools" / "config"
    try:
        config_files = sorted(p for p in config_dir.glob("*") if p.is_file())
    except OSError:
        config_files = []
    for path in config_files:
        try:
            rel = path.relative_to(base).as_posix()
        except ValueError:
            rel = path.as_posix()
        entries[rel] = _digest_or_marker(path)
    canonical = "\n".join(f"{rel}={entries[rel]}" for rel in sorted(entries))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _affected_tests_module():
    """Load the sibling AST graph module, package form first."""
    global _AFFECTED_MODULE
    if _AFFECTED_MODULE is not None:
        return _AFFECTED_MODULE
    tools_dir = str(Path(__file__).resolve().parent)
    root_dir = str(Path(__file__).resolve().parent.parent)
    for entry in (root_dir, tools_dir):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    try:
        from tools import affected_tests

        _AFFECTED_MODULE = affected_tests
    except ImportError:  # pragma: no cover - script-dir import path
        import affected_tests

        _AFFECTED_MODULE = affected_tests
    return _AFFECTED_MODULE


def _repo_relative(path: Path, root: Path) -> str:
    """Repo-relative POSIX path for a file, falling back to its POSIX form."""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return Path(path).as_posix()


def dependency_files(test_path: Path, root: Path | None = None) -> set[Path]:
    """The test file plus every local tools/*.py module it reaches transitively."""
    base = ROOT if root is None else Path(root)
    tools_dir = base / "tools"
    affected = _affected_tests_module()
    original_tools = getattr(affected, "TOOLS", None)
    swapped = original_tools != tools_dir
    if swapped:
        affected.TOOLS = tools_dir
    try:
        test_stems = {p.stem for p in tools_dir.glob("test_*.py")}
        seen: set[str] = set()
        stack = [
            stem for stem in affected.dependencies(test_path) if stem not in test_stems
        ]
        while stack:
            stem = stack.pop()
            if stem in seen:
                continue
            seen.add(stem)
            module = tools_dir / f"{stem}.py"
            if module.is_file():
                for nxt in affected.dependencies(module):
                    if nxt not in seen and nxt not in test_stems:
                        stack.append(nxt)
    finally:
        if swapped:
            affected.TOOLS = original_tools
    files = {test_path}
    for stem in seen:
        module = tools_dir / f"{stem}.py"
        if module.is_file():
            files.add(module)
    return files


def key_for(
    test_path: Path | str,
    root: Path | None = None,
    *,
    repo_key: str | None = None,
) -> str | None:
    """Content-addressed key for one test file; None means treat as a miss."""
    base = ROOT if root is None else Path(root)
    path = Path(test_path)
    if not path.is_absolute():
        path = base / path
    if is_repo_wide(path):
        tree_key = repo_key if repo_key is not None else repo_tree_key(base)
        if tree_key is None:
            return None
        rel = _repo_relative(path, base)
        return hashlib.sha256(
            "\n".join(["repo-wide", tree_key, rel]).encode("utf-8")
        ).hexdigest()
    files = dependency_files(path, base)
    affected = _affected_tests_module()
    _loader_helpers = frozenset(
        {"_common.py", "_delegate_core.py", "post_run_checks.py"}
    )
    if hasattr(affected, "has_dynamic_import") and any(
        candidate.name not in _loader_helpers and affected.has_dynamic_import(candidate)
        for candidate in files
    ):
        tree_key = repo_key if repo_key is not None else repo_tree_key(base)
        if tree_key is None:
            return None
        rel = _repo_relative(path, base)
        return hashlib.sha256(
            "\n".join(["dynamic-repo-wide", tree_key, rel]).encode("utf-8")
        ).hexdigest()
    test_rel = _repo_relative(path, base)
    entries = []
    mentions_lock = False
    for file_path in sorted(
        files, key=lambda candidate: _repo_relative(candidate, base)
    ):
        rel = _repo_relative(file_path, base)
        try:
            data = file_path.read_bytes()
        except OSError:
            try:
                exists = file_path.exists()
            except OSError:
                exists = False
            digest = "unreadable" if exists else "missing"
        else:
            digest = hashlib.sha256(data).hexdigest()
            if rel == test_rel and b".harness.lock" in data:
                mentions_lock = True
        entries.append(f"{rel}={digest}")
    if mentions_lock:
        entries.append(f".harness.lock={_digest_or_marker(base / '.harness.lock')}")
    parts = [
        "v1",
        f"python={sys.version_info[0]}.{sys.version_info[1]}",
        f"platform={sys.platform}",
        f"coverage_core={os.environ.get('COVERAGE_CORE', '')}",
        f"global={global_digest(base)}",
        *entries,
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _cache_paths(key: str, cache_dir: Path | None = None) -> tuple[Path, Path]:
    base = CACHE_DIR if cache_dir is None else Path(cache_dir)
    prefix_dir = base / key[:2]
    return prefix_dir / f"{key}.json", prefix_dir / f"{key}.cov.z"


def _atomic_write(target: Path, data: bytes) -> None:
    """Write bytes to `target` via a temp file in the same directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        _unlink_quiet(tmp_path)
        raise


def _fragment_payload(statements: dict, executed: dict) -> dict:
    return {"statements": dict(statements), "executed": dict(executed)}


def _validate_fragment(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    statements = payload.get("statements")
    executed = payload.get("executed")
    if not isinstance(statements, dict) or not isinstance(executed, dict):
        return None
    clean_statements: dict[str, int] = {}
    for path, count in statements.items():
        if not isinstance(path, str):
            return None
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        clean_statements[path] = count
    clean_executed: dict[str, list[int]] = {}
    for path, lines in executed.items():
        if not isinstance(path, str) or not isinstance(lines, list):
            return None
        clean_lines = []
        for line in lines:
            if isinstance(line, bool) or not isinstance(line, int):
                return None
            clean_lines.append(line)
        clean_executed[path] = sorted(set(clean_lines))
    return {"statements": clean_statements, "executed": clean_executed}


def store(
    test_file: Path | str,
    key: str,
    fragment: dict,
    collected_count: int,
    duration_s: float = 0.0,
    cache_dir: Path | None = None,
) -> None:
    """Write one validated PASS entry and its compressed coverage fragment."""
    if (
        isinstance(collected_count, bool)
        or not isinstance(collected_count, int)
        or collected_count < 0
    ):
        raise ValueError("collected_count must be a non-negative integer")
    payload = _fragment_payload(
        fragment.get("statements", {}), fragment.get("executed", {})
    )
    entry = {
        "schema": SCHEMA,
        "status": "PASS",
        "collected_count": collected_count,
        "duration_s": float(duration_s),
        "test_file": str(test_file).replace("\\", "/"),
        "key": key,
    }
    compressed = zlib.compress(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        6,
    )
    entry_path, cov_path = _cache_paths(key, cache_dir)
    _atomic_write(entry_path, json.dumps(entry, sort_keys=True).encode("utf-8"))
    _atomic_write(cov_path, compressed)
    prune(cache_dir=cache_dir)


def lookup(
    test_file: Path | str,
    key: str,
    cache_dir: Path | None = None,
) -> tuple[dict, dict] | None:
    """Return (entry, fragment) for a valid PASS hit, or None on any miss."""
    entry_path, cov_path = _cache_paths(key, cache_dir)
    try:
        entry = json.loads(entry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(entry, dict):
        return None
    schema = entry.get("schema")
    if isinstance(schema, bool) or schema != SCHEMA:
        return None
    if entry.get("status") != "PASS":
        return None
    count = entry.get("collected_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    if entry.get("key") != key:
        return None
    test_name = entry.get("test_file")
    if not isinstance(test_name, str):
        return None
    expected_name = str(test_file).replace("\\", "/")
    if test_name.replace("\\", "/") != expected_name:
        return None
    duration = entry.get("duration_s")
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        return None
    try:
        compressed = cov_path.read_bytes()
        payload = json.loads(zlib.decompress(compressed).decode("utf-8"))
    except (OSError, zlib.error, ValueError, UnicodeDecodeError):
        return None
    fragment = _validate_fragment(payload)
    if fragment is None:
        return None
    return entry, fragment


def prune(max_entries: int = MAX_ENTRIES, cache_dir: Path | None = None) -> None:
    """Keep the newest `max_entries` entry json files and their .cov.z files."""
    base = CACHE_DIR if cache_dir is None else Path(cache_dir)
    if not base.is_dir():
        return
    entries: list[tuple[float, str, Path]] = []
    try:
        candidates = list(base.glob("*/*.json"))
    except OSError:
        return
    for path in candidates:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        entries.append((mtime, path.name, path))
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, path in entries[max_entries:]:
        _unlink_quiet(path)
        cov_path = path.with_name(path.name[: -len(".json")] + ".cov.z")
        _unlink_quiet(cov_path)


def filter_stale_fragments(
    fragments: list[dict],
    current_statements: dict[str, int],
) -> list[dict]:
    """Drop stale per-file executed lines when statement counts disagree.

    Module-level lines executed during pytest collection land in every cached
    test fragment. When a file is later edited without changing an unrelated
    test's cache key, merging those old line numbers against the new statement
    count can push covered lines above the file's statement total. Stripping
    only the mismatched paths keeps valid cached coverage intact while letting
    the fresh fragment supply the current version's lines.
    """
    if not current_statements:
        return list(fragments)
    cleaned: list[dict] = []
    for fragment in fragments:
        if not isinstance(fragment, dict):
            continue
        frag_statements = fragment.get("statements") or {}
        frag_executed = fragment.get("executed") or {}
        if not isinstance(frag_statements, dict) or not isinstance(frag_executed, dict):
            cleaned.append(fragment)
            continue
        stale_paths = {
            path
            for path, old_count in frag_statements.items()
            if path in current_statements and old_count != current_statements[path]
        }
        if not stale_paths:
            cleaned.append(fragment)
            continue
        cleaned.append(
            {
                "statements": {
                    p: c for p, c in frag_statements.items() if p not in stale_paths
                },
                "executed": {
                    p: lines
                    for p, lines in frag_executed.items()
                    if p not in stale_paths
                },
            }
        )
    return cleaned


def merge_fragments(
    fragments,
    collected_counts: dict[str, int] | None = None,
    extra_executed: dict[str, list[int]] | None = None,
    extra_statements: dict[str, int] | None = None,
) -> tuple[dict[str, float], float, dict[str, int]]:
    """Merge fragment payloads into per-file coverage, overall %, and counts."""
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
                    and count >= 0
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
            if not isinstance(path, str):
                continue
            if not isinstance(lines, list | set | tuple):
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

    files_coverage: dict[str, float] = {}
    total_covered = 0
    total_statements = 0
    for path in sorted(set(statements) | set(executed)):
        count = statements.get(path, 0)
        lines = executed.get(path, set())
        if count <= 0:
            percent = 100.0
            covered = 0
        else:
            covered = len(lines)
            if covered > count:
                raise ValueError(
                    f"{path}: {covered} covered lines exceed {count} statements"
                )
            percent = 100.0 * covered / count
        files_coverage[path] = round(percent, 2)
        if count > 0:
            total_covered += covered
            total_statements += count
    overall = (
        round(100.0 * total_covered / total_statements, 2)
        if total_statements
        else 100.0
    )

    merged_counts: dict[str, int] = {}
    if isinstance(collected_counts, dict):
        for path, count in collected_counts.items():
            if (
                isinstance(path, str)
                and isinstance(count, int)
                and not isinstance(count, bool)
                and count > 0
            ):
                merged_counts[path.replace("\\", "/")] = count
    return files_coverage, overall, merged_counts


def decode_numbits(blob: bytes | bytearray | memoryview | str | None) -> list[int]:
    """Decode a coverage numbits blob into sorted line numbers.

    For each set bit at byte index `i` and bit index `b`, the line number is
    `i * 8 + b`.
    """
    if blob is None:
        return []
    if isinstance(blob, str):
        data = blob.encode("latin-1")
    elif isinstance(blob, bytes | bytearray | memoryview):
        data = bytes(blob)
    else:
        raise ValueError("numbits must be bytes")
    numbers: list[int] = []
    for index, byte in enumerate(data):
        for bit in range(8):
            if byte & (1 << bit):
                numbers.append(index * 8 + bit)
    return numbers


def _multiline_map(text: str) -> dict[int, int]:
    """Map continuation lines of multi-line statements to the statement start.

    Mirrors coverage.py's parser: the first non-whitespace, non-comment token
    after a NEWLINE opens a statement; a NEWLINE ending on a later line maps
    every line from the start through that end line back to the start.
    """
    multiline: dict[int, int] = {}
    first_line = 0
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"
    line_iter = iter(lines)
    try:
        tokens = list(tokenize.generate_tokens(lambda: next(line_iter, "")))
    except (tokenize.TokenError, SyntaxError, ValueError):
        return {}
    for toktype, toktext, start, end, _line in tokens:
        if toktype == token.NEWLINE:
            if first_line and end[0] != first_line:
                for line in range(first_line, end[0] + 1):
                    multiline[line] = first_line
            first_line = 0
        if toktext.strip() and toktype != tokenize.COMMENT and not first_line:
            first_line = start[0]
    return multiline


def _normalise_path(value: object, root: Path) -> str:
    text = str(value).replace("\\", "/")
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            return candidate.as_posix()
    while text.startswith("./"):
        text = text[2:]
    return text


def split_coverage_data(
    data_path: Path | str,
    statements: dict[str, int] | None = None,
    root: Path | None = None,
    statement_lines: dict[str, set[int]] | None = None,
) -> dict[str, dict] | None:
    """Split a coverage sqlite data file into per-test-file fragments.

    Returns None on any schema, open, or decode failure so the caller falls
    back to a plain whole-suite run. Contexts with no `::` prefix carry lines
    executed outside a test (module imports); those are included in every
    test-file fragment so a merged result matches the whole-suite total.
    `statement_lines` filters decoded traced lines to actual statement lines
    (continuation lines and decorators are traced but not statements).
    """
    base = ROOT if root is None else Path(root)
    statements_map = dict(statements or {})
    try:
        uri = Path(data_path).resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"file", "context", "line_bits"} <= tables:
            return None
        files: dict[object, str] = {}
        for file_id, file_path in connection.execute("SELECT id, path FROM file"):
            files[file_id] = _normalise_path(file_path, base)
        contexts: dict[object, str] = {}
        for context_id, context in connection.execute(
            "SELECT id, context FROM context"
        ):
            contexts[context_id] = "" if context is None else str(context)

        per_test: dict[str, dict[str, set[int]]] = {}
        global_lines: dict[str, set[int]] = {}
        line_maps: dict[str, dict[int, int]] = {}

        def _line_map(source_path: str) -> dict[int, int]:
            cached = line_maps.get(source_path)
            if cached is not None:
                return cached
            try:
                text = (base / source_path).read_text(encoding="utf-8-sig")
                result = _multiline_map(text)
            except (OSError, UnicodeDecodeError):
                result = {}
            line_maps[source_path] = result
            return result

        for file_id, context_id, numbits in connection.execute(
            "SELECT file_id, context_id, numbits FROM line_bits"
        ):
            if file_id not in files or context_id not in contexts:
                return None
            decoded = decode_numbits(numbits)
            if not decoded:
                continue
            source_path = files[file_id]
            if statement_lines is not None and source_path not in statement_lines:
                continue
            mapping = _line_map(source_path)
            lines = {mapping.get(line, line) for line in decoded}
            if statement_lines is not None:
                allowed = statement_lines[source_path]
                if allowed:
                    lines = lines & set(allowed)
                if not lines:
                    continue
            context = contexts[context_id]
            if "::" in context:
                test_file = _normalise_path(context.split("::", 1)[0], base)
                if not test_file:
                    continue
                bucket = per_test.setdefault(test_file, {}).setdefault(
                    source_path, set()
                )
                bucket.update(lines)
            else:
                global_lines.setdefault(source_path, set()).update(lines)

        fragments: dict[str, dict] = {}
        for test_file, executed in per_test.items():
            merged_executed: dict[str, list[int]] = {}
            for source_path in set(executed) | set(global_lines):
                lines = set(executed.get(source_path, set()))
                lines.update(global_lines.get(source_path, set()))
                if lines:
                    merged_executed[source_path] = sorted(lines)
            fragments[test_file] = {
                "statements": statements_map,
                "executed": merged_executed,
            }
        return fragments
    except (sqlite3.Error, ValueError, TypeError, UnicodeDecodeError):
        return None
    finally:
        connection.close()


store_entry = store
load_entry = lookup
prune_cache = prune
prune_entries = prune
