#!/usr/bin/env python3
"""Tests for tools/skill_proposal.py.

Usage:
    python -m pytest tools/test_skill_proposal.py -q
"""

from __future__ import annotations

import importlib.util
import json
import subprocess  # noqa: S404 - invokes Python CLI under test
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "skill_proposal.py"

EXPECTED_MANIFEST_FIELDS = {
    "slug",
    "created",
    "expires",
    "canary",
    "rationale",
    "evidence",
    "state",
    "promoted_at",
    "last_run",
}


def _load_tool():
    spec = importlib.util.spec_from_file_location("skill_proposal_under_test", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _py_canary(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _run_cli(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed test argv, no shell
        [sys.executable, str(TOOL), "--root", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def test_propose_passing_canary_stores_skill_and_proposed_state(tmp_path: Path) -> None:
    """1. Passing canary writes SKILL.md, state='proposed', and last_run.ok=True."""
    sp = _load_tool()
    now = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)
    manifest = sp.propose(
        tmp_path,
        "good-skill",
        "# Good Skill\nAlways verify outputs.\n",
        _py_canary("import sys; print('canary-ok'); sys.exit(0)"),
        rationale="Prevent unverified claims",
        evidence="incident-42",
        now=now,
    )

    pdir = tmp_path / sp.PROPOSAL_DIR / "good-skill"
    assert (pdir / "SKILL.md").read_text(encoding="utf-8").startswith("# Good Skill")
    assert (pdir / "proposal.json").is_file()
    assert manifest["state"] == "proposed"
    assert manifest["last_run"]["ok"] is True
    assert "canary-ok" in manifest["last_run"]["output"]
    assert manifest["promoted_at"] is None


def test_propose_failing_canary_rejects_keeps_files_and_cli_exits_2(
    tmp_path: Path,
) -> None:
    """2. Failing canary records state='rejected', keeps files, and CLI exits 2."""
    sp = _load_tool()
    manifest = sp.propose(
        tmp_path,
        "bad-skill",
        "# Bad Skill\nBroken canary.\n",
        _py_canary("import sys; print('boom'); sys.exit(1)"),
        rationale="Testing failure",
    )

    pdir = tmp_path / sp.PROPOSAL_DIR / "bad-skill"
    assert manifest["state"] == "rejected"
    assert manifest["last_run"]["ok"] is False
    assert "boom" in manifest["last_run"]["output"]
    assert (pdir / "SKILL.md").is_file()
    assert (pdir / "proposal.json").is_file()

    skill_src = tmp_path / "incoming.md"
    skill_src.write_text("# CLI Failing Skill\nBody.\n", encoding="utf-8")
    proc = _run_cli(
        tmp_path,
        "propose",
        "--slug",
        "cli-bad-skill",
        "--skill",
        str(skill_src),
        "--canary",
        f'"{sys.executable}" -c "import sys; sys.exit(1)"',
        "--rationale",
        "Check CLI exit code 2",
        "--evidence",
        "ev-1",
        "--evidence",
        "ev-2",
        "--json",
    )
    assert proc.returncode == 2
    cli_manifest = json.loads(proc.stdout)
    assert cli_manifest["state"] == "rejected"
    assert cli_manifest["evidence"] == "ev-1\nev-2"
    cli_dir = tmp_path / sp.PROPOSAL_DIR / "cli-bad-skill"
    assert (cli_dir / "SKILL.md").is_file()
    assert (cli_dir / "proposal.json").is_file()


def test_check_flips_rejected_to_proposed_after_canary_passes(tmp_path: Path) -> None:
    """3. check() flips state from rejected to proposed once the canary passes."""
    sp = _load_tool()
    canary = _py_canary(
        "from pathlib import Path; import sys; "
        "sys.exit(0 if Path('pass.flag').exists() else 1)"
    )
    initial = sp.propose(
        tmp_path,
        "flaky-skill",
        "# Flaky Skill\nNeeds flag.\n",
        canary,
        rationale="Verify check transitions",
    )
    assert initial["state"] == "rejected"

    pdir = tmp_path / sp.PROPOSAL_DIR / "flaky-skill"
    (pdir / "pass.flag").write_text("ok\n", encoding="utf-8")

    updated = sp.check(tmp_path, "flaky-skill")
    assert updated["state"] == "proposed"
    assert updated["last_run"]["ok"] is True

    (pdir / "pass.flag").unlink()
    relapsed = sp.check(tmp_path, "flaky-skill")
    assert relapsed["state"] == "rejected"
    assert relapsed["last_run"]["ok"] is False


def test_promote_refuses_rejected_proposal_and_writes_nothing(tmp_path: Path) -> None:
    """4. promote() refuses a rejected proposal and writes nothing."""
    sp = _load_tool()
    sp.propose(
        tmp_path,
        "rejected-skill",
        "# Rejected\nDo not promote.\n",
        _py_canary("import sys; sys.exit(1)"),
        rationale="Should stay rejected",
    )
    manifest_file = tmp_path / sp.PROPOSAL_DIR / "rejected-skill" / "proposal.json"
    before_bytes = manifest_file.read_bytes()

    with pytest.raises(ValueError):
        sp.promote(tmp_path, "rejected-skill")

    assert manifest_file.read_bytes() == before_bytes
    assert not (tmp_path / ".kilo" / "skill" / "rejected-skill").exists()

    proc = _run_cli(tmp_path, "promote", "rejected-skill")
    assert proc.returncode == 2
    assert manifest_file.read_bytes() == before_bytes


def test_promote_sets_promoted_at_and_returns_destination_without_creating_it(
    tmp_path: Path,
) -> None:
    """5. promote() sets promoted_at and returns .kilo/skill/<slug> without creating it."""
    sp = _load_tool()
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 11, 2, 9, 30, 0, tzinfo=timezone.utc)
    sp.propose(
        tmp_path,
        "ready-skill",
        "# Ready Skill\nGood to promote.\n",
        _py_canary("import sys; sys.exit(0)"),
        rationale="Ready for manual move",
        now=t0,
    )

    dest = sp.promote(tmp_path, "ready-skill", now=t1)
    assert dest == tmp_path / ".kilo" / "skill" / "ready-skill"
    assert not dest.exists()
    assert not (tmp_path / ".kilo").exists()

    saved = json.loads(
        (tmp_path / sp.PROPOSAL_DIR / "ready-skill" / "proposal.json").read_text(
            encoding="utf-8"
        )
    )
    assert saved["state"] == "promoted"
    assert saved["promoted_at"] == t1.isoformat()


def test_expired_lists_past_expires_and_excludes_fresh(tmp_path: Path) -> None:
    """6. expired() returns stale slugs and omits fresh ones for a frozen now."""
    sp = _load_tool()
    old_time = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    fresh_time = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    frozen_now = datetime(2026, 11, 15, 0, 0, 0, tzinfo=timezone.utc)

    sp.propose(
        tmp_path,
        "old-skill",
        "# Old\nExpired.\n",
        _py_canary("import sys; sys.exit(0)"),
        rationale="Old",
        now=old_time,
    )
    sp.propose(
        tmp_path,
        "fresh-skill",
        "# Fresh\nStill valid.\n",
        _py_canary("import sys; sys.exit(0)"),
        rationale="Fresh",
        now=fresh_time,
    )

    stale = sp.expired(tmp_path, now=frozen_now)
    assert stale == ["old-skill"]


def test_propose_refuses_existing_slug_empty_and_oversized_skill(
    tmp_path: Path,
) -> None:
    """7. propose() refuses duplicate slugs, empty skill text, and > 64 KB files."""
    sp = _load_tool()
    sp.propose(
        tmp_path,
        "dup-skill",
        "# Original\nFirst.\n",
        _py_canary("import sys; sys.exit(0)"),
        rationale="First",
    )

    with pytest.raises(FileExistsError):
        sp.propose(
            tmp_path,
            "dup-skill",
            "# Overwrite\nSecond.\n",
            _py_canary("import sys; sys.exit(0)"),
            rationale="Duplicate",
        )

    assert "First." in (
        tmp_path / sp.PROPOSAL_DIR / "dup-skill" / "SKILL.md"
    ).read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        sp.propose(
            tmp_path,
            "empty-skill",
            "   \n\t ",
            _py_canary("import sys; sys.exit(0)"),
            rationale="Empty",
        )

    oversized = "a" * (64 * 1024 + 1)
    with pytest.raises(ValueError):
        sp.propose(
            tmp_path,
            "huge-skill",
            oversized,
            _py_canary("import sys; sys.exit(0)"),
            rationale="Too large",
        )


def test_manifest_round_trips_through_json_with_expected_fields(
    tmp_path: Path,
) -> None:
    """8. Manifest round-trips through JSON with all required fields intact."""
    sp = _load_tool()
    created = datetime(2026, 11, 10, 14, 15, 0, tzinfo=timezone.utc)
    canary = _py_canary("import sys; print('hello'); sys.exit(0)")

    manifest = sp.propose(
        tmp_path,
        "roundtrip-skill",
        "# Roundtrip\nCheck JSON fields.\n",
        canary,
        rationale="Schema contract",
        evidence="trace-99",
        now=created,
    )

    manifest_path = tmp_path / sp.PROPOSAL_DIR / "roundtrip-skill" / "proposal.json"
    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert set(loaded.keys()) == EXPECTED_MANIFEST_FIELDS
    assert loaded == manifest
    assert loaded["slug"] == "roundtrip-skill"
    assert loaded["created"] == created.isoformat()
    assert loaded["expires"] == (created + timedelta(days=90)).isoformat()
    assert loaded["canary"] == canary
    assert loaded["rationale"] == "Schema contract"
    assert loaded["evidence"] == "trace-99"
    assert loaded["state"] == "proposed"
    assert loaded["promoted_at"] is None
    assert set(loaded["last_run"].keys()) == {"at", "ok", "output"}
    assert loaded["last_run"]["ok"] is True


def test_new_slug_list_order_and_output_tail(tmp_path: Path) -> None:
    """Bonus coverage: new_slug normalization, newest-first list, and 2000-char tail."""
    sp = _load_tool()
    slug = sp.new_slug(
        "Café & Résumé: Very Long Skill Title Exceeding Forty Characters!"
    )
    assert len(slug) <= 40
    assert slug.isascii()
    assert not slug.endswith("-")
    assert slug == "cafe-resume-very-long-skill-title-exceed"

    t1 = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 2, 0, 0, 0, tzinfo=timezone.utc)
    sp.propose(
        tmp_path,
        "older",
        "# Older\nBody.\n",
        _py_canary("import sys; sys.exit(0)"),
        rationale="Older",
        now=t1,
    )
    sp.propose(
        tmp_path,
        "newer",
        "# Newer\nBody.\n",
        _py_canary("import sys; print('x' * 2500); sys.exit(0)"),
        rationale="Newer",
        now=t2,
    )

    listed = sp.list_proposals(tmp_path)
    assert [item["slug"] for item in listed] == ["newer", "older"]
    assert len(listed[0]["last_run"]["output"]) == 2000


def test_internal_helpers_validation_and_manifest_errors(tmp_path: Path) -> None:
    """Cover validation branches, time coercion, and manifest read/write errors."""
    sp = _load_tool()

    assert sp._resolve_now(None).tzinfo is not None
    naive = datetime(2026, 5, 1, 12, 0, 0)
    assert sp._resolve_now(naive) == naive.replace(tzinfo=timezone.utc)

    assert sp._parse_iso(None) is None
    assert sp._parse_iso("   ") is None
    assert sp._parse_iso("not-a-date") is None
    assert sp._parse_iso("2026-01-01T00:00:00") == datetime(
        2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc
    )
    assert sp._parse_iso("2026-01-01T00:00:00Z") == datetime(
        2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc
    )

    for bad in ["", "   ", "..", "a..b", "a/b", "a\\b", "x" * 41]:
        with pytest.raises(ValueError):
            sp._validate_slug(bad)
    assert sp._validate_slug("ok-slug") == "ok-slug"

    with pytest.raises(ValueError):
        sp.new_slug(123)
    with pytest.raises(ValueError):
        sp.new_slug("!!!")

    assert sp._coerce_text(None) == ""
    assert sp._coerce_text(b"bytes-text") == "bytes-text"
    assert sp._combine_output("out", "err") == "out\nerr"
    assert sp._combine_output(None, None) == ""

    with pytest.raises(FileNotFoundError):
        sp._read_manifest(tmp_path, "missing")

    base = tmp_path / sp.PROPOSAL_DIR
    corrupt_dir = base / "corrupt"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "proposal.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        sp._read_manifest(tmp_path, "corrupt")

    list_dir = base / "as-list"
    list_dir.mkdir(parents=True)
    (list_dir / "proposal.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        sp._read_manifest(tmp_path, "as-list")


def test_run_canary_empty_timeout_and_oserror(monkeypatch, tmp_path: Path) -> None:
    sp = _load_tool()
    ok, out = sp.run_canary(tmp_path, [])
    assert ok is False
    assert "non-empty" in out

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("cmd", 1, output="timed out", stderr="err")

    monkeypatch.setattr(sp.subprocess, "run", _raise_timeout)
    ok, out = sp.run_canary(tmp_path, ["cmd"])
    assert ok is False
    assert "timeout after 120s" in out
    assert "timed out" in out

    def _raise_timeout_empty(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("cmd", 1)

    monkeypatch.setattr(sp.subprocess, "run", _raise_timeout_empty)
    ok, out = sp.run_canary(tmp_path, ["cmd"])
    assert ok is False
    assert out == "[timeout after 120s]"

    def _raise_oserror(*_args, **_kwargs):
        raise OSError("nope")

    monkeypatch.setattr(sp.subprocess, "run", _raise_oserror)
    ok, out = sp.run_canary(tmp_path, ["cmd"])
    assert ok is False
    assert "canary execution error" in out


def test_validate_skill_and_canary_reject_bad_types(tmp_path: Path) -> None:
    sp = _load_tool()
    with pytest.raises(ValueError):
        sp.propose(tmp_path, "bad-text", 123, ["x"], rationale="r")
    with pytest.raises(ValueError):
        sp.propose(tmp_path, "bad-canary-str", "text", "echo hi", rationale="r")
    with pytest.raises(ValueError):
        sp.propose(tmp_path, "bad-canary-empty", "text", [], rationale="r")
    with pytest.raises(ValueError):
        sp.propose(tmp_path, "bad-canary-part", "text", [""], rationale="r")
    with pytest.raises(ValueError):
        sp._validate_canary([1])


def test_check_keeps_promoted_state_when_canary_stays_green(tmp_path: Path) -> None:
    sp = _load_tool()
    sp.propose(
        tmp_path,
        "stays-green",
        "# Skill\nBody.\n",
        _py_canary("import sys; sys.exit(0)"),
        rationale="r",
    )
    sp.promote(tmp_path, "stays-green")
    updated = sp.check(tmp_path, "stays-green")
    assert updated["state"] == "promoted"
    assert updated["last_run"]["ok"] is True


def test_list_proposals_skips_entries_and_handles_corrupt(tmp_path: Path) -> None:
    sp = _load_tool()
    assert sp.list_proposals(tmp_path) == []

    base = tmp_path / sp.PROPOSAL_DIR
    base.mkdir(parents=True)
    (base / "stray-file.txt").write_text("x", encoding="utf-8")
    (base / "no-manifest").mkdir()
    corrupt = base / "corrupt"
    corrupt.mkdir()
    (corrupt / "proposal.json").write_text("{bad", encoding="utf-8")

    with pytest.raises(ValueError):
        sp.list_proposals(tmp_path)


def test_expired_skips_manifest_without_valid_slug(tmp_path: Path) -> None:
    sp = _load_tool()
    base = tmp_path / sp.PROPOSAL_DIR / "nameless"
    base.mkdir(parents=True)
    (base / "proposal.json").write_text(
        json.dumps({"slug": "", "created": "2020-01-01T00:00:00+00:00"}),
        encoding="utf-8",
    )
    assert sp.expired(tmp_path) == []


def test_parse_canary_string_variants(monkeypatch) -> None:
    sp = _load_tool()
    with pytest.raises(ValueError):
        sp._parse_canary_string("   ")
    assert sp._parse_canary_string("echo hi") == ["echo", "hi"]

    monkeypatch.setattr(sp.os, "name", "posix")
    assert sp._parse_canary_string("echo 'hi there'") == ["echo", "hi there"]
    with pytest.raises(ValueError):
        sp._parse_canary_string("'unterminated")

    monkeypatch.setattr(sp.shlex, "split", lambda *_a, **_k: [])
    with pytest.raises(ValueError):
        sp._parse_canary_string("echo")


def test_cli_main_in_process_commands(tmp_path: Path, capsys) -> None:
    sp = _load_tool()

    skill = tmp_path / "My Incoming Skill.md"
    skill.write_text("# Skill\nBody.\n", encoding="utf-8")
    script_text = "import sys; sys.exit(0)"

    rc = sp.main(
        [
            "--root",
            str(tmp_path),
            "propose",
            "--skill",
            str(skill),
            "--canary",
            f'"{sys.executable}" -c "{script_text}"',
            "--rationale",
            "why",
        ]
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == "my-incoming-skill: proposed"

    rc = sp.main(["--root", str(tmp_path), "list"])
    assert rc == 0
    assert "my-incoming-skill" in capsys.readouterr().out

    rc = sp.main(["--root", str(tmp_path), "list", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)[0]["slug"] == "my-incoming-skill"

    rc = sp.main(["--root", str(tmp_path), "check", "my-incoming-skill"])
    assert rc == 0
    assert "proposed" in capsys.readouterr().out

    rc = sp.main(["--root", str(tmp_path), "check", "my-incoming-skill", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["slug"] == "my-incoming-skill"

    rc = sp.main(["--root", str(tmp_path), "promote", "my-incoming-skill"])
    assert rc == 0
    assert capsys.readouterr().out.strip().endswith("my-incoming-skill")

    rc = sp.main(["--root", str(tmp_path), "expired"])
    assert rc == 0
    assert capsys.readouterr().out == ""

    rc = sp.main(["--root", str(tmp_path), "expired", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == []

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    rc = sp.main(["--root", str(empty_root), "list"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "(no proposals)"


def test_cli_main_promote_json_and_error_paths(tmp_path: Path, capsys) -> None:
    sp = _load_tool()

    skill = tmp_path / "skill.md"
    skill.write_text("# Skill\nBody.\n", encoding="utf-8")
    rc = sp.main(
        [
            "--root",
            str(tmp_path),
            "propose",
            "--slug",
            "json-promote",
            "--skill",
            str(skill),
            "--canary",
            f'"{sys.executable}" -c "import sys; sys.exit(0)"',
            "--rationale",
            "why",
            "--json",
        ]
    )
    assert rc == 0
    capsys.readouterr()

    rc = sp.main(["--root", str(tmp_path), "promote", "json-promote", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["slug"] == "json-promote"
    assert payload["destination"].endswith("json-promote")

    rc = sp.main(
        [
            "--root",
            str(tmp_path),
            "propose",
            "--slug",
            "missing-skill",
            "--skill",
            str(tmp_path / "does-not-exist.md"),
            "--canary",
            f'"{sys.executable}" -c "import sys; sys.exit(0)"',
            "--rationale",
            "why",
        ]
    )
    assert rc == 1
    assert "[FAIL]" in capsys.readouterr().err

    rc = sp.main(["--root", str(tmp_path), "promote", "does-not-exist"])
    assert rc == 1
    assert "[FAIL]" in capsys.readouterr().err

    rc = sp.main(["--root", str(tmp_path), "promote", "json-promote"])
    assert rc == 2
    assert "[REFUSED]" in capsys.readouterr().err

    with pytest.raises(SystemExit) as excinfo:
        sp.main(["bogus-command"])
    assert excinfo.value.code == 1


def test_ab_check_and_promote_regression_gate(tmp_path: Path, capsys):
    sp = _load_tool()
    skill_text = (
        "---\nname: helper-skill\ndescription: Helps helper tasks.\n---\n# Helper\n"
    )
    canary = [sys.executable, "-c", "import sys; sys.exit(0)"]
    sp.propose(
        tmp_path,
        slug="helper-skill",
        skill_text=skill_text,
        canary=canary,
        rationale="why",
    )

    rc = sp.main(["--root", str(tmp_path), "--json", "ab-check", "helper-skill"])
    assert rc == 0
    ab = json.loads(capsys.readouterr().out)
    assert ab["passed"] is True
    assert ab["token_delta"] == round(len(skill_text) / 4.0, 1)

    # Inject a negative routing_delta in proposal.json -> promote refuses unless --force
    p_dir = tmp_path / ".solocode" / "skill-proposals" / "helper-skill"
    manifest = json.loads((p_dir / "proposal.json").read_text(encoding="utf-8"))
    manifest["ab_eval"]["routing_delta"] = -0.1
    manifest["ab_eval"]["passed"] = False
    (p_dir / "proposal.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert sp.main(["--root", str(tmp_path), "promote", "helper-skill"]) == 2
    assert "[REFUSED]" in capsys.readouterr().err

    assert sp.main(["--root", str(tmp_path), "promote", "helper-skill", "--force"]) == 0
    capsys.readouterr()
