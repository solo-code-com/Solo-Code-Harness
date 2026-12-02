#!/usr/bin/env python3
"""Bench garden's 17 checks: working tree versus a git ref, same tree.

tools/garden.py was rewritten to replace a `rglob("*.md")` walk with one
pruned `os.walk` index, and the claim to verify is "same answers, far less
time". A green test suite is not that evidence: a faster check can also
report a different answer. So both versions run here, on one tree, each
check timed, and the issue lists diffed element by element.

Order counts. The issue strings are what a reader sees in the hook output,
so the same strings in a different order is reported as ORDER rather than
MATCH.

A differential run of two clean trees reports 0 versus 0, which proves
nothing about either. `--mutate` therefore injects drift into a throwaway
copy of the tracked tree and requires both versions to report it. The drill
compares issue identities, not sentences: a renamed explanation after the em
dash is reported as a note, not failed.

Usage:
    python tools/bench_garden.py --baseline 6bcc84e            # old + new
    python tools/bench_garden.py --baseline 6bcc84e --new-only # new only
    python tools/bench_garden.py --baseline 6bcc84e --mutate   # drift drill

Exit 1 when an issue list differs (DIFF or ORDER) or the working-tree module
crashes a check. `--mutate` exits 1 when the lists differ or either module
misses an injected mutation.
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess  # noqa: S404 — fixed git argv only
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
GARDEN = ROOT / "tools" / "garden.py"

# `python tools/bench_garden.py` puts tools/ on sys.path, not the repo root.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.mirror_manifest import GENERATED_MIRROR_IGNORES  # noqa: E402

# main()'s call order in tools/garden.py. Kept identical so a row lines up
# with the section the hook prints.
CHECK_ORDER: tuple[str, ...] = (
    "check_no_symlinks",
    "check_gemini",
    "check_opencode",
    "check_skill_proposals",
    "check_shared_state",
    "check_manifest",
    "check_harness_fingerprint",
    "check_script_syntax",
    "check_hook_references",
    "check_doc_counts",
    "check_doc_paths",
    "check_doc_flags",
    "check_instruction_caps",
    "check_enforcement_claims",
    "check_pattern_counts",
    "check_launcher_defaults",
    "check_skill_refs",
)

# (file written into the temp copy, the line it carries, the string a check
# must report, extra files to write alongside it). One table drives both the
# injection and the detection, so the drill cannot check for a mutation it
# never wrote. The extra files carry what a doc line cannot: a claim about
# `tools/mut-blocker.py` only trips check_enforcement_claims when the script it
# names exists and only ever exits 0.
#
# The flag drill targets tools/deploy.py, which is argparse-based and does not
# echo its input. garden.py is not usable as this drill's flag target: the old
# check_doc_flags ran `garden.py --help`, which executes garden's whole scan,
# and garden's own drift report quotes the bogus flag, so the old check found
# it in "help output" and accepted it. That self-echo is one more reason the
# help-subprocess surface was replaced by reading source.
MUTATIONS: tuple[tuple[str, str, str, dict[str, str]], ...] = (
    (
        "mut-paths.md",
        "Run `tools/ghost-xyz.py` before shipping.",
        "tools/ghost-xyz.py",
        {},
    ),
    (
        "mut-flags.md",
        "Run `python tools/deploy.py --totally-fake-flag` before shipping.",
        "--totally-fake-flag",
        {},
    ),
    (
        "mut-enforcement.md",
        "`tools/mut-blocker.py` will block the commit.",
        "tools/mut-blocker.py",
        {"tools/mut-blocker.py": "process.exit(0);\n"},
    ),
)


def load_module(source: str, file_path: Path, tag: str):
    """Import garden source from a temp file, with __file__ set to file_path.

    `file_path` decides ROOT (garden resolves it from `__file__`), so the
    module sees the tree we ask for even though its source came from a git
    blob or a throwaway copy. A file-based import is used instead of a bare
    exec call: the repository's strict security scan treats one as code
    injection, and this bench needs no exemption to do its job.
    """
    with tempfile.TemporaryDirectory(prefix=f"garden-{tag}-") as tmp:
        holder = Path(tmp) / "garden.py"
        holder.write_text(source, encoding="utf-8")
        spec = importlib.util.spec_from_file_location(tag, holder)
        module = importlib.util.module_from_spec(spec)
        # Set after module_from_spec: it initialises __file__ from the temp
        # path, and ROOT must resolve through the tree under test.
        module.__file__ = str(file_path)
        spec.loader.exec_module(module)
    return module


def _source_at(ref: str) -> str:
    """The tools/garden.py source at `ref`, read from git, not from disk."""
    proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
        ["git", "-C", str(ROOT), "show", f"{ref}:tools/garden.py"],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=120,
    )
    return proc.stdout


def run_checks(
    module: ModuleType, root: Path
) -> list[tuple[str, float, list[str], str]]:
    """Run the 17 checks of `module` against `root`, timing each one.

    Returns (name, seconds, issues, error) per check. An exception is recorded
    as that check's error instead of aborting the run: a crash in one check
    must not hide the other sixteen, and the crash is itself the finding.
    """
    results: list[tuple[str, float, list[str], str]] = []
    # main() hands the same skip set to check_gemini, so the bench must too.
    skip_set = module._load_skip_skills()
    for name in CHECK_ORDER:
        fn = getattr(module, name)
        started = time.perf_counter()
        try:
            if name == "check_gemini":
                issues = fn(
                    root / ".kilo",
                    root / ".gemini" / "antigravity",
                    skip_set=skip_set,
                )
            elif name == "check_opencode":
                issues = fn(root / ".kilo", root / ".opencode")
            elif name == "check_shared_state":
                issues = fn()
            else:
                issues = fn(root)
        except Exception as exc:  # noqa: BLE001 — one check, not the whole run
            message = f"{type(exc).__name__}: {exc}"
            results.append((name, time.perf_counter() - started, [], message))
            continue
        results.append((name, time.perf_counter() - started, list(issues), ""))
    return results


def _compare(old_issues: list[str] | None, new_issues: list[str]) -> str:
    """MATCH, ORDER or DIFF for two issue lists; None means no old side ran."""
    if old_issues is None or old_issues == new_issues:
        return "MATCH"
    if sorted(old_issues) == sorted(new_issues):
        return "ORDER"
    return "DIFF"


def _format_row(cells: tuple[str, str, str, str, str, str], width: int) -> str:
    """One table line: name, per-side seconds, per-side counts, verdict."""
    name, old_s, new_s, old_n, new_n, verdict = cells
    return (
        f"{name:<{width}}  {old_s:>7}  {new_s:>7}  {old_n:>5}  {new_n:>5}  {verdict}"
    ).rstrip()


def _print_table(rows: list[tuple[str, str, str, str, str, str]]) -> None:
    """Print the comparison table, header and rule included."""
    width = max(len(row[0]) for row in rows)
    header = ("check", "old_s", "new_s", "old#", "new#", "verdict")
    print(_format_row(header, width))
    print("-" * len(_format_row(header, width)))
    for row in rows:
        print(_format_row(row, width))


def _print_errors(label: str, results: list[tuple[str, float, list[str], str]]) -> bool:
    """Print each crashed check; True when the side crashed at all."""
    crashed = False
    for name, _, _, error in results:
        if error:
            crashed = True
            print(f"{label} {name}: {error}")
    return crashed


def bench(ref: str, *, new_only: bool) -> int:
    """Run both versions, print the comparison table, return the exit code."""
    old_results: list[tuple[str, float, list[str], str]] = []
    old_wall = 0.0
    if not new_only:
        old_module = load_module(_source_at(ref), GARDEN, "garden_old")
        started = time.perf_counter()
        old_results = run_checks(old_module, ROOT)
        old_wall = time.perf_counter() - started

    new_module = load_module(GARDEN.read_text(encoding="utf-8"), GARDEN, "garden_new")
    started = time.perf_counter()
    new_results = run_checks(new_module, ROOT)
    new_wall = time.perf_counter() - started

    rows: list[tuple[str, str, str, str, str, str]] = []
    failed = False
    old_side_only_crash = False
    for index, (name, new_s, new_issues, new_error) in enumerate(new_results):
        new_count = str(len(new_issues))
        if new_only:
            verdict = "ERROR" if new_error else "-"
            if new_error:
                failed = True
            rows.append((name, "", f"{new_s:.2f}", "", new_count, verdict))
            continue
        old_s, old_issues, old_error = old_results[index][1:]
        if new_error or old_error:
            verdict = "ERROR"
        else:
            verdict = _compare(old_issues, new_issues)
        rows.append(
            (
                name,
                f"{old_s:.2f}",
                f"{new_s:.2f}",
                str(len(old_issues)),
                new_count,
                verdict,
            )
        )
        if verdict in ("DIFF", "ORDER") or (verdict == "ERROR" and new_error):
            failed = True
        elif verdict == "ERROR":
            old_side_only_crash = True

    rows.append(
        (
            "TOTAL",
            "" if new_only else f"{sum(r[1] for r in old_results):.2f}",
            f"{sum(r[1] for r in new_results):.2f}",
            "" if new_only else str(sum(len(r[2]) for r in old_results)),
            str(sum(len(r[2]) for r in new_results)),
            "",
        )
    )
    _print_table(rows)

    print()
    _print_errors("old", old_results)
    _print_errors("new", new_results)
    if old_side_only_crash:
        # Only a new-side crash fails the run: the ref is history, the working
        # tree is what ships, so a ref that cannot run a check is reported for
        # context rather than treated as a regression.
        print("note: ERROR on the old side only — reported, not failed")

    old_wall_text = "-" if new_only else f"{old_wall:.2f}s"
    print(f"wall old : {old_wall_text}")
    print(f"wall new : {new_wall:.2f}s")
    if not new_only and new_wall > 0:
        print(f"SPEEDUP  : {old_wall / new_wall:.1f}x")

    return 1 if failed else 0


def _copy_tracked(dest: Path) -> int:
    """Copy every git-tracked path to `dest`, returning how many were copied.

    Tracked files only: the working tree also holds gitignored runtime state
    (.solocode/restore/ alone holds 1089 snapshots) that no check reads and
    that would dominate the drill's run time.

    The generated mirrors are tracked by neither, so they are copied from disk
    afterwards. Skipping them would hand garden a tree whose every mirror is
    absent, and the injected drift would be lost in that noise.
    """
    listing = subprocess.run(  # noqa: S603 — fixed argv, no shell
        ["git", "-C", str(ROOT), "ls-files", "-z"],  # noqa: S607
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout.decode("utf-8")
    copied = 0
    for rel in listing.split("\0"):
        if not rel:
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, target)
        copied += 1
    for rel in GENERATED_MIRROR_IGNORES:
        source = ROOT / rel
        if source.is_file():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied += 1
        elif source.is_dir():
            for path in source.rglob("*"):
                if not path.is_file():
                    continue
                target = dest / path.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                copied += 1
    return copied


def _mentions(issues: list[str], needle: str) -> bool:
    """Whether any issue in the list carries `needle`."""
    return any(needle in issue for issue in issues)


def _issue_key(issue: str) -> str:
    """The identifying part of an issue: everything before the em dash.

    The drill compares identities rather than sentences, because this commit
    renamed the mechanism the sentence names: "no such flag in --help"
    became "no such flag in the script". bench() still compares whole
    strings on the tree itself; only the injected-drift drill normalises.
    """
    return issue.split(" \u2014 ", 1)[0]


def mutate(ref: str) -> int:
    """Inject drift into a throwaway copy; require both versions to see it."""
    with tempfile.TemporaryDirectory(prefix="garden-mutate-") as tmp:
        copy_root = Path(tmp)
        copied = _copy_tracked(copy_root)
        for name, line, _, extra in MUTATIONS:
            (copy_root / name).write_text(f"{line}\n", encoding="utf-8")
            for rel, body in extra.items():
                target = copy_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")

        garden = copy_root / "tools" / "garden.py"
        old_module = load_module(_source_at(ref), garden, "garden_old")
        new_module = load_module(
            GARDEN.read_text(encoding="utf-8"), garden, "garden_new"
        )
        old_results = run_checks(old_module, copy_root)
        new_results = run_checks(new_module, copy_root)

        old_issues = [issue for _, _, issues, _ in old_results for issue in issues]
        new_issues = [issue for _, _, issues, _ in new_results for issue in issues]

        print(f"Copied {copied} tracked file(s) into a throwaway tree.")
        print("Injected drift:")
        for name, line, _, extra in MUTATIONS:
            print(f"  {name}: {line}")
            for rel, body in extra.items():
                print(f"  {rel}: {body.rstrip()}")
        print()
        print(f"{'mutation':<26}  {'old':>5}  {'new':>5}")
        ok = True
        for _, _, needle, _ in MUTATIONS:
            old_seen = _mentions(old_issues, needle)
            new_seen = _mentions(new_issues, needle)
            ok = ok and old_seen and new_seen
            print(
                f"{needle:<26}  {'yes' if old_seen else 'no':>5}  "
                f"{'yes' if new_seen else 'no':>5}"
            )

        print()
        old_keys = [_issue_key(issue) for issue in old_issues]
        new_keys = [_issue_key(issue) for issue in new_issues]
        same = old_keys == new_keys
        wording = 0
        if same:
            # strict=True is safe here: equal keys means equal list lengths.
            wording = sum(
                1 for a, b in zip(old_issues, new_issues, strict=True) if a != b
            )
        print(
            f"issue identities equal : {'yes' if same else 'no'} "
            f"({len(old_keys)} old / {len(new_keys)} new)"
        )
        if same and wording:
            print(
                f"note: {wording} issue(s) differ only after the em dash "
                "(message renamed)"
            )
        if not same:
            for issue in old_issues:
                if issue not in new_issues:
                    print(f"  old only: {issue}")
            for issue in new_issues:
                if issue not in old_issues:
                    print(f"  new only: {issue}")
        old_crash = _print_errors("old", old_results)
        new_crash = _print_errors("new", new_results)
        ok = ok and same and not old_crash and not new_crash

        print()
        if ok:
            print("[OK] both versions reported the injected drift identically")
        else:
            print("[FAIL] the drill did not hold; see the rows above")
        return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline",
        required=True,
        metavar="REF",
        help="git ref holding the previous tools/garden.py (e.g. 6bcc84e)",
    )
    parser.add_argument(
        "--new-only",
        action="store_true",
        help="time only the working-tree module (skips the slow baseline run)",
    )
    parser.add_argument(
        "--mutate",
        action="store_true",
        help="require both versions to report injected drift identically",
    )
    args = parser.parse_args(argv)
    if args.mutate and args.new_only:
        parser.error("--mutate and --new-only cannot be combined")

    try:
        if args.mutate:
            return mutate(args.baseline)
        return bench(args.baseline, new_only=args.new_only)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[FAIL] bench_garden: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
