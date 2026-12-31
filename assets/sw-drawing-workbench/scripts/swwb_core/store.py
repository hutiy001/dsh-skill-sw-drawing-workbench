"""SQLite persistence and event log for SW Workbench Phase B.

The store is intentionally local, project-scoped, dependency-free, and explicit.
It is not a distributed database and does not make SolidWorks COM transactional.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class WorkbenchStore:
    def __init__(self, db_path):
        self.db_path = os.path.abspath(db_path)
        parent = os.path.dirname(self.db_path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self._initialize()

    def _initialize(self):
        with self.transaction():
            self.connection.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    workspace_root TEXT NOT NULL,
                    active_revision_id TEXT,
                    manifest_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS revisions (
                    revision_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    parent_revision_id TEXT,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('DRAFT','FROZEN','SUPERSEDED')),
                    baseline_fingerprint TEXT NOT NULL,
                    baseline_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    frozen_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_revisions_project
                    ON revisions(project_id, created_at);
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    revision_id TEXT NOT NULL REFERENCES revisions(revision_id),
                    artifact_type TEXT NOT NULL,
                    path TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    producer TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('ACTIVE','STALE','QUARANTINED','DEPRECATED')),
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_revision
                    ON artifacts(project_id, revision_id, status);
                CREATE TABLE IF NOT EXISTS evidence (
                    evidence_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    revision_id TEXT NOT NULL REFERENCES revisions(revision_id),
                    check_id TEXT NOT NULL,
                    subject_artifact_id TEXT,
                    subject_artifact_hash TEXT NOT NULL,
                    baseline_fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('PASS','FAIL','NOT_RUN','BLOCKED','WAIVED','STALE','ERROR')),
                    producer TEXT NOT NULL,
                    method TEXT NOT NULL,
                    tool_version TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    input_refs_json TEXT NOT NULL,
                    input_fingerprints_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    stale_reason TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_evidence_revision
                    ON evidence(project_id, revision_id, status);
                CREATE TABLE IF NOT EXISTS dependency_edges (
                    upstream_id TEXT NOT NULL,
                    downstream_id TEXT NOT NULL,
                    relation TEXT NOT NULL DEFAULT 'depends_on',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(upstream_id, downstream_id),
                    CHECK(upstream_id <> downstream_id)
                );
                CREATE INDEX IF NOT EXISTS idx_dependency_downstream
                    ON dependency_edges(downstream_id);
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    revision_id TEXT,
                    actor TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_project
                    ON events(project_id, occurred_at);
            """)
        evidence_columns = {
            row["name"] for row in self.connection.execute("PRAGMA table_info(evidence)").fetchall()
        }
        if "input_fingerprints_json" not in evidence_columns:
            self.connection.execute(
                "ALTER TABLE evidence ADD COLUMN input_fingerprints_json TEXT NOT NULL DEFAULT '{}'"
            )

    @contextmanager
    def transaction(self):
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
            except Exception:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()

    def close(self):
        with self._lock:
            self.connection.close()

    def emit_event(self, event_id, event_type, project_id, revision_id, actor, payload):
        self.connection.execute(
            "INSERT INTO events(event_id,event_type,project_id,revision_id,actor,payload_json,occurred_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (event_id, event_type, project_id, revision_id, actor, json_dumps(payload), utc_now()),
        )

    def get_row(self, table, key_column, key):
        if table not in {"projects", "revisions", "artifacts", "evidence"}:
            raise ValueError("Unsupported table")
        row = self.connection.execute(
            "SELECT * FROM " + table + " WHERE " + key_column + " = ?", (key,)
        ).fetchone()
        return dict(row) if row else None

    def list_events(self, project_id, limit=100):
        rows = self.connection.execute(
            "SELECT * FROM events WHERE project_id=? ORDER BY occurred_at,event_id LIMIT ?",
            (project_id, int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]
