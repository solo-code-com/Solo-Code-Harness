-- tools/shared_state_schema.sql
-- Reference copy of the schema for .solocode/shared-state.db (SQLite, local-only, never committed).
--
-- Source of truth: tools/shared_state.py::SCHEMA_SQL
-- This file is a reference document for understanding the database structure.
--
-- Four legacy tables (meta, features, shared_memory_conventions, shared_memory_gotchas,
-- shared_memory_decisions) are automatically removed when SharedState opens an older database.
--
-- The database file lives at .solocode/shared-state.db and is ignored by git.

CREATE TABLE IF NOT EXISTS session_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp     TEXT NOT NULL,
    engine        TEXT NOT NULL,
    model         TEXT NOT NULL,
    session_id    TEXT,
    summary       TEXT NOT NULL,
    features_touched TEXT,
    files_changed TEXT,
    commits       TEXT,
    verification  TEXT
);
CREATE INDEX IF NOT EXISTS idx_session_log_ts ON session_log(timestamp DESC);

CREATE TABLE IF NOT EXISTS active_locks (
    path        TEXT PRIMARY KEY,
    engine      TEXT NOT NULL,
    model       TEXT NOT NULL,
    session_id  TEXT,
    locked_at   TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    reason      TEXT,
    pid         INTEGER,
    fence_token INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fence_sequence (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    current_token INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS admission_leases (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    lane       TEXT NOT NULL,
    pid        INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_admission_leases_lane ON admission_leases(lane);
