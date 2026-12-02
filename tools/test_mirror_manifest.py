#!/usr/bin/env python3
"""
Mirror Manifest Tests
=====================

Guards for tools/mirror_manifest.py, the staleness gate behind
`generate_harness.py --if-stale`.

The module's contract, and therefore this file's: a generator DECLARES the files
it owns, and the manifest is exactly those files plus the sources they came from.
Most tests build that declaration by hand, so a failure names the rule it broke
instead of a generator's mood. The last section runs the real generator chain,
because the review rounds that produced this design each found a defect the
hand-built tests could not see.

Every path is a tmp_path (plus NTFS junctions), so no test reads or writes the
real repo.

Usage:
    python -m pytest tools/test_mirror_manifest.py -v
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import generate_harness, mirror_manifest  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(root: Path, owned: set[Path]) -> None:
    """Write the manifest a generator declaring `owned` would produce."""
    files, _ = mirror_manifest.owned_hashes(root, owned)
    assert mirror_manifest.write(root, files) == 0


def _make_junction(link: Path, target: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows directory junctions require win32")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"mklink /J failed: {proc.stderr or proc.stdout}")


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True)


# --- record / read ---------------------------------------------------------


def test_write_then_read_round_trips_with_sorted_keys(tmp_path):
    entries = {".opencode/b.json": "b" * 64, ".opencode/a.json": "a" * 64}
    sources = {".kilo/skill/b/SKILL.md": "b" * 64, ".kilo/skill/a/SKILL.md": "a" * 64}

    assert mirror_manifest.write(tmp_path, entries, sources) == 0

    path = tmp_path / ".kilo" / "mirror-manifest.json"
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert not text.endswith("\n\n")
    assert mirror_manifest.read(tmp_path) == entries

    data = json.loads(text)
    assert list(data) == ["schema", "sources", "files"]
    assert data["schema"] == 3
    assert list(data["sources"]) == [".kilo/skill/a/SKILL.md", ".kilo/skill/b/SKILL.md"]
    assert list(data["files"]) == [".opencode/a.json", ".opencode/b.json"]


def test_read_returns_none_for_a_missing_manifest(tmp_path):
    assert mirror_manifest.read(tmp_path) is None
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_MISSING


def test_read_returns_none_for_invalid_json(tmp_path):
    _write(tmp_path / ".kilo" / "mirror-manifest.json", "{not json")
    assert mirror_manifest.read(tmp_path) is None
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_CORRUPT


def test_a_manifest_from_another_schema_is_stale_not_corrupt(tmp_path):
    """`git checkout` restores the same old schema, so refusing would dead-end."""
    _write(
        tmp_path / ".kilo" / "mirror-manifest.json",
        json.dumps({"schema": 2, "sources": {}, "files": {"a": "b"}}),
    )

    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_STALE
    assert mirror_manifest.read(tmp_path) is None
    assert mirror_manifest.staleness(tmp_path, set()) == [
        "manifest schema: .kilo/mirror-manifest.json"
    ]
    assert mirror_manifest.diff(tmp_path, set()) == []


def test_read_rejects_a_boolean_schema(tmp_path):
    """True == 1 in Python, so a bare `true` schema must not pass as schema 1."""
    _write(
        tmp_path / ".kilo" / "mirror-manifest.json",
        json.dumps({"schema": True, "sources": {}, "files": {}}),
    )
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_CORRUPT


def test_read_returns_none_when_files_is_not_a_mapping(tmp_path):
    _write(
        tmp_path / ".kilo" / "mirror-manifest.json",
        json.dumps({"schema": 3, "sources": {}, "files": []}),
    )
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_CORRUPT


# --- sources ---------------------------------------------------------------


def test_collect_sources_hashes_only_the_tracked_subtrees(tmp_path):
    _write(tmp_path / ".kilo" / "skill" / "a" / "SKILL.md", "a\n")
    _write(tmp_path / ".kilo" / "memory" / "MEMORY.md", "m\n")
    _write(tmp_path / ".kilo" / "state" / "x.json", "{}")

    assert mirror_manifest.collect_sources(tmp_path) == {
        ".kilo/skill/a/SKILL.md": _sha("a\n")
    }


def test_collect_sources_does_not_follow_a_junction(tmp_path):
    """Hashing through a junction records content from outside the repository."""
    outside = tmp_path / "outside"
    _write(outside / "secret.txt", "s\n")
    (tmp_path / ".kilo" / "skill" / "a").mkdir(parents=True)
    _make_junction(tmp_path / ".kilo" / "skill" / "junc", outside)

    sources = mirror_manifest.collect_sources(tmp_path)

    assert not any("junc" in rel for rel in sources), sources


# --- declared files and strays ---------------------------------------------


def test_owned_hashes_reports_the_declared_files_that_exist(tmp_path):
    _write(tmp_path / ".opencode" / "skills" / "a" / "SKILL.md", "a\n")
    owned = {
        tmp_path / ".opencode" / "skills" / "a" / "SKILL.md",
        tmp_path / ".opencode" / "skills" / "gone" / "SKILL.md",
    }

    digests, blocked = mirror_manifest.owned_hashes(tmp_path, owned)

    assert digests == {".opencode/skills/a/SKILL.md": _sha("a\n")}
    assert blocked == []


def test_owned_hashes_reports_a_junction_as_blocked(tmp_path):
    outside = tmp_path / "outside"
    _write(outside / "s.txt", "s\n")
    link = tmp_path / ".opencode" / "skills" / "junc"
    link.parent.mkdir(parents=True, exist_ok=True)
    _make_junction(link, outside)

    digests, blocked = mirror_manifest.owned_hashes(tmp_path, {link / "s.txt"})

    assert digests == {}
    assert blocked == [".opencode/skills/junc"]


def test_strays_lists_a_file_nothing_declared(tmp_path):
    _write(tmp_path / ".opencode" / "skills" / "ghost.txt", "x\n")

    assert mirror_manifest.strays(tmp_path, set()) == [".opencode/skills/ghost.txt"]


def test_a_file_at_an_engine_root_is_not_a_mirror_file(tmp_path):
    """`.opencode/plugins/` is hand-written, so a whole-tree scan is wrong.

    Strays are only looked for under the directories a generator writes into.
    Scanning all of `.opencode/` made the hand-written harness plugin look like an
    intruder.
    """
    _write(tmp_path / ".opencode" / "plugins" / "harness" / "index.js", "// p\n")

    assert mirror_manifest.strays(tmp_path, set()) == []


def test_a_handoff_plan_is_not_mirror_damage(tmp_path):
    """.gemini/antigravity/handoff/ is a working directory, not generated content.

    It was recorded because the first cut scanned all of .gemini/, so the next
    Gemini delegation made every wrapper start report "unexpected:" and exit 1.
    """
    owned = {tmp_path / ".gemini" / "antigravity" / "skills" / "a" / "SKILL.md"}
    _write(tmp_path / ".gemini" / "antigravity" / "skills" / "a" / "SKILL.md", "a\n")
    _record(tmp_path, owned)

    _write(
        tmp_path / ".gemini" / "antigravity" / "handoff" / "inbox" / "plan.md", "# p\n"
    )

    assert mirror_manifest.staleness(tmp_path, owned) == []


def test_a_junction_under_a_mirror_is_unexpected_and_not_walked(tmp_path):
    """A junction is an intruder under a mirror, never a subtree to hash."""
    outside = tmp_path / "outside"
    _write(outside / "secret.txt", "secret\n")
    junction = tmp_path / ".opencode" / "skills" / "junc"
    junction.parent.mkdir(parents=True, exist_ok=True)
    _make_junction(junction, outside)

    owned = {tmp_path / ".opencode" / "skills" / "a" / "SKILL.md"}
    _write(tmp_path / ".opencode" / "skills" / "a" / "SKILL.md", "a\n")
    _record(tmp_path, owned)

    assert mirror_manifest.strays(tmp_path, {".opencode/skills/a/SKILL.md"}) == [
        ".opencode/skills/junc"
    ]
    assert mirror_manifest.diff(tmp_path, owned) == [
        "unexpected: .opencode/skills/junc"
    ]


def test_a_junction_at_a_mirror_root_is_not_walked(tmp_path):
    outside = tmp_path / "outside"
    _write(outside / "secret.txt", "s\n")
    (tmp_path / ".opencode").mkdir()
    _make_junction(tmp_path / ".opencode" / "skills", outside)

    assert mirror_manifest.strays(tmp_path, set()) == [".opencode/skills"]
    assert mirror_manifest.staleness(tmp_path, set()) == [
        "manifest missing"
    ] or "unexpected: .opencode/skills" in mirror_manifest.staleness(tmp_path, set())


def test_a_plain_file_at_a_mirror_root_is_unexpected(tmp_path):
    """A mirror root that is a file is not generated content, but not nothing."""
    _write(tmp_path / ".kilo" / "skill" / "a" / "SKILL.md", "a\n")
    mirror_manifest.write(tmp_path, {})
    (tmp_path / ".opencode" / "skills").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".opencode" / "skills").write_text("not a dir\n", encoding="utf-8")

    assert "unexpected: .opencode/skills" in mirror_manifest.staleness(tmp_path, set())


# --- staleness / diff ------------------------------------------------------


def test_diff_reports_missing_changed_and_unexpected(tmp_path):
    owned = {
        tmp_path / ".opencode" / "skills" / "a" / "SKILL.md",
        tmp_path / ".opencode" / "skills" / "b" / "SKILL.md",
    }
    _write(tmp_path / ".opencode" / "skills" / "a" / "SKILL.md", "a\n")
    _write(tmp_path / ".opencode" / "skills" / "b" / "SKILL.md", "b\n")
    _record(tmp_path, owned)

    (tmp_path / ".opencode" / "skills" / "a" / "SKILL.md").unlink()
    _write(tmp_path / ".opencode" / "skills" / "b" / "SKILL.md", "changed\n")
    _write(tmp_path / ".opencode" / "skills" / "ghost.txt", "g\n")

    assert mirror_manifest.diff(tmp_path, owned) == [
        "changed: .opencode/skills/b/SKILL.md",
        "missing: .opencode/skills/a/SKILL.md",
        "unexpected: .opencode/skills/ghost.txt",
    ]


def test_diff_without_a_manifest_is_not_a_diff(tmp_path):
    assert mirror_manifest.diff(tmp_path, set()) == ["manifest missing"]


def test_diff_reports_a_corrupt_manifest(tmp_path):
    """A manifest nobody can parse must answer "not trustworthy", not "clean"."""
    _write(tmp_path / ".kilo" / "mirror-manifest.json", '{"schema": 3}')

    expected = ["manifest corrupt: .kilo/mirror-manifest.json"]
    assert mirror_manifest.staleness(tmp_path, set()) == expected
    assert mirror_manifest.diff(tmp_path, set()) == expected


def test_a_source_edit_is_not_damage(tmp_path):
    """Editing a skill and regenerating is the normal path: silent and 0."""
    owned = {tmp_path / ".agents" / "skills" / "demo" / "SKILL.md"}
    _write(tmp_path / ".kilo" / "skill" / "demo" / "SKILL.md", "v1\n")
    _write(tmp_path / ".agents" / "skills" / "demo" / "SKILL.md", "v1\n")
    _record(tmp_path, owned)

    _write(tmp_path / ".kilo" / "skill" / "demo" / "SKILL.md", "v2\n")

    assert mirror_manifest.staleness(tmp_path, owned) == [
        "source changed: .kilo/skill/demo/SKILL.md"
    ]
    assert mirror_manifest.diff(tmp_path, owned) == []


def test_damage_is_reported_even_when_a_source_also_moved(tmp_path):
    """An unrelated source edit is not an excuse for a deleted mirror file."""
    owned = {tmp_path / ".opencode" / "skills" / "a" / "SKILL.md"}
    _write(tmp_path / ".opencode" / "skills" / "a" / "SKILL.md", "a\n")
    _record(tmp_path, owned)

    (tmp_path / ".opencode" / "skills" / "a" / "SKILL.md").unlink()
    _write(tmp_path / ".kilo" / "skill" / "b" / "SKILL.md", "v2\n")

    lines = mirror_manifest.staleness(tmp_path, owned)
    assert "missing: .opencode/skills/a/SKILL.md" in lines
    assert "source changed: .kilo/skill/b/SKILL.md" in lines
    assert mirror_manifest.diff(tmp_path, owned) == [
        "missing: .opencode/skills/a/SKILL.md"
    ]


# --- ensure ----------------------------------------------------------------


def test_ensure_always_runs_the_generator_and_stays_silent_when_clean(tmp_path, capsys):
    """The owned set is what the generator declares, so it has to be asked."""
    path = tmp_path / ".opencode" / "skills" / "a" / "SKILL.md"
    _write(path, "a\n")
    owned = {path}
    _record(tmp_path, owned)
    calls = []

    def regenerate() -> int:
        calls.append(1)
        owned.add(path)
        return 0

    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 0
    assert calls == [1]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_ensure_reports_and_repairs_a_missing_file(tmp_path, capsys):
    path = tmp_path / ".agents" / "skills" / "a" / "SKILL.md"
    _write(path, "a\n")
    owned = {path}
    _record(tmp_path, owned)
    path.unlink()

    def regenerate() -> int:
        owned.add(path)
        _write(path, "a\n")
        return 0

    # 1, not 0: a repaired file is still a file that went missing, and silence on
    # the run that found it is how a real incident leaves no trace behind.
    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 1
    err = capsys.readouterr().err
    assert "missing: .agents/skills/a/SKILL.md" in err
    assert "still" not in err
    assert mirror_manifest.diff(tmp_path, owned) == []

    # The second call is quiet because the tree now matches.
    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 0


def test_ensure_reports_and_repairs_a_changed_file(tmp_path, capsys):
    path = tmp_path / ".agents" / "skills" / "a" / "SKILL.md"
    _write(path, "good\n")
    owned = {path}
    _record(tmp_path, owned)
    _write(path, "CORRUPT\n")

    def regenerate() -> int:
        owned.add(path)
        _write(path, "good\n")
        return 0

    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 1
    assert "changed: .agents/skills/a/SKILL.md" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "good\n"
    assert mirror_manifest.read(tmp_path) == {
        ".agents/skills/a/SKILL.md": _sha("good\n")
    }
    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 0


def test_a_pruned_source_drops_its_entry_without_a_warning(tmp_path, capsys):
    """The generator no longer declares the path, so the entry is the stale part.

    Keeping it (the old rule) made a legitimate source deletion fail every later
    run with "missing:" and no way to clear it.
    """
    path = tmp_path / ".opencode" / "skills" / "a" / "SKILL.md"
    _write(path, "a\n")
    owned = {path}
    _record(tmp_path, owned)
    path.unlink()

    def regenerate() -> int:
        return 0

    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 0
    assert capsys.readouterr().err == ""
    assert mirror_manifest.read(tmp_path) == {}


def test_a_declared_file_the_generator_cannot_produce_stays_missing(tmp_path, capsys):
    """The backstop: declared, never written, reported on every run."""
    _write(tmp_path / ".kilo" / "skill" / "a" / "SKILL.md", "a\n")
    mirror_manifest.write(tmp_path, {})
    path = tmp_path / ".gemini" / "antigravity" / "skills" / "a" / "SKILL.md"
    owned: set[Path] = set()

    def regenerate() -> int:
        owned.add(path)
        return 0

    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 1
    err = capsys.readouterr().err
    assert "missing: .gemini/antigravity/skills/a/SKILL.md" in err
    assert "still missing: .gemini/antigravity/skills/a/SKILL.md" in err
    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 1


def test_ensure_reports_a_stray_and_never_records_it(tmp_path, capsys):
    _write(tmp_path / ".opencode" / "skills" / "ghost.txt", "x\n")
    owned: set[Path] = set()

    def regenerate() -> int:
        return 0

    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 1
    assert "unexpected: .opencode/skills/ghost.txt" in capsys.readouterr().err
    assert mirror_manifest.read(tmp_path) == {}
    assert mirror_manifest.diff(tmp_path, owned) == [
        "unexpected: .opencode/skills/ghost.txt"
    ]


def test_ensure_returns_the_regenerate_code_and_writes_no_manifest(tmp_path, capsys):
    calls = []

    def regenerate() -> int:
        calls.append(1)
        return 3

    assert mirror_manifest.ensure(tmp_path, regenerate, set()) == 3
    assert len(calls) == 1
    captured = capsys.readouterr()
    assert "incomplete" in captured.err
    assert captured.out == ""
    assert not (tmp_path / ".kilo" / "mirror-manifest.json").exists()


def test_ensure_without_a_manifest_records_the_declared_files(tmp_path, capsys):
    """No manifest means no older truth to contradict: the run is the baseline."""
    path = tmp_path / ".agents" / "skills" / "a" / "SKILL.md"
    _write(path, "a\n")
    owned: set[Path] = set()

    def regenerate() -> int:
        owned.add(path)
        return 0

    # 1, not 0: whoever asked for this run has to know the manifest was just
    # created from whatever the tree happened to hold.
    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 1
    assert mirror_manifest.read(tmp_path) == {".agents/skills/a/SKILL.md": _sha("a\n")}
    assert mirror_manifest.staleness(tmp_path, owned) == []
    err = capsys.readouterr().err
    assert "created one from the regenerated tree" in err
    assert len(err.splitlines()) == 1

    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 0


def test_a_corrupt_manifest_is_refused_not_replaced(tmp_path, capsys):
    """Replacing it records whatever is on disk, including the damage."""
    _write(tmp_path / ".opencode" / "skills" / "stray.txt", "x\n")
    _write(tmp_path / ".kilo" / "mirror-manifest.json", '{"schema": 3, "files": []}')
    calls = []

    def regenerate() -> int:
        calls.append(1)
        return 0

    assert mirror_manifest.ensure(tmp_path, regenerate, set()) == 1
    assert calls == [], "a corrupt manifest must not trigger a recording run"
    assert "cannot be read" in capsys.readouterr().err


def test_a_tracked_manifest_that_is_missing_is_refused(tmp_path, capsys):
    """A tracked manifest cannot be absent: it was deleted, not never built."""
    if shutil.which("git") is None:
        pytest.skip("git not available")

    _write(tmp_path / ".kilo" / "mirror-manifest.json", "{}\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".kilo/mirror-manifest.json")
    (tmp_path / ".kilo" / "mirror-manifest.json").unlink()

    assert mirror_manifest.ensure(tmp_path, lambda: 0, set()) == 1
    assert "tracked by git but missing" in capsys.readouterr().err
    assert mirror_manifest.read(tmp_path) is None


def test_a_manifest_removed_from_the_index_but_in_head_is_refused(tmp_path, capsys):
    """`git ls-files` sees the index only, so a staged `git rm` looked untracked.

    The manifest was committed, then deleted with `git rm`: HEAD still holds it,
    and treating that as a first run records whatever replaced it.
    """
    if shutil.which("git") is None:
        pytest.skip("git not available")

    _write(tmp_path / ".kilo" / "mirror-manifest.json", "{}\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "test")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _git(tmp_path, "rm", "-q", ".kilo/mirror-manifest.json")

    assert not (tmp_path / ".kilo" / "mirror-manifest.json").exists()
    assert mirror_manifest.ensure(tmp_path, lambda: 0, set()) == 1
    assert "tracked by git but missing" in capsys.readouterr().err


# --- record_after_generation (the normal-run path) --------------------------


def test_a_new_declared_file_enters_the_record(tmp_path):
    """A file this run produced is trusted; the old cut only kept known keys."""
    mirror_manifest.write(tmp_path, {})
    path = tmp_path / ".opencode" / "skills" / "b" / "SKILL.md"
    _write(path, "b\n")

    assert generate_harness.record_after_generation(tmp_path, {path}) == 0
    assert mirror_manifest.read(tmp_path) == {
        ".opencode/skills/b/SKILL.md": _sha("b\n")
    }


def test_the_recorder_creates_a_first_manifest_and_says_so(tmp_path, capsys):
    """A clone that never built one is a genuine first run, not damage.

    It still returns 1: whoever asked for the run has to know the baseline was
    just created from whatever the tree happened to hold.
    """
    path = tmp_path / ".agents" / "skills" / "a" / "SKILL.md"
    _write(path, "a\n")

    assert generate_harness.record_after_generation(tmp_path, {path}) == 1

    err = capsys.readouterr().err
    assert "created one from the regenerated tree" in err
    assert mirror_manifest.read(tmp_path) == {".agents/skills/a/SKILL.md": _sha("a\n")}


def test_the_recorder_returns_the_write_failure_code(tmp_path, monkeypatch):
    """A read-only checkout must not take the wrapper that called it down.

    `_load_mirror_manifest` imports the module by bare name, so patching
    `mirror_manifest.write` here would patch a second copy of it -- the same file
    under two module objects. Stub the loader instead and patch the one it gives
    the recorder.
    """
    monkeypatch.setattr(
        generate_harness, "_load_mirror_manifest", lambda: mirror_manifest
    )
    monkeypatch.setattr(mirror_manifest, "write", lambda *args, **kwargs: 1)

    assert generate_harness.record_after_generation(tmp_path, set()) == 1


def test_the_recorder_reports_a_stray_and_keeps_it_out_of_the_record(tmp_path, capsys):
    mirror_manifest.write(tmp_path, {})
    _write(tmp_path / ".opencode" / "skills" / "ghost.txt", "not generated\n")

    assert generate_harness.record_after_generation(tmp_path, set()) == 1
    assert "unexpected: .opencode/skills/ghost.txt" in capsys.readouterr().err
    assert mirror_manifest.read(tmp_path) == {}


def test_the_recorder_refuses_a_corrupt_manifest(tmp_path, capsys):
    """A normal run must not write over a manifest it could not read."""
    _write(tmp_path / ".kilo" / "mirror-manifest.json", "{not json")

    assert generate_harness.record_after_generation(tmp_path, set()) == 1
    assert "cannot be read" in capsys.readouterr().err
    assert (tmp_path / ".kilo" / "mirror-manifest.json").read_text(
        encoding="utf-8"
    ) == "{not json"


def test_the_recorder_refuses_a_tracked_manifest_that_is_missing(tmp_path, capsys):
    """Same rule as ensure(): a tracked manifest was deleted, not never built."""
    if shutil.which("git") is None:
        pytest.skip("git not available")

    _write(tmp_path / ".kilo" / "mirror-manifest.json", "{}\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".kilo/mirror-manifest.json")
    (tmp_path / ".kilo" / "mirror-manifest.json").unlink()

    assert generate_harness.record_after_generation(tmp_path, set()) == 1
    assert "tracked by git but missing" in capsys.readouterr().err


def test_the_recorder_upgrades_an_older_schema(tmp_path, capsys):
    _write(
        tmp_path / ".kilo" / "mirror-manifest.json",
        json.dumps({"schema": 1, "sources": {}, "files": {"a": "b"}}),
    )

    assert generate_harness.record_after_generation(tmp_path, set()) == 1
    assert "another schema" in capsys.readouterr().err
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_OK
    assert mirror_manifest.read(tmp_path) == {}
    assert generate_harness.record_after_generation(tmp_path, set()) == 0


# --- fail-closed branches ---------------------------------------------------


def test_read_returns_none_when_the_manifest_is_not_an_object(tmp_path):
    _write(tmp_path / ".kilo" / "mirror-manifest.json", "[1, 2]")
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_CORRUPT


def test_read_returns_none_when_a_digest_is_not_a_string(tmp_path):
    _write(
        tmp_path / ".kilo" / "mirror-manifest.json",
        json.dumps({"schema": 3, "sources": {}, "files": {"a": 1}}),
    )
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_CORRUPT


def test_a_declared_path_outside_the_root_is_never_recorded(tmp_path):
    """A declaration from another tree is not this tree's to vouch for.

    It is reported as blocked rather than dropped, so a generator that declares
    the wrong tree is visible instead of silently smaller than it claims.
    """
    _write(tmp_path / ".opencode" / "skills" / "a" / "SKILL.md", "a\n")
    outside = tmp_path.parent / "elsewhere" / "SKILL.md"
    owned = {tmp_path / ".opencode" / "skills" / "a" / "SKILL.md", outside}

    digests, blocked = mirror_manifest.owned_hashes(tmp_path, owned)

    assert digests == {".opencode/skills/a/SKILL.md": _sha("a\n")}
    assert blocked == [outside.as_posix()]


def test_a_mirror_root_that_is_a_plain_file_blocks_its_children(tmp_path):
    """Nothing below a file can be read, so nothing below it may be vouched for."""
    _write(tmp_path / ".opencode" / "skills", "not a dir\n")
    path = tmp_path / ".opencode" / "skills" / "a" / "SKILL.md"

    digests, blocked = mirror_manifest.owned_hashes(tmp_path, {path})

    assert digests == {}
    assert blocked == [".opencode/skills"]


def test_an_unwritable_manifest_returns_1_and_does_not_raise(
    tmp_path, monkeypatch, capsys
):
    """A read-only checkout must not take the wrapper that called this down."""
    target = tmp_path / ".kilo" / "mirror-manifest.json"
    _write(target, "{}\n")
    real_replace = mirror_manifest.os.replace

    def boom(src, dst):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(mirror_manifest.os, "replace", boom)

    assert mirror_manifest.write(tmp_path, {}) == 1
    assert "could not write" in capsys.readouterr().err
    # The temp file this run created must not survive the failure.
    assert [p.name for p in target.parent.iterdir()] == ["mirror-manifest.json"]
    assert mirror_manifest.os.replace is boom
    monkeypatch.setattr(mirror_manifest.os, "replace", real_replace)


def test_ensure_reports_a_stale_schema_and_rebuilds_it(tmp_path, capsys):
    _write(
        tmp_path / ".kilo" / "mirror-manifest.json",
        json.dumps({"schema": 1, "sources": {}, "files": {}}),
    )
    path = tmp_path / ".agents" / "skills" / "a" / "SKILL.md"
    _write(path, "a\n")
    owned: set[Path] = set()

    def regenerate() -> int:
        owned.add(path)
        return 0

    assert mirror_manifest.ensure(tmp_path, regenerate, owned) == 1
    err = capsys.readouterr().err
    assert "uses another schema" in err
    assert "manifest schema" not in err.split("uses another schema")[0]
    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_OK


def test_ensure_returns_the_write_failure_code(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror_manifest, "write", lambda *args, **kwargs: 1)

    assert mirror_manifest.ensure(tmp_path, lambda: 0, set()) == 1


def test_a_blocked_prefix_reports_one_line_for_the_subtree(tmp_path):
    """One junction on the way blocks the whole subtree, not just its own line.

    The junction itself is an intruder under a mirror directory, so it is named
    once as unexpected; the two files behind it must not each become a
    "missing:" for a generator that cannot be blamed for not writing them.
    """
    outside = tmp_path / "outside"
    _write(outside / "a.txt", "a\n")
    _write(outside / "b.txt", "b\n")
    link = tmp_path / ".opencode" / "skills" / "junc"
    link.parent.mkdir(parents=True, exist_ok=True)
    _make_junction(link, outside)
    owned = {link / "a.txt", link / "b.txt"}

    lines = mirror_manifest._diagnose(tmp_path, owned, {})

    assert lines == ["unexpected: .opencode/skills/junc"]


def test_an_undeclarable_path_is_left_out_of_the_relative_set(tmp_path):
    """_owned_rels() is asked for root-relative names only; a foreign path has none."""
    inside = tmp_path / ".opencode" / "skills" / "a" / "SKILL.md"
    outside = tmp_path.parent / "elsewhere" / "SKILL.md"

    assert mirror_manifest._owned_rels(tmp_path, {inside, outside}) == {
        ".opencode/skills/a/SKILL.md"
    }


def test_read_returns_none_when_the_manifest_cannot_be_decoded(tmp_path):
    """A UTF-16 or binary blob is present but unreadable: corrupt, not missing."""
    target = tmp_path / ".kilo" / "mirror-manifest.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\x00{")

    assert mirror_manifest.manifest_state(tmp_path) == mirror_manifest.STATE_CORRUPT


def test_manifest_is_not_tracked_when_git_is_unavailable(tmp_path, monkeypatch):
    """A machine without git must not turn a first run into a refusal."""

    def no_git(*args, **kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(mirror_manifest.subprocess, "run", no_git)

    assert mirror_manifest._manifest_is_tracked(tmp_path) is False


def test_a_reparse_file_under_a_mirror_is_reported_not_walked(tmp_path, monkeypatch):
    """A reparse point is an intruder wherever it sits, not content to hash.

    Patching is_reparse_point instead of creating a real symlink: on win32 that
    needs developer mode or elevation, so the test would skip on the machine it
    was written for.
    """
    _write(tmp_path / ".opencode" / "skills" / "real.md", "real\n")
    link = tmp_path / ".opencode" / "skills" / "link.md"
    _write(link, "placeholder\n")
    monkeypatch.setattr(
        mirror_manifest.workspace_snapshot,
        "is_reparse_point",
        lambda path: Path(path).name == "link.md",
    )

    found, blocked = mirror_manifest._walk_files(link.parent)

    assert found == [tmp_path / ".opencode" / "skills" / "real.md"]
    assert blocked == [link]


def test_the_module_imports_when_the_package_form_is_unavailable(monkeypatch):
    """tools/ is not importable when this runs as a script from inside tools/.

    `from tools import workspace_snapshot` then raises, and the bare-name
    fallback is what keeps the module usable -- a path a normal `python -m
    pytest` run never takes, so it is pinned by loading the module a second time
    under a name that is not `tools.*`.

    The load goes through importlib rather than compiling a source string: the
    repository's own security gate rejects that pattern anywhere, tests
    included, and it is right to.
    """
    import builtins
    import importlib.util

    real_import = builtins.__import__

    def no_package_form(name, *args, **kwargs):
        if name == "tools":
            raise ImportError("no package here")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_package_form)

    path = ROOT / "tools" / "mirror_manifest.py"
    spec = importlib.util.spec_from_file_location("mirror_manifest_probe", path)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)

    assert probe.workspace_snapshot.__name__ == "workspace_snapshot"
    assert probe.SCHEMA == mirror_manifest.SCHEMA


# --- deletions and junctions in the generators (round-5 findings) -----------


def _full_tree(tmp_path: Path) -> Path:
    """A tree with every mirror directory present, so a deletion can be tested."""
    _write(
        tmp_path / ".kilo" / "skill" / "demo" / "SKILL.md", "---\nname: demo\n---\nv1\n"
    )
    _write(
        tmp_path / ".kilo" / "skill" / "keep" / "SKILL.md", "---\nname: keep\n---\nv1\n"
    )
    _write(tmp_path / ".kilo" / "agents" / "a1.md", "---\ndescription: a1\n---\nbody\n")
    _write(tmp_path / ".kilo" / "command" / "c1.md", "# c1\n")
    _write(tmp_path / ".kilo" / "instruction" / "i1.md", "> rule\n# I1\n")
    for sub in ("agents", "instruction", "skills"):
        (tmp_path / ".gemini" / "antigravity" / sub).mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_deleting_a_source_prunes_every_mirror_and_clears(tmp_path, capsys):
    """F1: removing a source used to poison every later run with "unexpected:".

    The manifest dropped the entry because nothing declared it, and strays()
    then found the leftover file under a mirror directory -- exit 1, forever,
    with no way to clear it short of deleting the file by hand.
    """
    root = _full_tree(tmp_path)
    owned: set[Path] = set()

    def regenerate() -> int:
        return generate_harness._generate("all", root / ".kilo", set(), root, owned)

    assert mirror_manifest.ensure(root, regenerate, owned) == 1  # first run
    capsys.readouterr()
    assert mirror_manifest.ensure(root, regenerate, owned) == 0  # clean

    (root / ".kilo" / "skill" / "demo").rename(tmp_path / "moved-skill")
    (root / ".kilo" / "agents" / "a1.md").unlink()
    (root / ".kilo" / "command" / "c1.md").unlink()
    (root / ".kilo" / "instruction" / "i1.md").unlink()

    assert mirror_manifest.ensure(root, regenerate, owned) == 0
    capsys.readouterr()

    for gone in (
        ".agents/skills/demo",
        ".gemini/antigravity/skills/demo",
        ".gemini/antigravity/agents/a1.md",
        ".gemini/antigravity/instruction/i1.md",
        ".opencode/agents/a1.md",
        ".opencode/commands/c1.md",
    ):
        assert not (root / gone).exists(), f"{gone} was not pruned"
    # And the run is stable, not just clean once.
    assert mirror_manifest.ensure(root, regenerate, owned) == 0
    assert capsys.readouterr().err == ""


def test_deleting_a_mirror_directory_is_reported_and_rebuilt(tmp_path, capsys):
    """F2: deleting a .gemini mirror dir used to be silent and destructive.

    The sync skipped the absent directory, added nothing to `owned`, so ensure()
    read every recorded entry as pruned and rewrote the manifest without them --
    exit 0, no message, entries gone.
    """
    root = _full_tree(tmp_path)
    owned: set[Path] = set()

    def regenerate() -> int:
        return generate_harness._generate("all", root / ".kilo", set(), root, owned)

    assert mirror_manifest.ensure(root, regenerate, owned) == 1  # first run
    capsys.readouterr()
    assert mirror_manifest.ensure(root, regenerate, owned) == 0

    import shutil

    shutil.rmtree(root / ".gemini" / "antigravity" / "skills")

    assert mirror_manifest.ensure(root, regenerate, owned) == 1
    assert (root / ".gemini" / "antigravity" / "skills" / "demo" / "SKILL.md").is_file()
    assert ".gemini/antigravity/skills/demo/SKILL.md" in (
        mirror_manifest.read(root) or {}
    )


def test_a_junction_in_a_mirror_is_never_written_through(tmp_path, capsys):
    """F3: writing through a junction published files outside the repository."""
    root = _full_tree(tmp_path)
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    owned: set[Path] = set()

    def regenerate() -> int:
        return generate_harness._generate("all", root / ".kilo", set(), root, owned)

    assert mirror_manifest.ensure(root, regenerate, owned) == 1  # first run
    capsys.readouterr()

    import shutil

    link = root / ".agents" / "skills" / "demo"
    shutil.rmtree(link)
    _make_junction(link, outside)

    mirror_manifest.ensure(root, regenerate, owned)

    assert not (outside / "SKILL.md").exists(), "wrote through a junction"
    assert not (outside / "SKILL.md").exists()


# --- the real generator chain ----------------------------------------------


def _real_tree(tmp_path: Path) -> Path:
    """A minimal .kilo/ plus the .gemini skill mirror the generator updates."""
    _write(
        tmp_path / ".kilo" / "skill" / "demo" / "SKILL.md", "---\nname: demo\n---\nv1\n"
    )
    _write(tmp_path / ".kilo" / "instruction" / "i1.md", "> rule\n# I1\n")
    for name in ("agents", "command"):
        (tmp_path / ".kilo" / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / ".gemini" / "antigravity" / "skills").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _real_generator(root: Path, owned: set[Path]):
    def regenerate() -> int:
        return generate_harness._generate("all", root / ".kilo", set(), root, owned)

    return regenerate


def test_ensure_repairs_a_deleted_mirror_with_the_real_generator(tmp_path):
    root = _real_tree(tmp_path)
    owned: set[Path] = set()
    regenerate = _real_generator(root, owned)

    assert regenerate() == 0
    _record(root, owned)
    mirror = root / ".agents" / "skills" / "demo" / "SKILL.md"
    assert mirror.is_file()
    mirror.unlink()

    assert mirror_manifest.ensure(root, regenerate, owned) == 1

    assert mirror.is_file()
    assert mirror_manifest.diff(root, owned) == []


def test_a_new_skill_is_mirrored_and_recorded(tmp_path, capsys):
    """F3: a new .kilo skill used to be permanently "unexpected".

    The generator only updated files the .gemini mirror already had, so the
    manifest could never record the new one and every later run failed.
    """
    root = _real_tree(tmp_path)
    owned: set[Path] = set()
    regenerate = _real_generator(root, owned)
    assert mirror_manifest.ensure(root, regenerate, owned) == 1  # first run
    capsys.readouterr()

    _write(root / ".kilo" / "skill" / "s2" / "SKILL.md", "---\nname: s2\n---\nnew\n")

    assert mirror_manifest.ensure(root, regenerate, owned) == 0

    assert (root / ".gemini" / "antigravity" / "skills" / "s2" / "SKILL.md").is_file()
    assert ".gemini/antigravity/skills/s2/SKILL.md" in (
        mirror_manifest.read(root) or {}
    )
    assert capsys.readouterr().err == ""


def test_a_corrupted_gemini_skill_frontmatter_is_reported_and_repaired(
    tmp_path, capsys
):
    """F1: the frontmatter used to be preserved, so corruption was blessed.

    The mirror is a full copy now, so a corrupted frontmatter is a changed
    digest: reported on the run that finds it, and overwritten by the source.
    """
    root = _real_tree(tmp_path)
    owned: set[Path] = set()
    regenerate = _real_generator(root, owned)
    assert mirror_manifest.ensure(root, regenerate, owned) == 1  # first run
    capsys.readouterr()

    gem = root / ".gemini" / "antigravity" / "skills" / "demo" / "SKILL.md"
    gem.write_text("---\nname: CORRUPT\n---\nv1\n", encoding="utf-8")
    _write(root / ".kilo" / "skill" / "demo" / "SKILL.md", "---\nname: demo\n---\nv2\n")

    assert mirror_manifest.ensure(root, regenerate, owned) == 1

    assert (
        "changed: .gemini/antigravity/skills/demo/SKILL.md" in capsys.readouterr().err
    )
    repaired = gem.read_text(encoding="utf-8")
    assert "CORRUPT" not in repaired
    assert "v2" in repaired


def test_deleting_an_instruction_source_drops_its_skill_entry(tmp_path, capsys):
    """F2: the pruned mirror file used to stay in the record forever."""
    root = _real_tree(tmp_path)
    owned: set[Path] = set()
    regenerate = _real_generator(root, owned)
    assert mirror_manifest.ensure(root, regenerate, owned) == 1  # first run
    capsys.readouterr()

    (root / ".kilo" / "instruction" / "i1.md").unlink()

    assert mirror_manifest.ensure(root, regenerate, owned) == 0

    assert capsys.readouterr().err == ""
    assert not (root / ".opencode" / "skills" / "i1").exists()
    assert ".opencode/skills/i1/SKILL.md" not in (mirror_manifest.read(root) or {})
    assert mirror_manifest.ensure(root, regenerate, owned) == 0


def test_a_new_handoff_plan_does_not_make_the_tree_stale(tmp_path, capsys):
    """F5: a normal Gemini delegation must not turn every wrapper start red."""
    root = _real_tree(tmp_path)
    owned: set[Path] = set()
    regenerate = _real_generator(root, owned)
    assert mirror_manifest.ensure(root, regenerate, owned) == 1  # first run
    capsys.readouterr()

    _write(root / ".gemini" / "antigravity" / "handoff" / "inbox" / "plan.md", "# p\n")

    assert mirror_manifest.ensure(root, regenerate, owned) == 0
    assert capsys.readouterr().err == ""
