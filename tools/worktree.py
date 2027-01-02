#!/usr/bin/env python3
"""Git worktree support for the delegation wrappers.

Why: two writing workers in one checkout see each other half-finished edits, and
both wrappers snapshot the whole tree, so each run reports the other as a scope
violation. A worktree per worker gives each run its own HEAD and its own index,
and the orchestrator merges the branch afterwards.

Worktrees live under .solocode/worktrees/ so the workspace snapshot ignores them:
a concurrent worker cannot look like this run violation.
"""

from __future__ import annotations

import argparse
import contextlib  # noqa: F401
import datetime
import json
import re
import shutil
import subprocess
import sys
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path

WORKTREE_ROOT = Path(".solocode") / "worktrees"


class WorktreeError(RuntimeError):
    """A worktree could not be created or removed."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str
    base: str


@dataclass(frozen=True)
class VerifyMergeResult:
    ok: bool
    branch: str
    base: str
    changed_files: tuple[str, ...]
    stage: str
    returncode: int
    output: str


def slugify(text: str, limit: int = 40) -> str:
    """A branch-safe slug for a task, at most roughly `limit` characters."""
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    words = re.split(r"[^a-z0-9]+", ascii_text)
    slug = "-".join(word for word in words if word)
    if len(slug) > limit:
        slug = "-".join(word for word in slug.split("-"))
        while len(slug) > limit and "-" in slug:
            slug = slug.rsplit("-", 1)[0]
        if len(slug) > limit:
            slug = slug[:limit].strip("-")
    return slug or "task"


def make_stamp(now: datetime.datetime | None = None) -> str:
    """UTC timestamp for a worktree name, second precision."""
    moment = now or datetime.datetime.now(datetime.timezone.utc)
    return moment.strftime("%Y%m%d-%H%M%S")


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-C", str(root), *args],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


def dirty_paths(root: Path) -> list[str]:
    """Paths with uncommitted changes, so a caller can decide whether to proceed."""
    proc = _git(root, "status", "--porcelain")
    if proc.returncode != 0:
        return []
    return [line[3:].strip() for line in proc.stdout.splitlines() if line.strip()]


def repo_root(path: Path) -> Path | None:
    """The enclosing git work tree root, or None when the path is not in one."""
    start = path if path.is_dir() else path.parent
    proc = _git(start, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def create(
    root: Path, slug: str, *, base: str = "HEAD", stamp: str | None = None
) -> Worktree:
    """Add a worktree at .solocode/worktrees/<slug>-<stamp> on a new branch."""
    stamp = stamp or make_stamp()
    path = (root / WORKTREE_ROOT / f"{slug}-{stamp}").resolve()
    branch = f"jev/{slug}-{stamp}"
    if path.exists():
        raise WorktreeError(f"worktree already exists: {path}")
    proc = _git(root, "worktree", "add", "-b", branch, str(path), base)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git worktree add failed: {detail}")
    return Worktree(path=path, branch=branch, base=base)


def summary(path: Path) -> str:
    """The porcelain status inside a worktree, for the orchestrator to read."""
    proc = _git(path, "status", "--porcelain")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def remove(root: Path, path: Path, *, force: bool = False) -> None:
    """Remove a worktree. Never called automatically: deleting is the caller call."""
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    proc = _git(root, *args, str(path))
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git worktree remove failed: {detail}")


def _combine_output(*parts: str | bytes | None) -> str:
    texts: list[str] = []
    for part in parts:
        if not part:
            continue
        text = (
            part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part
        )
        if text.strip():
            texts.append(text.strip())
    return "\n".join(texts)


def _cleanup_worktree(root: Path, path: Path) -> None:
    try:
        remove(root, path, force=True)
        return
    except WorktreeError:
        pass
    _git(root, "worktree", "prune")
    if path.exists():
        # Windows can briefly hold handles or read-only pack bits inside temp worktrees.
        shutil.rmtree(path, ignore_errors=True)
        _git(root, "worktree", "prune")
    if path.exists():
        print(f"warning: failed to fully remove temp worktree: {path}", file=sys.stderr)


def verify_merge(
    root: Path,
    branch: str,
    *,
    base: str = "HEAD",
    verify_cmd: list[str] | None = None,
    timeout: int = 300,
    keep_on_fail: bool = False,
) -> VerifyMergeResult:
    """Merge `branch` into a temp detached worktree at `base` and run verification."""
    top = repo_root(root)
    if top is None:
        return VerifyMergeResult(
            False, branch, base, (), "setup_error", 1, f"not a git repository: {root}"
        )
    for label, ref in (("base", base), ("branch", branch)):
        if not ref or ref.startswith("-"):
            return VerifyMergeResult(
                False,
                branch,
                base,
                (),
                "setup_error",
                1,
                f"invalid {label} ref: {ref!r}",
            )
        rev = _git(top, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if rev.returncode != 0:
            detail = _combine_output(rev.stderr, rev.stdout) or f"cannot resolve {ref}"
            return VerifyMergeResult(
                False, branch, base, (), "setup_error", rev.returncode or 1, detail
            )

    slug = slugify(branch, limit=24)
    temp_path = (
        top / WORKTREE_ROOT / f"_verify-{slug}-{make_stamp()}-{uuid.uuid4().hex[:6]}"
    ).resolve()
    created = False
    result: VerifyMergeResult | None = None
    try:
        add = _git(top, "worktree", "add", "--detach", str(temp_path), base)
        if add.returncode != 0:
            detail = (
                _combine_output(add.stderr, add.stdout) or "git worktree add failed"
            )
            result = VerifyMergeResult(
                False, branch, base, (), "setup_error", add.returncode or 1, detail
            )
            return result
        created = True

        merge = _git(temp_path, "merge", "--no-commit", "--no-ff", branch)
        if merge.returncode != 0:
            detail = _combine_output(merge.stdout, merge.stderr) or "merge conflict"
            _git(temp_path, "merge", "--abort")
            result = VerifyMergeResult(
                False, branch, base, (), "merge_conflict", merge.returncode or 1, detail
            )
            return result

        staged = _git(temp_path, "diff", "--cached", "--name-only")
        unstaged = _git(temp_path, "diff", "--name-only")
        if staged.returncode != 0 or unstaged.returncode != 0:
            detail = (
                _combine_output(staged.stderr, unstaged.stderr) or "git diff failed"
            )
            result = VerifyMergeResult(
                False, branch, base, (), "setup_error", 1, detail
            )
            return result
        changed = tuple(
            dict.fromkeys(
                line.strip()
                for out in (staged.stdout, unstaged.stdout)
                for line in out.splitlines()
                if line.strip()
            )
        )

        if verify_cmd is not None:
            if not verify_cmd:
                result = VerifyMergeResult(
                    False,
                    branch,
                    base,
                    changed,
                    "setup_error",
                    1,
                    "verify command is empty",
                )
                return result
            cmd = list(verify_cmd)
        elif changed and (temp_path / "tools" / "affected_tests.py").exists():
            cmd = [
                sys.executable,
                "tools/affected_tests.py",
                "--changed",
                *changed,
                "--run",
            ]
        elif (temp_path / ".github" / "scripts" / "checklist.py").exists():
            cmd = [sys.executable, ".github/scripts/checklist.py", "."]
        else:
            msg = "no default verifier found; pass --cmd to specify a verification command"
            result = VerifyMergeResult(
                False, branch, base, changed, "setup_error", 1, msg
            )
            return result

        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                cmd,
                cwd=str(temp_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            stage = "passed" if proc.returncode == 0 else "verify_failed"
            output = _combine_output(proc.stdout, proc.stderr)
            if stage == "verify_failed" and keep_on_fail:
                output = _combine_output(output, f"kept worktree: {temp_path}")
            result = VerifyMergeResult(
                stage == "passed", branch, base, changed, stage, proc.returncode, output
            )
            return result
        except subprocess.TimeoutExpired as exc:
            output = _combine_output(
                f"verification timed out after {timeout}s", exc.stdout, exc.stderr
            )
            if keep_on_fail:
                output = _combine_output(output, f"kept worktree: {temp_path}")
            result = VerifyMergeResult(
                False, branch, base, changed, "verify_failed", 124, output
            )
            return result
        except OSError as exc:
            result = VerifyMergeResult(
                False, branch, base, changed, "setup_error", 1, str(exc)
            )
            return result
    finally:
        keep = keep_on_fail and result is not None and result.stage == "verify_failed"
        if created and not keep:
            _cleanup_worktree(top, temp_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage delegation worktrees")
    sub = parser.add_subparsers(dest="command", required=True)

    create_parser = sub.add_parser("create", help="Add a worktree for a task")
    create_parser.add_argument("slug", help="Short task name")
    create_parser.add_argument("--base", default="HEAD")
    create_parser.add_argument("--root", default=".")

    list_parser = sub.add_parser("list", help="List worktrees")
    list_parser.add_argument("--root", default=".")

    remove_parser = sub.add_parser("remove", help="Remove a worktree")
    remove_parser.add_argument("path")
    remove_parser.add_argument("--root", default=".")
    remove_parser.add_argument("--force", action="store_true")

    verify_parser = sub.add_parser(
        "verify-merge", help="Verify merging a branch in a temp worktree"
    )
    verify_parser.add_argument("branch", help="Branch or commit to verify")
    verify_parser.add_argument("--base", default="HEAD")
    verify_parser.add_argument("--root", default=".")
    verify_parser.add_argument("--timeout", type=int, default=300)
    verify_parser.add_argument("--keep-on-fail", action="store_true")
    verify_parser.add_argument("--json", action="store_true")
    verify_parser.add_argument(
        "--cmd",
        nargs=argparse.REMAINDER,
        default=None,
        help="Verification command argv (must be placed last)",
    )

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cmd_override: list[str] | None = None
    if raw_argv and raw_argv[0] == "verify-merge" and "--cmd" in raw_argv:
        idx = raw_argv.index("--cmd")
        cmd_override = raw_argv[idx + 1 :]
        if cmd_override and cmd_override[0] == "--":
            cmd_override = cmd_override[1:]
        raw_argv = raw_argv[:idx]

    args = parser.parse_args(raw_argv)
    root = Path(args.root).resolve()

    if args.command == "verify-merge":
        res = verify_merge(
            root,
            args.branch,
            base=args.base,
            verify_cmd=cmd_override,
            timeout=args.timeout,
            keep_on_fail=args.keep_on_fail,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": res.ok,
                        "status": "ok" if res.ok else "fail",
                        "stage": res.stage,
                        "branch": res.branch,
                        "base": res.base,
                        "changed_files": list(res.changed_files),
                        "returncode": res.returncode,
                        "output": res.output,
                    }
                )
            )
        else:
            print(
                f"status={'ok' if res.ok else 'fail'} stage={res.stage} branch={res.branch} base={res.base}"
            )
            print(f"changed={len(res.changed_files)} returncode={res.returncode}")
            if res.ok and res.output:
                print(res.output)
        if not res.ok:
            print(f"error: {res.stage}: {res.output or 'failed'}", file=sys.stderr)
            return 1
        return 0

    if args.command == "create":
        try:
            worktree = create(root, slugify(args.slug), base=args.base)
        except WorktreeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"path={worktree.path}")
        print(f"branch={worktree.branch}")
        return 0

    if args.command == "list":
        proc = _git(root, "worktree", "list")
        if proc.returncode != 0:
            print((proc.stderr or proc.stdout).strip(), file=sys.stderr)
            return 1
        print(proc.stdout.rstrip())
        return 0

    try:
        remove(root, Path(args.path), force=args.force)
    except WorktreeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
