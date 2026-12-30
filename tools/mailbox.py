#!/usr/bin/env python3
"""mailbox.py — asynchronous Needs-Input Mailbox under `.solocode/mailbox/`.

Stores human decision requests as local-only JSON files when an autonomous run
hits a genuine judgment call, principle conflict, or high-risk ambiguity.

Stdlib-only (P2). Never modifies git-tracked files or auto-deletes locks.
"""

from __future__ import annotations

import argparse
import json
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
_VALID_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_VALID_STATUSES = ("pending", "answered", "dismissed")


def _default_root() -> Path:
    return ROOT if ROOT.is_dir() else Path.cwd()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mailbox_dir(root: Path) -> Path:
    return Path(root) / ".solocode" / "mailbox"


def _validate_id(item_id: str) -> str:
    if not isinstance(item_id, str) or not _VALID_ID_RE.match(item_id):
        raise ValueError(f"invalid mailbox id: {item_id!r}")
    return item_id


def _item_path(root: Path, item_id: str) -> Path:
    clean = _validate_id(item_id)
    base = _mailbox_dir(root).resolve()
    target = (base / f"{clean}.json").resolve()
    if target.parent != base:
        raise ValueError(f"path traversal rejected for id: {item_id!r}")
    return target


def post_item(
    root: Path,
    *,
    question: str,
    options: Sequence[str],
    evidence: str,
    task_key: str = "",
    locked_paths: Sequence[str] | None = None,
    fence_token: int | None = None,
    item_id: str | None = None,
) -> dict[str, Any]:
    """Create a pending mailbox item and return its payload."""
    clean_q = question.strip()
    if not clean_q:
        raise ValueError("question must not be empty")
    clean_opts = [
        opt.strip() for opt in options if isinstance(opt, str) and opt.strip()
    ]
    if len(clean_opts) < 2 or len(clean_opts) > 3:
        raise ValueError("options must contain 2 to 3 non-empty choices")
    clean_ev = evidence.strip()
    if not clean_ev:
        raise ValueError("evidence must not be empty")

    if item_id is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        item_id = f"{stamp}-{uuid.uuid4().hex[:6]}"
    path = _item_path(root, item_id)
    if path.exists():
        raise FileExistsError(f"mailbox item already exists: {item_id}")

    payload: dict[str, Any] = {
        "id": item_id,
        "created_at": _now_iso(),
        "status": "pending",
        "task_key": task_key.strip(),
        "question": clean_q,
        "options": clean_opts,
        "evidence": clean_ev,
        "locked_paths": [p.strip() for p in (locked_paths or []) if p.strip()],
        "fence_token": fence_token,
        "answer": None,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return payload


def list_items(root: Path, status: str = "all") -> list[dict[str, Any]]:
    """List mailbox items filtered by status ('pending', 'answered', 'dismissed', or 'all')."""
    if status != "all" and status not in _VALID_STATUSES:
        raise ValueError(f"invalid status filter: {status!r}")
    mdir = _mailbox_dir(root)
    if not mdir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(mdir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if status == "all" or data.get("status") == status:
            items.append(data)
    return items


def _load_mutable_item(root: Path, item_id: str) -> tuple[Path, dict[str, Any]]:
    path = _item_path(root, item_id)
    if not path.is_file():
        raise FileNotFoundError(f"mailbox item not found: {item_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"corrupt mailbox item: {item_id}")
    if data.get("status") == "answered":
        raise ValueError(f"mailbox item already answered and immutable: {item_id}")
    return path, data


def answer_item(
    root: Path, item_id: str, *, choice: str, note: str = ""
) -> dict[str, Any]:
    """Record a human decision on a pending/dismissed item, locking it as answered."""
    clean_choice = choice.strip()
    if not clean_choice:
        raise ValueError("choice must not be empty")
    path, data = _load_mutable_item(root, item_id)
    data["status"] = "answered"
    data["answer"] = {
        "choice": clean_choice,
        "note": note.strip(),
        "answered_at": _now_iso(),
    }
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return data


def dismiss_item(root: Path, item_id: str, *, note: str = "") -> dict[str, Any]:
    """Dismiss a pending mailbox item without overwriting an already-answered one."""
    path, data = _load_mutable_item(root, item_id)
    data["status"] = "dismissed"
    data["answer"] = {
        "choice": "dismissed",
        "note": note.strip(),
        "answered_at": _now_iso(),
    }
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return data


def summary_line(root: Path) -> str:
    """Return a compact one-line summary of pending mailbox items."""
    pending = list_items(root, status="pending")
    if not pending:
        return "mailbox: 0 pending"
    ids = ", ".join(str(item.get("id", "?")) for item in pending[:5])
    extra = f" (+{len(pending) - 5} more)" if len(pending) > 5 else ""
    return f"mailbox: {len(pending)} pending ({ids}{extra})"


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for mailbox."""
    ap = argparse.ArgumentParser(
        prog="mailbox",
        description="Manage asynchronous Needs-Input Mailbox items under .solocode/mailbox/.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_post = sub.add_parser("post", help="post a new pending decision item")
    p_post.add_argument("--question", required=True)
    p_post.add_argument("--option", action="append", required=True, dest="options")
    p_post.add_argument("--evidence", required=True)
    p_post.add_argument("--task-key", default="")
    p_post.add_argument("--lock-path", action="append", default=[], dest="lock_paths")
    p_post.add_argument("--fence-token", type=int, default=None)
    p_post.add_argument("--root", type=Path, default=_default_root())

    p_list = sub.add_parser("list", help="list mailbox items")
    p_list.add_argument("--status", choices=(*_VALID_STATUSES, "all"), default="all")
    p_list.add_argument("--json", action="store_true", dest="as_json")
    p_list.add_argument("--root", type=Path, default=_default_root())

    p_ans = sub.add_parser("answer", help="record a decision for a mailbox item")
    p_ans.add_argument("id")
    p_ans.add_argument("--choice", required=True)
    p_ans.add_argument("--note", default="")
    p_ans.add_argument("--root", type=Path, default=_default_root())

    p_dis = sub.add_parser("dismiss", help="dismiss a pending mailbox item")
    p_dis.add_argument("id")
    p_dis.add_argument("--note", default="")
    p_dis.add_argument("--root", type=Path, default=_default_root())

    p_sum = sub.add_parser("summary", help="print a one-line pending summary")
    p_sum.add_argument("--root", type=Path, default=_default_root())

    return ap


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for mailbox."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.cmd == "post":
            item = post_item(
                args.root,
                question=args.question,
                options=args.options,
                evidence=args.evidence,
                task_key=args.task_key,
                locked_paths=args.lock_paths,
                fence_token=args.fence_token,
            )
            print(json.dumps(item, ensure_ascii=False))
            return 0
        if args.cmd == "list":
            items = list_items(args.root, status=args.status)
            if args.as_json:
                print(json.dumps(items, indent=2, ensure_ascii=False))
            else:
                for it in items:
                    print(f"[{it.get('status')}] {it.get('id')}: {it.get('question')}")
            return 0
        if args.cmd == "answer":
            updated = answer_item(
                args.root, args.id, choice=args.choice, note=args.note
            )
            print(json.dumps(updated, ensure_ascii=False))
            return 0
        if args.cmd == "dismiss":
            updated = dismiss_item(args.root, args.id, note=args.note)
            print(json.dumps(updated, ensure_ascii=False))
            return 0
        if args.cmd == "summary":
            print(summary_line(args.root))
            return 0
    except (ValueError, FileNotFoundError, FileExistsError) as exc:
        print(f"[mailbox] {exc}", file=sys.stderr)
        return 1
    return 0


import sys  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
