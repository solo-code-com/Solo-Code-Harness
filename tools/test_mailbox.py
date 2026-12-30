#!/usr/bin/env python3
"""Tests for tools/mailbox.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import mailbox


def test_post_list_answer_and_immutable_answered(tmp_path: Path, capsys):
    rc = mailbox.main(
        [
            "post",
            "--question",
            "Should we keep strict lock or retry?",
            "--option",
            "A: Fail closed",
            "--option",
            "B: Retry once",
            "--evidence",
            "3 lock conflicts in opencode",
            "--task-key",
            "lock-policy",
            "--lock-path",
            "tools/router.py",
            "--fence-token",
            "7",
            "--root",
            str(tmp_path),
        ]
    )
    assert rc == 0
    posted = json.loads(capsys.readouterr().out)
    item_id = posted["id"]
    assert posted["status"] == "pending"
    assert posted["fence_token"] == 7

    assert mailbox.main(["summary", "--root", str(tmp_path)]) == 0
    assert "1 pending" in capsys.readouterr().out

    assert (
        mailbox.main(["list", "--status", "pending", "--json", "--root", str(tmp_path)])
        == 0
    )
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1

    assert (
        mailbox.main(
            [
                "answer",
                item_id,
                "--choice",
                "A: Fail closed",
                "--note",
                "P1 wins",
                "--root",
                str(tmp_path),
            ]
        )
        == 0
    )
    answered = json.loads(capsys.readouterr().out)
    assert answered["status"] == "answered"
    assert answered["answer"]["choice"] == "A: Fail closed"

    # Answered item cannot be overwritten or dismissed
    assert (
        mailbox.main(["answer", item_id, "--choice", "B", "--root", str(tmp_path)]) == 1
    )
    assert mailbox.main(["dismiss", item_id, "--root", str(tmp_path)]) == 1
    capsys.readouterr()

    assert mailbox.main(["summary", "--root", str(tmp_path)]) == 0
    assert "0 pending" in capsys.readouterr().out


def test_dismiss_and_path_traversal_blocked(tmp_path: Path, capsys):
    item = mailbox.post_item(
        tmp_path,
        question="Prune heavy unused skill?",
        options=["Keep", "Archive"],
        evidence="0 uses in 60 days",
    )
    assert (
        mailbox.main(
            ["dismiss", item["id"], "--note", "later", "--root", str(tmp_path)]
        )
        == 0
    )
    dismissed = json.loads(capsys.readouterr().out)
    assert dismissed["status"] == "dismissed"

    assert mailbox.main(["list", "--status", "dismissed", "--root", str(tmp_path)]) == 0
    assert item["id"] in capsys.readouterr().out

    for bad_id in ("../evil", "a/b", "a\\b", ".hidden"):
        with pytest.raises(ValueError, match="invalid mailbox id"):
            mailbox.answer_item(tmp_path, bad_id, choice="X")
