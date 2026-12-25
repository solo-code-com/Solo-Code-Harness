"""Tests for tools/failure_ledger.py"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from tools import failure_ledger
from tools.failure_ledger import (
    _classify_failure_layer,
    _unpaired_summary,
    collect,
    main,
    propose_fix,
    sweep,
)

SHARED_STATE_SCHEMA = """
CREATE TABLE session_log (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp        TEXT NOT NULL,
    engine           TEXT NOT NULL,
    model            TEXT NOT NULL,
    session_id       TEXT,
    summary          TEXT NOT NULL,
    features_touched TEXT,
    files_changed    TEXT,
    commits          TEXT,
    verification     TEXT
)
"""

SESSIONS_SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    start_time TEXT NOT NULL,
    end_time TEXT,
    branch TEXT,
    commit_hash TEXT,
    files_changed INTEGER DEFAULT 0,
    status TEXT DEFAULT 'active',
    metadata TEXT
)
"""


def _seed_repo(root):
    """Write a fixture repo: 3 session_log rows, 2 sessions, 2 usage, 1 governance."""
    solocode = root / ".solocode"
    solocode.mkdir(parents=True)

    conn = sqlite3.connect(solocode / "shared-state.db")
    conn.execute(SHARED_STATE_SCHEMA)
    conn.executemany(
        "INSERT INTO session_log (timestamp, engine, model, session_id, summary,"
        " features_touched, files_changed, commits, verification)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "2026-10-01T10:00:00+00:00",
                "kilo",
                "kilo/model-a",
                "s1",
                "clean run",
                "[]",
                "[]",
                "[]",
                "{}",
            ),
            (
                "2026-10-01T11:00:00+00:00",
                "opencode",
                "opencode/model-b",
                "s2",
                "crashed run",
                "[]",
                "[]",
                "[]",
                "{}",
            ),
            (
                "2026-10-01T12:00:00+00:00",
                "codex",
                "codex/model-c",
                "s3",
                "gate failed",
                "[]",
                "[]",
                "[]",
                json.dumps({"error": "security scan failed"}),
            ),
        ],
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(solocode / "sessions.db")
    conn.execute(SESSIONS_SCHEMA)
    conn.executemany(
        "INSERT INTO sessions (id, start_time, end_time, branch, commit_hash,"
        " files_changed, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "s1",
                "2026-10-01T10:00:00+00:00",
                "2026-10-01T10:10:00+00:00",
                "main",
                "abc1234",
                3,
                "completed",
            ),
            (
                "s2",
                "2026-10-01T11:00:00+00:00",
                "2026-10-01T11:05:00+00:00",
                "fix/x",
                "def5678",
                1,
                "failed",
            ),
        ],
    )
    conn.commit()
    conn.close()

    (solocode / "opencode-usage.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-10-01T11:00:05+00:00",
                        "model": "opencode/model-b",
                        "elapsed_s": 5.0,
                        "usage": None,
                        "cost": None,
                        "error": "provider timeout",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-10-01T12:05:00+00:00",
                        "model": "opencode/model-b",
                        "elapsed_s": 9.0,
                        "usage": {"total_tokens": 1200},
                        "cost": 0.002,
                        "error": None,
                    }
                ),
                "not json at all",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    logs = root / ".kilo" / "logs"
    logs.mkdir(parents=True)
    (logs / "governance-events.jsonl").write_text(
        json.dumps(
            {
                "eventType": "approval_requested",
                "payload": {"severity": "high"},
                "timestamp": "2026-10-01T13:00:00.000Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return root


def test_report_counts(tmp_path):
    root = _seed_repo(tmp_path)
    report = collect(root)

    assert report["sessions"]["total"] == 3
    assert report["sessions"]["session_records"] == 2
    assert report["sessions"]["by_engine"] == {"kilo": 1, "opencode": 1, "codex": 1}
    assert report["sessions"]["by_status"] == {"completed": 1, "failed": 1}
    assert report["sessions"]["duration"]["count"] == 2
    assert report["sessions"]["duration"]["median_s"] == 450.0
    assert report["sessions"]["duration"]["max_s"] == 600.0


def test_report_sessions_latest_tracks_newest_session_log_row(tmp_path):
    root = _seed_repo(tmp_path)
    report = collect(root)

    assert report["sessions"]["latest"] == "2026-10-01T12:00:00+00:00"


def test_failures_name_the_right_worker(tmp_path):
    root = _seed_repo(tmp_path)
    report = collect(root)

    failures = report["failures"]
    assert failures["total"] == 4
    assert failures["by_worker"] == {
        "sessions": 1,
        "codex": 1,
        "opencode": 1,
        "governance": 1,
    }
    assert failures["by_model"]["opencode/model-b"] == 1

    reasons = {(entry["worker"], entry["reason"]) for entry in failures["recent"]}
    assert ("opencode", "error: provider timeout") in reasons
    assert ("codex", "verification error: security scan failed") in reasons
    assert ("sessions", "status=failed branch=fix/x") in reasons
    assert ("governance", "governance approval_requested (severity=high)") in reasons


def test_cost_and_unmetered_rows(tmp_path):
    root = _seed_repo(tmp_path)
    report = collect(root)

    assert report["cost"]["by_model"] == {"opencode/model-b": 0.002}
    assert report["cost"]["total"] == 0.002
    assert report["cost"]["metered_rows"] == 1
    assert report["cost"]["unmetered_rows"] == 1


def test_malformed_line_is_skipped_not_fatal(tmp_path):
    root = _seed_repo(tmp_path)
    report = collect(root)

    assert any("skipped 1 malformed line" in note for note in report["notes"])
    assert report["failures"]["total"] == 4


def test_collect_writes_nothing(tmp_path):
    root = _seed_repo(tmp_path)
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    db_before = (root / ".solocode" / "shared-state.db").read_bytes()

    collect(root)

    after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    assert after == before
    assert (root / ".solocode" / "shared-state.db").read_bytes() == db_before


def test_empty_directory_returns_empty_report(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()

    report = collect(empty)

    assert report["sessions"]["total"] == 0
    assert report["sessions"]["by_status"] == {}
    assert report["sessions"]["duration"] == {
        "count": 0,
        "median_s": None,
        "max_s": None,
    }
    assert report["failures"]["total"] == 0
    assert report["failures"]["recent"] == []
    assert report["cost"]["total"] == 0
    assert report["notes"]


def test_cli_empty_directory_exits_zero(tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()

    assert main([str(empty)]) == 0
    out = capsys.readouterr().out
    assert "Failures: 0 total" in out
    assert "Notes" in out


def test_cli_json_matches_report(tmp_path, capsys):
    root = _seed_repo(tmp_path)

    assert main([str(root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["failures"]["total"] == 4
    assert payload["sessions"]["total"] == 3


def test_sweep_reads_lock_versions(tmp_path):
    current = tmp_path / "current"
    older = tmp_path / "older"
    for project in (current, older):
        project.mkdir()
    (current / ".harness.lock").write_text(
        '[harness]\nversion = "4.3.1"\n', encoding="utf-8"
    )
    (older / ".harness.lock").write_text(
        '[harness]\nversion = "4.0.0"\n', encoding="utf-8"
    )

    entries, skipped = sweep(tmp_path, "4.3.1")
    projects = {entry["project"]: entry for entry in entries}

    assert projects[str(current)]["version"] == "4.3.1"
    assert projects[str(current)]["matches"] is True
    assert projects[str(older)]["version"] == "4.0.0"
    assert projects[str(older)]["matches"] is False
    assert skipped == 0


def test_workers_section_lists_a_clean_uncosted_worker(tmp_path, capsys):
    """A worker with one clean row and no cost is still reported."""
    root = tmp_path / "repo"
    solocode = root / ".solocode"
    solocode.mkdir(parents=True)
    (solocode / "antigravity-usage.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-10-20T03:53:56+00:00",
                "model": "gemini-3.8-flash-medium",
                "usage": {"total_tokens": 10},
                "cost": None,
                "error": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    report = collect(root)
    assert report["workers"]["antigravity"] == {
        "total": 1,
        "errors": 0,
        "last": "2026-10-20T03:53:56+00:00",
    }
    assert report["failures"]["total"] == 0
    assert report["cost"]["metered_rows"] == 0

    assert main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "Workers: 1 usage file(s)" in out
    assert "antigravity" in out


def test_sweep_skips_worktree_duplicates(tmp_path, capsys):
    """A .kilo/worktrees checkout carries a lock but is the same install."""
    project = tmp_path / "project"
    worktree = project / ".kilo" / "worktrees" / "project"
    worktree.mkdir(parents=True)
    (project / ".harness.lock").write_text(
        '[harness]\nversion = "4.3.1"\n', encoding="utf-8"
    )
    (worktree / ".harness.lock").write_text(
        '[harness]\nversion = "4.3.1"\n', encoding="utf-8"
    )

    projects, skipped = sweep(tmp_path, "4.3.1")

    assert [entry["project"] for entry in projects] == [str(project)]
    assert skipped == 1

    assert main(["--sweep", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "skipped 1 duplicate worktree install(s)" in out


def _write_usage(root, worker, rows):
    """Write one worker usage file with the given JSON rows."""
    solocode = root / ".solocode"
    solocode.mkdir(parents=True, exist_ok=True)
    (solocode / f"{worker}-usage.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )


def test_unpaired_start_with_right_run_id(tmp_path):
    """Two starts and one finish: the unpaired start reports its run_id."""
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": "2026-10-21T02:00:00+00:00",
                "model": "model/a",
                "phase": "start",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:01:00+00:00",
                "model": "model/a",
                "phase": "finish",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:02:00+00:00",
                "model": "model/b",
                "phase": "start",
                "run_id": "run-2",
            },
        ],
    )

    entry = collect(root)["unpaired"]["opencode"]
    assert entry["unpaired_starts"] == 1
    assert entry["unpaired_finishes"] == 0
    assert entry["legacy"] == 0
    assert entry["most_recent_start"]["run_id"] == "run-2"
    assert entry["most_recent_start"]["model"] == "model/b"
    assert entry["most_recent_start"]["timestamp"] == "2026-10-21T02:02:00+00:00"


def test_finish_without_start_reported(tmp_path):
    """A finish row with no matching start counts as an unpaired finish."""
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": "2026-10-21T02:00:00+00:00",
                "model": "model/a",
                "phase": "finish",
                "run_id": "orphan",
            }
        ],
    )

    entry = collect(root)["unpaired"]["opencode"]
    assert entry["unpaired_starts"] == 0
    assert entry["unpaired_finishes"] == 1
    assert entry["most_recent_start"] is None
    assert entry["legacy"] == 0


def test_legacy_rows_never_unpaired(tmp_path):
    """Rows with no phase key count as legacy and are never unpaired."""
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {"ts": "2026-10-20T01:00:00+00:00", "model": "old", "error": "x"},
            {"ts": "2026-10-20T02:00:00+00:00", "model": "old", "error": None},
            {
                "ts": "2026-10-21T02:00:00+00:00",
                "model": "model/a",
                "phase": "start",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:01:00+00:00",
                "model": "model/a",
                "phase": "finish",
                "run_id": "run-1",
            },
        ],
    )

    entry = collect(root)["unpaired"]["opencode"]
    assert entry["legacy"] == 2
    assert entry["unpaired_starts"] == 0
    assert entry["unpaired_finishes"] == 0
    assert entry["most_recent_start"] is None


def test_clean_pairing_lists_file_with_zero_unpaired(tmp_path):
    """A clean pairing reports zero unpaired but still lists the file."""
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": "2026-10-21T02:00:00+00:00",
                "model": "model/a",
                "phase": "start",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:01:00+00:00",
                "model": "model/a",
                "phase": "finish",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:02:00+00:00",
                "model": "model/b",
                "phase": "start",
                "run_id": "run-2",
            },
            {
                "ts": "2026-10-21T02:03:00+00:00",
                "model": "model/b",
                "phase": "finish",
                "run_id": "run-2",
            },
        ],
    )

    report = collect(root)
    assert "opencode" in report["unpaired"]
    entry = report["unpaired"]["opencode"]
    assert entry["unpaired_starts"] == 0
    assert entry["unpaired_finishes"] == 0
    assert entry["legacy"] == 0
    assert entry["most_recent_start"] is None


def test_json_unpaired_matches_report(tmp_path, capsys):
    """The JSON output carries the same unpaired numbers as the human report."""
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": "2026-10-21T02:00:00+00:00",
                "model": "model/a",
                "phase": "start",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:01:00+00:00",
                "model": "model/a",
                "phase": "finish",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:02:00+00:00",
                "model": "model/b",
                "phase": "start",
                "run_id": "run-2",
            },
            {"ts": "2026-10-20T01:00:00+00:00", "model": "old", "error": "x"},
        ],
    )

    assert main([str(root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    entry = payload["unpaired"]["opencode"]
    assert entry["unpaired_starts"] == 1
    assert entry["unpaired_finishes"] == 0
    assert entry["legacy"] == 1
    assert entry["most_recent_start"]["run_id"] == "run-2"

    assert main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "Unpaired: 1 usage file(s)" in out
    assert "run-2" in out
    assert "legacy" in out


def test_crash_after_spawn_leaves_one_unpaired_start(tmp_path):
    """A start row with no finish is the ledger's marker of a lost run."""
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": "2026-10-21T02:00:00+00:00",
                "model": "model/a",
                "phase": "start",
                "run_id": "run-1",
            },
        ],
    )

    entry = collect(root)["unpaired"]["opencode"]
    assert entry["unpaired_starts"] == 1
    assert entry["unpaired_finishes"] == 0
    assert entry["legacy"] == 0
    assert entry["most_recent_start"]["run_id"] == "run-1"


def test_two_starts_one_finish_same_run_id_leaves_one_unpaired(tmp_path):
    """A reused run_id with two starts and one finish hides exactly one lost run."""
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": "2026-10-21T02:00:00+00:00",
                "model": "model/a",
                "phase": "start",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:01:00+00:00",
                "model": "model/a",
                "phase": "start",
                "run_id": "run-1",
            },
            {
                "ts": "2026-10-21T02:02:00+00:00",
                "model": "model/a",
                "phase": "finish",
                "run_id": "run-1",
            },
        ],
    )

    entry = collect(root)["unpaired"]["opencode"]
    assert entry["unpaired_starts"] == 1
    assert entry["unpaired_finishes"] == 0
    assert entry["legacy"] == 0


def test_start_rows_do_not_change_outcome_counts(tmp_path):
    """A start row adds no worker total, error, cost or unmetered row."""
    root = tmp_path / "repo"
    finish = {
        "ts": "2026-10-21T03:00:00+00:00",
        "model": "model/a",
        "phase": "finish",
        "run_id": "run-1",
        "usage": {"total_tokens": 10},
        "cost": 0.002,
        "error": "boom",
    }
    start = {
        "ts": "2026-10-21T02:59:00+00:00",
        "model": "model/a",
        "phase": "start",
        "run_id": "run-1",
    }

    _write_usage(root, "opencode", [finish])
    base = collect(root)

    _write_usage(root, "opencode", [start, finish])
    with_start = collect(root)

    assert base["workers"]["opencode"]["total"] == 1
    assert base["workers"]["opencode"]["errors"] == 1
    assert base["cost"]["metered_rows"] == 1
    assert base["cost"]["unmetered_rows"] == 0
    assert base["failures"]["total"] == 1

    assert with_start["workers"] == base["workers"]
    assert with_start["cost"] == base["cost"]
    assert with_start["failures"]["total"] == base["failures"]["total"]


def test_unpairable_run_ids_count_as_legacy_without_raising():
    """An empty or non-string run_id is legacy; only a non-empty str can pair."""
    rows = [
        {
            "ts": "2026-10-21T04:00:00+00:00",
            "model": "model/ok",
            "phase": "start",
            "run_id": "ok",
        },
        {
            "ts": "2026-10-21T04:01:00+00:00",
            "model": "model/ok",
            "phase": "finish",
            "run_id": "ok",
        },
        {
            "ts": "2026-10-21T04:02:00+00:00",
            "model": "model/empty",
            "phase": "start",
            "run_id": "",
        },
        {
            "ts": "2026-10-21T04:03:00+00:00",
            "model": "model/list",
            "phase": "start",
            "run_id": ["a"],
        },
        {
            "ts": "2026-10-21T04:04:00+00:00",
            "model": "model/int",
            "phase": "start",
            "run_id": 7,
        },
        {
            "ts": "2026-10-21T04:05:00+00:00",
            "model": "model/none",
            "phase": "start",
            "run_id": None,
        },
        {
            "ts": "2026-10-21T04:06:00+00:00",
            "model": "model/upper",
            "phase": "START",
            "run_id": "ok",
        },
    ]

    entry = _unpaired_summary(rows)

    assert entry["unpaired_starts"] == 0
    assert entry["unpaired_finishes"] == 0
    assert entry["legacy"] == 5
    assert entry["most_recent_start"] is None


def _write_fingerprint_lock(project, paths):
    """A minimal lock carrying the real digest of the declared files."""
    from tools.deploy import harness_content_fingerprint

    digest = harness_content_fingerprint(paths, project)
    listed = "".join(f'    "{path}",\n' for path in paths)
    (project / ".harness.lock").write_text(
        '[harness]\nversion = "4.3.1"\n'
        f'content_fingerprint = "{digest}"\n'
        "\n[shared_files]\n"
        "paths = [\n"
        f"{listed}"
        "]\n",
        encoding="utf-8",
    )


def _fingerprint_project(tmp_path):
    project = tmp_path / "project"
    (project / "tools").mkdir(parents=True)
    (project / "tools" / "a.py").write_bytes(b"a = 1\n")
    (project / "tools" / "b.py").write_bytes(b"b = 2\n")
    _write_fingerprint_lock(project, ["tools/a.py", "tools/b.py"])
    return project


def test_sweep_reports_a_matching_fingerprint(tmp_path):
    project = _fingerprint_project(tmp_path)

    entries, _ = sweep(tmp_path, "4.3.1")
    entry = next(e for e in entries if e["project"] == str(project))

    assert entry["content_fingerprint"].startswith("sha256:")
    assert entry["fingerprint_matches"] is True


def test_sweep_reports_a_changed_fingerprint(tmp_path, capsys):
    project = _fingerprint_project(tmp_path)

    (project / "tools" / "b.py").write_bytes(b"b = 3\n")
    entries, _ = sweep(tmp_path, "4.3.1")
    entry = next(e for e in entries if e["project"] == str(project))

    assert entry["fingerprint_matches"] is False
    assert main(["--sweep", str(tmp_path)]) == 0
    assert "fp DIFFERS" in capsys.readouterr().out


def test_sweep_reports_unknown_fingerprint_when_absent(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".harness.lock").write_text(
        '[harness]\nversion = "4.3.1"\n', encoding="utf-8"
    )

    entries, _ = sweep(tmp_path, "4.3.1")

    assert entries[0]["content_fingerprint"] is None
    assert entries[0]["fingerprint_matches"] is None


def _now(hours_ago=0.0):
    """An ISO UTC timestamp relative to now."""
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _timeout_rows(count):
    """``count`` failed rows differing only by timestamp and hex address."""
    return [
        {
            "ts": _now(hours_ago=index / 2),
            "model": "model/a",
            "error": f"timeout at {_now(hours_ago=index / 2)} address 0x{index + 1:x}",
        }
        for index in range(count)
    ]


def test_propose_fix_reports_an_empty_window(tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()

    proposal = propose_fix(empty)
    assert proposal["top_pattern"] is None
    assert proposal["total_failures_in_window"] == 0

    assert main([str(empty), "--propose-fix"]) == 0
    out = capsys.readouterr().out
    assert "window: last 7 day(s)" in out
    assert "no failures to propose a fix for" in out


def test_proposal_reads_every_failure_not_the_capped_ten(tmp_path):
    """The report keeps ten recent failures; the proposal must see all twelve."""
    root = tmp_path / "repo"
    _write_usage(root, "opencode", _timeout_rows(12))

    report = collect(root)
    assert report["failures"]["total"] == 12
    assert len(report["failures"]["recent"]) == 10

    top = propose_fix(root, days=7)["top_pattern"]
    assert top is not None
    assert top["count"] == 12
    assert top["layer"] == "Loop"
    assert len(top["evidence_samples"]) == 5
    assert top["pattern"] == "error: timeout at <time> address 0x..."


def test_days_window_drops_a_failure_older_than_the_window(tmp_path):
    root = tmp_path / "repo"
    rows = _timeout_rows(12)
    rows.append(
        {"ts": _now(hours_ago=30 * 24), "model": "model/b", "error": "worktree lock"}
    )
    _write_usage(root, "opencode", rows)

    assert propose_fix(root, days=7)["total_failures_in_window"] == 12
    assert propose_fix(root, days=0)["total_failures_in_window"] == 13


def test_classification_names_the_layer_and_one_change():
    assert _classify_failure_layer("timeout") == (
        "Loop",
        "Review retry/timeout bounds, circuit-breaker thresholds, "
        "or fallback arm ordering.",
    )
    assert _classify_failure_layer("worktree") == (
        "Graph",
        "Check routing rules, step dependencies, or worktree/idempotency guards.",
    )
    assert _classify_failure_layer("lint rule") == (
        "Harness",
        "Tighten a lint rule, guard hook, contract path check, or project map entry.",
    )


def _snapshot(root):
    """Every path under ``root`` with its size, to prove a run wrote nothing."""
    return sorted(
        (path.relative_to(root).as_posix(), path.stat().st_size)
        for path in root.rglob("*")
    )


def test_cli_propose_fix_json_is_read_only(tmp_path, capsys):
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "model": "model/a",
                "error": "timeout at 0x1",
            }
        ],
    )
    before = _snapshot(root)

    assert main([str(root), "--propose-fix", "--days", "7", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["days"] == 7
    assert payload["top_pattern"]["count"] == 1
    assert _snapshot(root) == before


def test_parse_iso_variants_and_duration_formatting():
    assert failure_ledger._parse_iso(None) is None
    assert failure_ledger._parse_iso("") is None
    assert failure_ledger._parse_iso("not-a-date") is None
    naive = failure_ledger._parse_iso("2026-01-01T10:00:00")
    assert naive is not None and naive.tzinfo is not None

    assert failure_ledger._format_duration(45.7) == "45s"
    assert failure_ledger._format_duration(90) == "1m"
    assert failure_ledger._format_duration(3720) == "1h 2m"
    assert failure_ledger._median([3, 1, 2]) == 2.0


def test_read_table_refuses_unknown_table_and_reports_errors():
    notes: list[str] = []
    conn = sqlite3.connect(":memory:")

    assert (
        failure_ledger._read_table(conn, "secrets", ("id",), label="db", notes=notes)
        == []
    )
    assert "not read by this tool" in notes[-1]

    assert (
        failure_ledger._read_table(conn, "sessions", ("id",), label="db", notes=notes)
        == []
    )
    assert "not found" in notes[-1]

    conn.execute("CREATE TABLE sessions (id TEXT)")
    assert (
        failure_ledger._read_table(
            conn, "sessions", ("id", "missing"), label="db", notes=notes
        )
        == []
    )
    assert "missing column(s) missing" in notes[-1]
    conn.close()

    class _Cursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _FailingConn:
        def __init__(self, *, fail_pragma=False, fail_select=False):
            self.fail_pragma = fail_pragma
            self.fail_select = fail_select

        def execute(self, sql):
            if sql.startswith("PRAGMA"):
                if self.fail_pragma:
                    raise sqlite3.OperationalError("pragma failed")
                return _Cursor([(0, "id", "TEXT", 0, None, 0)])
            if self.fail_select:
                raise sqlite3.OperationalError("select failed")
            return _Cursor([("row",)])

    notes = []
    assert (
        failure_ledger._read_table(
            _FailingConn(fail_pragma=True),
            "sessions",
            ("id",),
            label="db",
            notes=notes,
        )
        == []
    )
    assert "unreadable" in notes[-1]

    notes = []
    assert (
        failure_ledger._read_table(
            _FailingConn(fail_select=True),
            "sessions",
            ("id",),
            label="db",
            notes=notes,
        )
        == []
    )
    assert "unreadable" in notes[-1]

    notes = []
    assert failure_ledger._read_table(
        _FailingConn(), "sessions", ("id",), label="db", notes=notes
    ) == [{"id": "row"}]


def test_read_db_reports_open_failure(tmp_path, monkeypatch):
    path = tmp_path / "shared-state.db"
    path.write_bytes(b"x")

    def boom(_path):
        raise sqlite3.OperationalError("cannot open")

    monkeypatch.setattr(failure_ledger, "_connect_read_only", boom)
    notes: list[str] = []
    assert (
        failure_ledger._read_db(
            path, "session_log", ("timestamp",), label="db", notes=notes
        )
        == []
    )
    assert "cannot open read-only" in notes[-1]


def test_read_jsonl_oserror_and_non_dict_lines(tmp_path):
    class _BadPath:
        name = "bad.jsonl"

        def is_file(self):
            return True

        def read_text(self, **_kwargs):
            raise OSError("denied")

    notes: list[str] = []
    assert failure_ledger._read_jsonl(_BadPath(), label="bad", notes=notes) == []
    assert "unreadable" in notes[-1]

    path = tmp_path / "mixed.jsonl"
    path.write_text('\n[1, 2]\n"text"\n{"ok": 1}\n', encoding="utf-8")
    notes = []
    rows = failure_ledger._read_jsonl(path, label="mixed", notes=notes)
    assert rows == [{"ok": 1}]
    assert any("skipped 2 malformed" in note for note in notes)


def test_usage_failure_reason_ok_false_and_exit(tmp_path):
    from tools import failure_ledger as fl

    assert fl._usage_failure_reason({"ok": False}) == "ok=false"
    assert fl._usage_failure_reason({"exit": 2}) == "exit=2"
    assert fl._usage_failure_reason({"exit": 0}) is None


def test_unpaired_start_with_unparsable_timestamp_is_ignored():
    entry = _unpaired_summary(
        [{"ts": "bad", "model": "m", "phase": "start", "run_id": "r"}]
    )
    assert entry["unpaired_starts"] == 1
    assert entry["most_recent_start"] is None


def test_verification_error_handles_empty_and_bad_json():
    from tools import failure_ledger as fl

    assert fl._verification_error("") is None
    assert fl._verification_error("{not json") is None
    assert fl._verification_error({"error": "boom"}) == "boom"
    assert fl._verification_error({"error": ""}) is None


def test_print_report_branches_with_data(tmp_path, capsys):
    root = _seed_repo(tmp_path)

    assert main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "duration: median" in out
    assert "opencode/model-b: $0.002000" in out

    failure_ledger.print_report(
        {
            "root": str(root),
            "sessions": {
                "total": 0,
                "latest": None,
                "session_records": 0,
                "by_engine": {},
                "by_status": {},
                "duration": {"count": 0, "median_s": None, "max_s": None},
            },
            "failures": {"total": 0, "by_worker": {}, "by_model": {}, "recent": []},
            "cost": {
                "by_model": {},
                "total": 0.0,
                "metered_rows": 0,
                "unmetered_rows": 0,
            },
            "workers": {},
            "unpaired": {},
            "notes": [],
        }
    )
    out = capsys.readouterr().out
    assert "no session has both start_time and end_time" in out
    assert "  - none" in out


def test_propose_fix_days_zero_without_failures_uses_no_failures_note(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    proposal = propose_fix(empty, days=0)
    assert proposal["top_pattern"] is None
    assert "no failures recorded" in proposal["notes"]


def test_print_proposal_human_output(tmp_path, capsys):
    root = tmp_path / "repo"
    _write_usage(
        root,
        "opencode",
        [
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "model": "model/a",
                "error": "timeout at 0x1",
            }
        ],
    )
    assert main([str(root), "--propose-fix"]) == 0
    out = capsys.readouterr().out
    assert "worker: opencode" in out
    assert "evidence:" in out
    assert "timeout at 0x1" in out


def test_lock_version_errors_and_non_harness_lines(tmp_path):
    assert failure_ledger._lock_version(tmp_path) is None

    lock = tmp_path / ".harness.lock"
    lock.write_text(
        '; comment\n[shared]\nversion = "9.9.9"\n[harness]\nnot a pair\n',
        encoding="utf-8",
    )
    assert failure_ledger._lock_version(lock) is None


def test_sweep_handles_unreadable_lock(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    lock = project / ".harness.lock"
    lock.write_text('[harness]\nversion = "4.3.1"\n', encoding="utf-8")

    original = failure_ledger.Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self.name == ".harness.lock":
            raise OSError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(failure_ledger.Path, "read_text", fake_read_text)
    entries, skipped = sweep(tmp_path, "4.3.1")
    assert skipped == 0
    assert len(entries) == 1
    assert entries[0]["version"] is None
    assert entries[0]["content_fingerprint"] is None


def test_print_sweep_verdicts(tmp_path, capsys):
    entries = [
        {
            "project": "a",
            "version": "4.3.1",
            "reference_version": "4.3.1",
            "matches": True,
            "content_fingerprint": "sha256:x",
            "fingerprint_matches": True,
        },
        {
            "project": "b",
            "version": None,
            "reference_version": "4.3.1",
            "matches": None,
            "content_fingerprint": None,
            "fingerprint_matches": None,
        },
    ]
    failure_ledger.print_sweep(entries, tmp_path)
    out = capsys.readouterr().out
    assert "match" in out
    assert "fp match" in out
    assert "unknown" in out

    failure_ledger.print_sweep([], tmp_path)
    assert "no .harness.lock found" in capsys.readouterr().out


def test_cli_sweep_json_and_empty(tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert main(["--sweep", str(empty), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["projects"] == []
    assert payload["skipped_duplicates"] == 0
