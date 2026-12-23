#!/usr/bin/env python3
"""
Review Receipt - proof that a review was recorded for a tree
============================================================
`.kilo/command/review.md` ends by calling this tool, and `verify` is the gate
that reads it. The gap it closes: nothing recorded that an independent review
happened before a change landed, and a commit-message gate cannot reach a
project where the harness is installed but the commit history is not ours.

What a receipt proves - and what it does not
--------------------------------------------
A receipt is an unauthenticated local attestation. It proves that a receipt
file was written for this tree. It does not prove the review was good, and it
does not authenticate the reviewer: `reviewer` and `model` are declarative
labels anyone can type, and anyone able to write into the receipt directory can
satisfy the gate without running `/review` at all. Treat it as a record that a
step happened in a cooperative workflow, never as an authorization control. A
receipt carries no repository identity either, so two repositories sharing one
receipt_dir share receipts.

A receipt also records an optional `rationale` - why the tree was
approved - and `tools/config/review-policy.json` can make it mandatory
with `require_rationale`. When it is required, a receipt with an empty
rationale is treated as missing, so the gate asks for the reasoning and
not only the paperwork. The rationale is metadata about the review,
never part of the tree: the hash inputs are unchanged.

Change set
----------
Three reads against the index, so only staged changes count - in a pre-commit
hook, pre-commit stashes unstaged changes, so the hook sees only the staged tree:
`git diff --cached --name-only` (file list), `git diff --cached --numstat` (added plus
removed lines) and `git diff --cached --binary` (content). Both path lists are read
with `-z`, and rename detection is disabled, so a path is never quoted and a rename
is measured as the delete plus the add it really is. Only paths classified
`code` enter the hash, so editing a test file, `.harness.lock` or a document
after the review cannot invalidate the receipt. Paths are sorted, then sha256
covers the newline-joined code path list followed by that patch.

A receipt also pins the guard set (`guard_hash`, plus `guard_files` so a failed
check can name the file) and the ast-measured size of every tracked test file
(`tests_meta`): a deleted or weakened test is a bigger risk than a stale patch,
so it fails even though it cannot move the code hash. A schema-1 receipt was
hashed over the whole tree and carries neither, so it is treated as absent and
has to be recorded again.

`--binary` is load-bearing: without it git renders every binary change as the
same "Binary files ... differ" line, so two different binary contents hash
identically and a receipt would survive a binary edit. `--no-ext-diff` and
`--no-textconv` keep measurement a pure read, so a configured diff driver
cannot run during a gate. Untracked files are invisible to `git diff --cached`, so
an unadded new file does not move the hash, and neither does an unstaged
edit. Stage the change, then record, because only the index is hashed.
What the index hash does not distinguish: intent-to-add files and unstaged-only files are invisible, and renames, mode changes and submodules appear as patch content.

Exit codes
----------
0  success, or review not required
1  review required and no receipt exists for this tree
2  operational failure: git missing, not a git repo, unreadable policy, corrupt
   or mismatched receipt, unwritable receipt directory. A broken environment
   must never read as a pass.

`verify --advisory` measures instead of gates: the same decision, but it always
exits 0 and appends one row to `.solocode/review-advisory.jsonl`, so the firing
rate of a future blocking hook is a measured number, not a guess. `stats`
summarizes that log.

Usage:
    python tools/review_receipt.py record --reviewer codex --model gpt-6.1-sol --rationale "why"
    python tools/review_receipt.py verify
    python tools/review_receipt.py verify --json
    python tools/review_receipt.py verify --advisory
    python tools/review_receipt.py verify --with-advisory
    python tools/review_receipt.py stats
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import subprocess  # noqa: S404 - fixed argv, no shell, runs the repo's own git
import sys
from datetime import datetime, timezone
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))
import review_check  # noqa: E402
import runtime_probe  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = Path("tools") / "config" / "review-policy.json"
SCHEMA_VERSION = 3

#: Schema 2 receipts predate the index tree. They stay valid: a receipt is only
#: ever matched to the tree it names, and forcing 173 recorded receipts to be
#: re-authored would erase review history for no gain.
ACCEPTED_SCHEMAS = frozenset({2, 3})
TOOL_VERSION = "3.0.0"
GIT = "git"

# Flags that keep every diff read pure: no configured driver, no filters, no
# colour codes standing in for content. `--no-renames` keeps the measurement
# honest: with rename detection on, `git mv tools/deploy.py docs/deploy.md`
# reports only the destination, so 60 deleted code lines became a new document
# and the gate saw a zero-file change set. As a delete plus an add, both paths
# are measured and the removal cannot hide.
_READ_ONLY_DIFF_FLAGS = ["--no-ext-diff", "--no-textconv", "--no-renames"]

# One JSON row per advisory run; lives beside the shared state, never committed.
ADVISORY_LOG = Path(".solocode") / "review-advisory.jsonl"

# A guard file changes what the gates enforce, so editing or deleting one always
# invalidates a receipt, even though it is not product code.
GUARD_FILES = (
    ".kilo/hooks/pre-tool-use/executor-mode.js",
    ".kilo/hooks/pre-tool-use/gate-guard.js",
    "tools/test_adversarial_harness.py",
    "tools/test_control_paths.py",
    "tools/test_protected_state.py",
    "tools/test_review_receipt.py",
)
GUARD_PREFIXES = ("tools/test_guard_", "tools/test_secret_")

# The only paths kept out of the tree hash. Everything else is `code`, because
# this module ships into target projects where the application does not live
# under a harness prefix.
OTHER_FILES = (".harness.lock",)
OTHER_PREFIXES = (".kilo/memory/", ".solocode/", "docs/")


def classify(path: str) -> str:
    """Route one path to guard, code, test or other.

    The order matters: a guard test under `tools/` must not be folded into
    `code`, and a test file must not be folded into `code` either, because
    `tests_meta` is what catches a weakened test.

    The default is `code` - fail closed - because this module is deployed into
    target projects, where application code sits at `src/app.py`,
    `app/models.py` or `package.json` and not under a harness prefix. Routing
    only harness paths to `code` would measure zero files there, so the gate
    would quietly stop firing on every deployed project. `other` is therefore a
    short, explicit list, each entry safe to leave out of the hash:

    - `.harness.lock`: garden-drift already fails a tampered lock, so the
      receipt does not have to repeat it;
    - `.kilo/memory/`: local notes that never ship and cannot weaken code;
    - `.solocode/`: local state this tool writes itself, including receipts and
      the advisory log - hashing it would invalidate a receipt on write;
    - `docs/`: prose that cannot change behaviour.
    """
    normalized = path.replace("\\", "/")
    if normalized in GUARD_FILES or normalized.startswith(GUARD_PREFIXES):
        return "guard"
    name = normalized.rsplit("/", 1)[-1]
    if name.startswith("test_") and name.endswith(".py"):
        return "test"
    if normalized in OTHER_FILES or normalized.startswith(OTHER_PREFIXES):
        return "other"
    return "code"


class ReceiptError(RuntimeError):
    """An operational failure, reported as exit code 2 - never as a pass."""


def _git_bytes(args: list[str], root: Path, git: str = GIT) -> bytes:
    """Run one git command in `root` and return stdout as raw bytes.

    The patch is hashed byte-for-byte: decoding with errors="replace" maps two
    different invalid byte sequences onto the same U+FFFD, so two distinct
    patches would hash identically. Failures raise ReceiptError with the same
    messages the text variant used to raise.
    """
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell, no user input
            [git, *args],
            cwd=str(root),
            capture_output=True,
            text=False,
            check=False,
            timeout=120,
        )
    except FileNotFoundError as exc:
        raise ReceiptError(f"git is not available: {git!r} was not found") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReceiptError(f"could not run git in {root}: {exc}") from exc

    if proc.returncode != 0:
        raw = proc.stderr or proc.stdout or b""
        lines = raw.decode("utf-8", errors="replace").strip().splitlines()
        cause = lines[0] if lines else f"exit code {proc.returncode}"
        raise ReceiptError(f"git {args[0]} failed in {root}: {cause}")
    return proc.stdout


def _nul_paths(raw: bytes) -> list[str]:
    """Split a `-z` path list into filesystem-decoded paths.

    Without `-z` git C-quotes a non-ASCII name, so an accented
    `tools/cafe.py` arrives as `"tools/caf\\303\\251.py"`. That string matches
    no file: a diff restricted to it comes back empty and the tree hash then
    ignores the file's content, so two different versions hash identically.
    `os.fsdecode` reverses the filesystem encoding without inventing characters.
    """
    return [os.fsdecode(field) for field in raw.split(b"\0") if field]


def _numstat_rows(raw: bytes) -> list[tuple[int, int, str]]:
    """Parse `git diff --numstat -z` into (added, removed, path) triples.

    `-z` leaves a path verbatim instead of quoting it, and the caller disables
    rename detection, so every record is one `added<TAB>removed<TAB>path` field
    and no path can arrive empty. A binary file reports "-" instead of a count,
    which becomes 0.
    """
    rows: list[tuple[int, int, str]] = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        added, _, rest = record.partition(b"\t")
        removed, _, path = rest.partition(b"\t")
        rows.append(
            (
                int(added) if added.isdigit() else 0,
                int(removed) if removed.isdigit() else 0,
                os.fsdecode(path),
            )
        )
    return rows


def compute_change_set(root: Path = ROOT, git: str = GIT) -> dict[str, object]:
    """Measure the current change set that a receipt covers: code files only.

    The tree hash covers `code` paths alone, so a later edit to a test file,
    `.harness.lock` or a document cannot invalidate a receipt. Both policy
    counts use the same set, so test-only churn cannot cross the file or line
    threshold either.
    """
    names = _git_bytes(
        ["diff", "--cached", "--name-only", "-z", *_READ_ONLY_DIFF_FLAGS], root, git
    )
    files = sorted(set(_nul_paths(names)))
    code_files = [path for path in files if classify(path) == "code"]

    changed_lines = 0
    numstat = _git_bytes(
        ["diff", "--cached", "--numstat", "-z", *_READ_ONLY_DIFF_FLAGS], root, git
    )
    for added, removed, path in _numstat_rows(numstat):
        if classify(path) != "code":
            continue
        changed_lines += added + removed

    # An empty `--` followed by no paths means "the whole tree", so the diff
    # read is skipped entirely when nothing is classified as code.
    diff = b""
    if code_files:
        diff = _git_bytes(
            [
                "diff",
                "--cached",
                "--binary",
                "--no-color",
                *_READ_ONLY_DIFF_FLAGS,
                "--",
                *code_files,
            ],
            root,
            git,
        )
    digest = hashlib.sha256()
    digest.update("\n".join(code_files).encode("utf-8"))
    digest.update(b"\n")
    digest.update(diff)

    return {
        "all_files": files,
        "code_files": code_files,
        "changed_files": len(code_files),
        "changed_lines": changed_lines,
        "tree_hash": digest.hexdigest(),
    }


def _guard_paths(root: Path) -> list[str]:
    """The guard set: the fixed files plus every tracked path `classify` calls a guard.

    Deriving the set from `classify` is what keeps the two halves in agreement.
    Globbing `tools/<prefix>*.py` classified `tools/test_guard_notes.txt` as a
    guard while no hash covered it: editing it moved neither the tree hash nor
    the guard hash.
    """
    discovered = set(GUARD_FILES)
    for relative in _nul_paths(_git_bytes(["ls-files", "-z"], root, GIT)):
        if classify(relative) == "guard":
            discovered.add(relative)
    return sorted(discovered)


def _guard_snapshot(root: Path) -> dict[str, bytes | None]:
    """Read every guard file; None marks one that is absent."""
    snapshot: dict[str, bytes | None] = {}
    for relative in _guard_paths(root):
        path = root / relative
        try:
            snapshot[relative] = path.read_bytes()
        except FileNotFoundError:
            snapshot[relative] = None
        except OSError as exc:
            raise ReceiptError(f"could not read guard file ({path}): {exc}") from exc
    return snapshot


def _guard_file_hashes(root: Path) -> dict[str, str]:
    """One sha256 per guard path, or the marker \"missing\", from disk."""
    return {
        relative: "missing" if data is None else hashlib.sha256(data).hexdigest()
        for relative, data in _guard_snapshot(root).items()
    }


def guard_hash(root: Path = ROOT) -> str:
    """Hash the guard set so deleting or editing one invalidates a receipt."""
    digest = hashlib.sha256()
    for relative, data in _guard_snapshot(root).items():
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        # A deleted guard must move the hash: absence is a difference, not a skip.
        marker = f"missing:{relative}".encode() if data is None else data
        digest.update(marker)
    return digest.hexdigest()


def tests_meta(root: Path = ROOT, git: str = GIT) -> dict[str, dict[str, object]]:
    """Ast-measure every tracked test file: sha256, assert count, test count.

    A `test_*` function counts wherever it sits - at module level or inside a
    class - so a class-based suite cannot lose a method without moving the count.

    A syntax error records (-1, -1) so a broken test file always reads as
    weakened. A file that vanishes between listing and reading is skipped;
    a missing entry is caught by `verify` when it compares against a receipt.
    """
    listed = _nul_paths(_git_bytes(["ls-files", "-z"], root, git))
    meta: dict[str, dict[str, object]] = {}
    for relative in sorted(set(listed)):
        if classify(relative) != "test":
            continue
        path = root / relative
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ReceiptError(f"could not read test file ({path}): {exc}") from exc
        digest = hashlib.sha256(data).hexdigest()
        try:
            module = ast.parse(data.decode("utf-8"))
        except (SyntaxError, UnicodeDecodeError, ValueError):
            meta[relative] = {"sha256": digest, "asserts": -1, "tests": -1}
            continue
        tests = sum(
            1
            for node in ast.walk(module)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test_")
        )
        asserts = sum(1 for node in ast.walk(module) if isinstance(node, ast.Assert))
        meta[relative] = {"sha256": digest, "asserts": asserts, "tests": tests}
    return meta


def load_policy(root: Path = ROOT) -> dict[str, object]:
    """Load and validate the review policy.

    Deliberately strict: a policy that silently defaults to "no review needed"
    is a gate that passes for the wrong reason.
    """
    path = root / POLICY_PATH
    try:
        # utf-8-sig matches harness_fingerprint's BOM stripping on purpose: a BOM
        # is platform noise, not a silent policy failure.
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ReceiptError(f"review policy not found: {path}") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReceiptError(f"review policy unreadable ({path}): {exc}") from exc

    if not isinstance(payload, dict):
        raise ReceiptError(f"review policy must be a JSON object: {path}")

    for key in ("min_changed_files", "min_changed_lines"):
        value = payload.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ReceiptError(
                f"review policy {key} must be a non-negative integer ({path})"
            )

    require_rationale = payload.get("require_rationale", False)
    if not isinstance(require_rationale, bool):
        raise ReceiptError(
            f"review policy require_rationale must be a boolean ({path})"
        )

    receipt_dir = payload.get("receipt_dir")
    if not isinstance(receipt_dir, str) or not receipt_dir.strip():
        raise ReceiptError(
            f"review policy receipt_dir must be a non-empty string ({path})"
        )
    relative = Path(receipt_dir)
    if (
        relative.is_absolute()
        or relative.drive
        or relative.root
        or ".." in relative.parts
    ):
        raise ReceiptError(
            f"review policy receipt_dir must stay inside the repository ({path})"
        )
    return payload


def _valid_receipt(stored: object, tree_hash: str) -> bool:
    """A receipt is usable only when every documented field is present and sane.

    Checked field by field rather than by truthiness: `True == 1` in Python, so
    an equality test alone would accept `"schema": true`.
    """
    if not isinstance(stored, dict):
        return False
    if (
        isinstance(stored.get("schema"), bool)
        or stored.get("schema") not in ACCEPTED_SCHEMAS
    ):
        return False
    if stored.get("schema") == 3:
        index_tree = stored.get("index_tree")
        if not isinstance(index_tree, str) or not index_tree.strip():
            return False
    if stored.get("tree_hash") != tree_hash:
        return False
    if stored.get("code_hash") != tree_hash:
        return False
    guard = stored.get("guard_hash")
    if not isinstance(guard, str) or not guard:
        return False
    if not isinstance(stored.get("tests_meta"), dict):
        return False
    for key in ("reviewer", "model", "tool_version"):
        value = stored.get(key)
        if not isinstance(value, str) or not value.strip():
            return False
    for key in ("changed_files", "changed_lines"):
        value = stored.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return False
    recorded_at = stored.get("recorded_at")
    if not isinstance(recorded_at, str):
        return False
    try:
        datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def receipt_path(policy: dict[str, object], tree_hash: str, root: Path = ROOT) -> Path:
    """One receipt file per tree hash, under the policy's receipt_dir."""
    return root / str(policy["receipt_dir"]) / f"{tree_hash}.json"


def _read_receipt(path: Path, tree_hash: str) -> dict[str, object] | None:
    """Return the stored receipt, None when absent, or raise when unusable.

    The filename is the tree hash, so a file whose contents name a different
    tree is corrupt rather than stale: something wrote the wrong bytes there.
    A schema-1 receipt is absent, not corrupt: it was hashed over the whole
    tree and recorded neither guard nor test state, so it cannot be checked.
    """
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReceiptError(f"receipt unreadable ({path}): {exc}") from exc

    if _schema_is_pre_format(stored):
        return None
    if not _valid_receipt(stored, tree_hash):
        raise ReceiptError(f"receipt is corrupt or names another tree ({path})")
    return stored


def _schema_is_pre_format(stored: object) -> bool:
    """True only for the integer schema-1 receipts written before this format."""
    if not isinstance(stored, dict):
        return False
    schema = stored.get("schema")
    return isinstance(schema, int) and not isinstance(schema, bool) and schema == 1


def _receipt_predates_format(path: Path) -> bool:
    """True when a readable receipt exists in the older schema."""
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return _schema_is_pre_format(stored)


def requires_receipt(policy: dict[str, object], change: dict[str, object]) -> bool:
    """Return True when the change meets both policy thresholds."""
    return (
        change["changed_files"] >= policy["min_changed_files"]
        and change["changed_lines"] >= policy["min_changed_lines"]
    )


def _has_findings_counts(stored: dict[str, object]) -> bool:
    """Return True when `stored` carries a findings block with integer counts."""
    findings = stored.get("findings")
    if not isinstance(findings, dict):
        return False
    for key in ("total", "verified", "read", "inferred"):
        value = findings.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return False
    return True


def _differing_guards(stored: object, current: dict[str, str]) -> list[str]:
    """Name the guard files whose recorded hash no longer matches the disk."""
    if not isinstance(stored, dict):
        return sorted(current)
    return sorted(
        path
        for path in set(stored) | set(current)
        if stored.get(path) != current.get(path)
    )


def _weakened_tests(stored: object, current: dict[str, dict[str, object]]) -> list[str]:
    """Name every recorded test that is gone or now has fewer tests or asserts."""
    if not isinstance(stored, dict):
        return []
    weakened: list[str] = []
    for path, recorded in sorted(stored.items()):
        now = current.get(path)
        if now is None or not isinstance(recorded, dict):
            weakened.append(str(path))
            continue
        for key in ("asserts", "tests"):
            before = recorded.get(key)
            after = now.get(key)
            if not isinstance(before, int) or isinstance(before, bool):
                weakened.append(str(path))
                break
            if not isinstance(after, int) or isinstance(after, bool) or after < before:
                weakened.append(str(path))
                break
    return weakened


def record_receipt(
    reviewer: str,
    model: str,
    root: Path = ROOT,
    git: str = GIT,
    rationale: str = "",
    findings_path: Path | None = None,
) -> tuple[Path, dict[str, object]]:
    """Write a receipt for the current change set and return (path, receipt).

    `rationale` records why the tree was approved. It is metadata about
    the review, never part of the tree: the hash inputs stay untouched.
    When the change requires a receipt, `findings_path` is mandatory.
    When `findings_path` is provided, the report must pass `review_check`
    before anything is written, and its counts and sha256 are recorded.
    """
    policy = load_policy(root)
    change = compute_change_set(root, git)
    tree_hash = str(change["tree_hash"])
    try:
        index_tree = runtime_probe.current_index_tree(root, git)
    except RuntimeError as exc:
        raise ReceiptError(
            f"cannot record a receipt without an index tree: {exc}"
        ) from exc

    if requires_receipt(policy, change) and findings_path is None:
        raise ReceiptError(
            f"change is large ({change['changed_files']} file(s) / "
            f"{change['changed_lines']} changed line(s)): "
            "pass --findings with a report from the reviewer"
        )

    findings_summary: dict[str, object] | None = None
    if findings_path is not None:
        try:
            checked = review_check.check_file(findings_path)
        except review_check.ReportReadError as exc:
            raise ReceiptError(str(exc)) from exc
        if not checked["ok"]:
            reasons = "; ".join(str(r) for r in checked["reasons"])
            raise ReceiptError(f"findings report rejected ({findings_path}): {reasons}")
        counts = checked["counts"]
        findings_summary = {
            "total": counts["total"],
            "verified": counts["verified"],
            "read": counts["read"],
            "inferred": counts["inferred"],
            "sha256": checked["sha256"],
        }

    receipt: dict[str, object] = {
        "schema": SCHEMA_VERSION,
        "tree_hash": tree_hash,
        "code_hash": tree_hash,
        "index_tree": index_tree,
        "guard_hash": guard_hash(root),
        "guard_files": _guard_file_hashes(root),
        "tests_meta": tests_meta(root, git),
        "reviewer": reviewer,
        "model": model,
        "rationale": rationale,
        "recorded_at": (
            datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        ),
        "changed_files": change["changed_files"],
        "changed_lines": change["changed_lines"],
        "tool_version": TOOL_VERSION,
    }
    if findings_summary is not None:
        receipt["findings"] = findings_summary

    path = receipt_path(policy, tree_hash, root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise ReceiptError(f"could not write receipt ({path}): {exc}") from exc
    return path, receipt


def _runtime_evidence(
    root: Path, stored: dict[str, object], git: str
) -> tuple[str, str, str]:
    """Return (status, reason, index_tree) for contract-backed runtime evidence.

    'absent' when the project carries no feature map, 'pass' when a passing report
    covers the index tree, 'fail' when it does not, 'error' when the index tree
    cannot be read. Only the caller decides whether a non-pass blocks.
    """
    if not (Path(root) / "contracts" / "feature-map.json").is_file():
        return "absent", "", ""
    try:
        index_tree = str(runtime_probe.current_index_tree(root, git))
    except RuntimeError as exc:
        return "error", str(exc), ""
    recorded = stored.get("index_tree")
    if isinstance(recorded, str) and recorded and recorded != index_tree:
        return (
            "fail",
            f"receipt index_tree {recorded} does not match {index_tree}",
            index_tree,
        )
    if runtime_probe.report_ok(runtime_probe.read_report(root, index_tree)):
        return "pass", "", index_tree
    return (
        "fail",
        f"no passing runtime report for index tree {index_tree}; run python tools/runtime_probe.py",
        index_tree,
    )


def verify(root: Path = ROOT, git: str = GIT) -> dict[str, object]:
    """Decide whether this change set needs a receipt it does not have.

    Returns the decision as a dict so the text and --json paths share one
    answer: exit_code, required, reason, plus the measured values.
    """
    policy = load_policy(root)
    change = compute_change_set(root, git)

    changed_files = change["changed_files"]
    changed_lines = change["changed_lines"]
    tree_hash = str(change["tree_hash"])
    required = requires_receipt(policy, change)

    result: dict[str, object] = {
        "required": required,
        "tree_hash": tree_hash,
        "changed_files": changed_files,
        "changed_lines": changed_lines,
        "receipt": None,
        "exit_code": 0,
        "reason": "",
    }

    measured = (
        f"{changed_files} file(s) / {changed_lines} changed line(s) against "
        f"thresholds {policy['min_changed_files']} file(s) and "
        f"{policy['min_changed_lines']} line(s)"
    )

    if not required:
        result["reason"] = f"review not required: {measured}"
        return result

    path = receipt_path(policy, tree_hash, root)
    stored = _read_receipt(path, tree_hash)
    if stored is None:
        result["exit_code"] = 1
        if _receipt_predates_format(path):
            result["reason"] = (
                f"review required: {measured} - receipt for tree {tree_hash} "
                "predates the format and has to be recorded again"
            )
            return result
        result["reason"] = (
            f"review required: {measured} - no receipt for tree {tree_hash}; "
            "run `python tools/review_receipt.py record` after /review"
        )
        others = sorted(path.parent.glob("*.json")) if path.parent.is_dir() else []
        if others:
            result["reason"] += (
                f" ({len(others)} receipt(s) exist for other trees; a receipt for a "
                "stale tree does not count)"
            )
        return result

    if not _has_findings_counts(stored):
        result["exit_code"] = 1
        result["reason"] = (
            f"review required: {measured} - receipt for tree {tree_hash} "
            "predates the findings requirement and has to be recorded again with --findings"
        )
        return result

    rationale = stored.get("rationale")
    if policy.get("require_rationale") is True and not (
        isinstance(rationale, str) and rationale.strip()
    ):
        result["exit_code"] = 1
        result["reason"] = (
            f"review required: {measured} - receipt for tree {tree_hash} "
            "has no rationale; re-run `python tools/review_receipt.py "
            "record --rationale TEXT` to record why the tree was approved"
        )
        return result

    current_guard_files = _guard_file_hashes(root)
    if stored.get("guard_hash") != guard_hash(root):
        differing = _differing_guards(stored.get("guard_files"), current_guard_files)
        if not differing:
            differing = sorted(current_guard_files)
        result["exit_code"] = 1
        result["reason"] = (
            f"review required: {measured} - receipt for tree {tree_hash} "
            "was recorded against a different guard set; changed guard file(s): "
            + ", ".join(differing)
        )
        return result

    weakened = _weakened_tests(stored.get("tests_meta"), tests_meta(root, git))
    if weakened:
        result["exit_code"] = 1
        result["reason"] = (
            f"review required: {measured} - receipt for tree {tree_hash} "
            "was recorded before test file(s) were weakened: " + ", ".join(weakened)
        )
        return result

    runtime_status, runtime_reason, index_tree = _runtime_evidence(root, stored, git)
    mode = runtime_probe.gate_mode(root)
    result["runtime"] = {"status": runtime_status, "mode": mode}
    if index_tree:
        result["index_tree"] = index_tree
    runtime_note = ""
    if runtime_status in ("fail", "error"):
        if mode == "enforce":
            result["exit_code"] = 1
            result["reason"] = (
                f"review required: {measured} - runtime evidence not satisfied "
                f"for tree {index_tree or 'unknown'}: {runtime_reason}"
            )
            return result
        runtime_note = f" - runtime advisory: {runtime_reason}"

    result["receipt"] = str(path)
    result["reason"] = (
        f"review recorded for tree {tree_hash} by {stored.get('reviewer')} / "
        f"{stored.get('model')} at {stored.get('recorded_at')}"
    )
    result["reason"] += runtime_note
    if isinstance(rationale, str) and rationale.strip():
        result["reason"] += f" - rationale: {rationale}"
    return result


def _utc_now() -> str:
    """Current UTC timestamp as ISO-8601, written to every advisory row."""
    return datetime.now(timezone.utc).isoformat()


def _append_advisory_row(root: Path, row: dict[str, object]) -> None:
    """Append one advisory row. A missing or unwritable log must never raise."""
    path = root / ADVISORY_LOG
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError:
        pass


def _new_advisory_row() -> dict[str, object]:
    """The advisory row every measurement starts from, before verify() runs."""
    return {
        "ts": _utc_now(),
        "required": False,
        "had_receipt": False,
        "changed_files": 0,
        "changed_lines": 0,
        "tree_hash": "",
        "error": None,
    }


def _apply_verify_result(
    row: dict[str, object], result: dict[str, object]
) -> str | None:
    """Fill `row` from one verify() verdict and return the advisory message.

    Shared by `verify --advisory` and `verify --with-advisory` so the row
    fields and the firing message cannot drift apart. Returns None when review
    is not required or a receipt exists.
    """
    required = bool(result["required"])
    row["required"] = required
    row["changed_files"] = result["changed_files"]
    row["changed_lines"] = result["changed_lines"]
    row["tree_hash"] = str(result["tree_hash"])
    had_receipt = required and result.get("receipt") is not None
    row["had_receipt"] = had_receipt
    if required and not had_receipt:
        return (
            f"[review-advisory] review required: {result['changed_files']} "
            f"file(s) / {result['changed_lines']} line(s), no receipt for "
            f"{result['tree_hash']} - run: python tools/review_receipt.py "
            "record --reviewer NAME --model MODEL"
        )
    return None


def advisory_verify(root: Path = ROOT, git: str = GIT, verbose: bool = False) -> int:
    """Measure instead of gate: the same decision as verify, never non-zero.

    Mirrors `verify` exactly - same policy, change set, hash and receipt check -
    but records one row to ADVISORY_LOG and always returns 0. An operational
    failure (missing git, unreadable policy or receipt) becomes the row's
    `error` field rather than an exit code, so the measurement never blocks a
    commit.
    """
    row = _new_advisory_row()
    try:
        result = verify(root, git)
        message = _apply_verify_result(row, result)
        if message is not None:
            print(message, file=sys.stderr)
        elif verbose:
            print(result["reason"])
    except ReceiptError as exc:
        row["error"] = str(exc)

    _append_advisory_row(root, row)
    return 0


def verify_with_advisory(
    root: Path = ROOT, git: str = GIT
) -> tuple[int, dict[str, object]]:
    """Run verify() once, append one advisory row, and return the real verdict.

    The hook runner needs both outcomes from one subprocess: the advisory
    measurement and the real verify gate. `verify` is computed exactly once, the
    row is built by the same helper `--advisory` uses, and the returned exit code
    is verify's own, so an operational failure (ReceiptError) still exits 2 while
    its row records the error.
    """
    row = _new_advisory_row()
    try:
        result = verify(root, git)
    except ReceiptError as exc:
        row["error"] = str(exc)
        _append_advisory_row(root, row)
        return 2, {
            "advisory": {"row": row, "message": None},
            "verify": None,
            "error": str(exc),
            "exit_code": 2,
        }

    message = _apply_verify_result(row, result)
    _append_advisory_row(root, row)
    exit_code = int(result["exit_code"])
    return exit_code, {
        "advisory": {"row": row, "message": message},
        "verify": result,
        "exit_code": exit_code,
    }


def stats(root: Path = ROOT) -> dict[str, object]:
    """Summarize ADVISORY_LOG: totals, the firing ratio and the latest firing.

    The ratio is required-without-receipt runs over total runs - the share of
    commits a blocking gate would have refused. A missing log reports zeros.
    """
    path = root / ADVISORY_LOG
    rows: list[dict[str, object]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    rows.append(parsed)
    except (OSError, UnicodeDecodeError):
        pass

    total = len(rows)
    required = sum(1 for row in rows if row.get("required") is True)
    required_without_receipt = sum(
        1
        for row in rows
        if row.get("required") is True and row.get("had_receipt") is not True
    )
    ratio = (required_without_receipt / total) if total else 0.0

    most_recent = "never"
    for row in rows:
        if row.get("required") is True and row.get("had_receipt") is not True:
            ts = row.get("ts")
            if isinstance(ts, str) and (most_recent == "never" or ts > most_recent):
                most_recent = ts

    return {
        "total": total,
        "required": required,
        "required_without_receipt": required_without_receipt,
        "ratio": ratio,
        "most_recent": most_recent,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="review_receipt.py",
        description=(
            "Record and verify review receipts for the current change set. A receipt "
            "proves a review was recorded for that tree, not that the review was good."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    record = sub.add_parser("record", help="write one receipt for the current tree")
    record.add_argument(
        "--reviewer", required=True, help="declarative reviewer label, e.g. codex"
    )
    record.add_argument(
        "--model", required=True, help="declarative model label, e.g. gpt-6.1-sol"
    )
    record.add_argument(
        "--rationale",
        default="",
        help="why this tree was approved (stored with the receipt)",
    )
    record.add_argument(
        "--findings",
        type=Path,
        default=None,
        help="path to a review findings report verified before recording",
    )
    record.add_argument(
        "--json",
        action="store_true",
        help="print the receipt as JSON instead of its path",
    )

    check = sub.add_parser(
        "verify", help="decide whether a receipt is required and present"
    )
    check.add_argument("--json", action="store_true", help="print the decision as JSON")
    check.add_argument(
        "--advisory",
        action="store_true",
        help="measure without blocking: always exit 0 and log one row",
    )
    check.add_argument(
        "--with-advisory",
        action="store_true",
        help=(
            "one verify run that also logs one advisory row and prints both "
            "outcomes as JSON; exits with the real verify code"
        ),
    )
    check.add_argument(
        "--verbose",
        action="store_true",
        help="with --advisory, also print when review is not required or present",
    )

    sub.add_parser("stats", help="summarize the advisory measurement log")
    return parser


def main(argv: list[str] | None = None, root: Path = ROOT, git: str = GIT) -> int:
    """CLI entry point. `root` and `git` exist so tests can fence a temp repo."""
    args = build_parser().parse_args(argv)

    if args.command == "verify" and args.advisory and args.with_advisory:
        print(
            "[FAIL] --advisory and --with-advisory are mutually exclusive",
            file=sys.stderr,
        )
        return 2

    try:
        if args.command == "record":
            path, receipt = record_receipt(
                args.reviewer,
                args.model,
                root,
                git,
                args.rationale,
                findings_path=args.findings,
            )
            print(json.dumps(receipt, indent=2) if args.json else path)
            return 0
        if args.command == "stats":
            report = stats(root)
            print(f"total runs: {report['total']}")
            print(f"required: {report['required']}")
            print(f"required without receipt: {report['required_without_receipt']}")
            print(f"ratio: {report['ratio']}")
            print(f"most recent required-without-receipt: {report['most_recent']}")
            return 0
        if args.command == "verify" and args.with_advisory:
            code, payload = verify_with_advisory(root, git)
            print(json.dumps(payload, indent=2))
            return code
        if args.advisory:
            return advisory_verify(root, git, args.verbose)
        result = verify(root, git)
    except ReceiptError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2) if args.json else result["reason"])
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
