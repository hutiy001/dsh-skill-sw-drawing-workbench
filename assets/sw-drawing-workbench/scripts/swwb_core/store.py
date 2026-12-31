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

                CREATE TABLE IF NOT EXISTS assets (
                    asset_id TEXT PRIMARY KEY,
                    owner_project_id TEXT REFERENCES projects(project_id),
                    scope TEXT NOT NULL CHECK(scope IN ('LIBRARY','PROJECT')),
                    asset_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    lifecycle_status TEXT NOT NULL CHECK(lifecycle_status IN
                        ('QUARANTINED','UNVERIFIED','VERIFIED','DEPRECATED','RESTRICTED')),
                    provenance_json TEXT NOT NULL,
                    license_ref TEXT,
                    metadata_json TEXT NOT NULL,
                    current_revision_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_assets_search
                    ON assets(lifecycle_status, category, name);
                CREATE INDEX IF NOT EXISTS idx_assets_owner
                    ON assets(owner_project_id, scope);

                CREATE TABLE IF NOT EXISTS library_roots (
                    root_id TEXT PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    label TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
                    scan_mode TEXT NOT NULL DEFAULT 'INCREMENTAL'
                        CHECK(scan_mode IN ('FULL','INCREMENTAL')),
                    last_scan_at TEXT,
                    last_scan_summary_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_library_roots_enabled
                    ON library_roots(enabled, path);

                CREATE TABLE IF NOT EXISTS library_scan_runs (
                    scan_id TEXT PRIMARY KEY,
                    root_id TEXT NOT NULL REFERENCES library_roots(root_id),
                    status TEXT NOT NULL CHECK(status IN ('PREVIEWED','COMPLETED','FAILED')),
                    summary_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_library_scan_runs_root
                    ON library_scan_runs(root_id, created_at);

                CREATE TABLE IF NOT EXISTS online_model_candidates (
                    candidate_id TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL,
                    source_tier TEXT NOT NULL,
                    title TEXT NOT NULL,
                    manufacturer TEXT NOT NULL DEFAULT '',
                    part_number TEXT NOT NULL DEFAULT '',
                    product_url TEXT NOT NULL,
                    cad_download_url TEXT,
                    cad_format TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    dimensions_json TEXT NOT NULL DEFAULT '{}',
                    license_state TEXT NOT NULL DEFAULT 'UNKNOWN'
                        CHECK(license_state IN ('UNKNOWN','REVIEW_REQUIRED','ALLOWED_FOR_LOCAL_CAD','RESTRICTED')),
                    license_summary TEXT NOT NULL DEFAULT '',
                    license_evidence_ref TEXT NOT NULL DEFAULT '',
                    license_reviewer TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    search_query TEXT NOT NULL,
                    review_status TEXT NOT NULL DEFAULT 'PENDING_REVIEW'
                        CHECK(review_status IN ('PENDING_REVIEW','REVIEW_REQUIRED','LICENSE_APPROVED','REJECTED','DOWNLOADED_QUARANTINED')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_online_candidates_review
                    ON online_model_candidates(review_status, source_tier, created_at);
                CREATE INDEX IF NOT EXISTS idx_online_candidates_part
                    ON online_model_candidates(manufacturer, part_number);

                CREATE TABLE IF NOT EXISTS online_model_license_reviews (
                    review_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL REFERENCES online_model_candidates(candidate_id),
                    license_state TEXT NOT NULL CHECK(license_state IN
                        ('REVIEW_REQUIRED','ALLOWED_FOR_LOCAL_CAD','RESTRICTED')),
                    evidence_ref TEXT NOT NULL,
                    reviewer TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_online_license_reviews_candidate
                    ON online_model_license_reviews(candidate_id, created_at);

                CREATE TABLE IF NOT EXISTS online_model_downloads (
                    download_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL REFERENCES online_model_candidates(candidate_id),
                    status TEXT NOT NULL CHECK(status IN ('STAGED_QUARANTINED','REJECTED','REMOVED')),
                    staged_path TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL CHECK(size_bytes > 0),
                    final_url TEXT NOT NULL,
                    format TEXT NOT NULL,
                    license_evidence_ref TEXT NOT NULL,
                    error_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_online_download_candidate
                    ON online_model_downloads(candidate_id, created_at);

                CREATE TABLE IF NOT EXISTS step_geometry_analyses (
                    analysis_id TEXT PRIMARY KEY,
                    download_id TEXT NOT NULL REFERENCES online_model_downloads(download_id),
                    content_hash TEXT NOT NULL,
                    backend_id TEXT NOT NULL,
                    geometry_status TEXT NOT NULL CHECK(geometry_status IN
                        ('GEOMETRY_VALID','GEOMETRY_INVALID')),
                    unit TEXT NOT NULL CHECK(unit = 'MM'),
                    metrics_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_step_geometry_download
                    ON step_geometry_analyses(download_id, created_at);

                CREATE TABLE IF NOT EXISTS asset_revisions (
                    asset_revision_id TEXT PRIMARY KEY,
                    asset_id TEXT NOT NULL REFERENCES assets(asset_id),
                    revision_number INTEGER NOT NULL,
                    parent_asset_revision_id TEXT REFERENCES asset_revisions(asset_revision_id),
                    manifest_json TEXT NOT NULL,
                    content_fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('ACTIVE','SUPERSEDED','STALE','QUARANTINED')),
                    created_at TEXT NOT NULL,
                    UNIQUE(asset_id, revision_number)
                );
                CREATE INDEX IF NOT EXISTS idx_asset_revisions_asset
                    ON asset_revisions(asset_id, revision_number);

                CREATE TABLE IF NOT EXISTS physical_files (
                    file_id TEXT PRIMARY KEY,
                    asset_revision_id TEXT NOT NULL REFERENCES asset_revisions(asset_revision_id),
                    format TEXT NOT NULL,
                    file_role TEXT NOT NULL,
                    path TEXT NOT NULL,
                    content_hash TEXT,
                    size_bytes INTEGER,
                    status TEXT NOT NULL CHECK(status IN
                        ('ACTIVE','MISSING','STALE','QUARANTINED','RESTRICTED')),
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_physical_files_revision
                    ON physical_files(asset_revision_id, status);
                CREATE INDEX IF NOT EXISTS idx_physical_files_hash
                    ON physical_files(content_hash);

                CREATE TABLE IF NOT EXISTS asset_fingerprints (
                    fingerprint_id TEXT PRIMARY KEY,
                    asset_revision_id TEXT NOT NULL REFERENCES asset_revisions(asset_revision_id),
                    fingerprint_type TEXT NOT NULL CHECK(fingerprint_type IN ('GEOMETRY','INTERFACE')),
                    algorithm TEXT NOT NULL,
                    fingerprint_value TEXT NOT NULL,
                    descriptor_json TEXT NOT NULL,
                    units TEXT NOT NULL,
                    coordinate_system TEXT NOT NULL,
                    source TEXT NOT NULL,
                    confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
                    status TEXT NOT NULL CHECK(status IN ('UNVERIFIED','VERIFIED','STALE')),
                    verification_ref TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_asset_fingerprints_value
                    ON asset_fingerprints(fingerprint_type, fingerprint_value);

                CREATE TABLE IF NOT EXISTS asset_dependencies (
                    upstream_revision_id TEXT NOT NULL REFERENCES asset_revisions(asset_revision_id),
                    downstream_revision_id TEXT NOT NULL REFERENCES asset_revisions(asset_revision_id),
                    relation TEXT NOT NULL DEFAULT 'contains',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(upstream_revision_id, downstream_revision_id),
                    CHECK(upstream_revision_id <> downstream_revision_id)
                );
                CREATE INDEX IF NOT EXISTS idx_asset_dependencies_downstream
                    ON asset_dependencies(downstream_revision_id);

                CREATE TABLE IF NOT EXISTS derivations (
                    derivation_id TEXT PRIMARY KEY,
                    parent_asset_revision_id TEXT NOT NULL REFERENCES asset_revisions(asset_revision_id),
                    child_asset_revision_id TEXT NOT NULL REFERENCES asset_revisions(asset_revision_id),
                    operation_plan_json TEXT NOT NULL,
                    dependency_closure_json TEXT NOT NULL,
                    source_hashes_json TEXT NOT NULL,
                    reference_map_json TEXT NOT NULL,
                    rebind_evidence_ref TEXT,
                    validation_refs_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('PLANNED','MAPPED_PENDING_VALIDATION','COMPLETE','STALE','FAILED')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_derivations_parent
                    ON derivations(parent_asset_revision_id);
                CREATE INDEX IF NOT EXISTS idx_derivations_child
                    ON derivations(child_asset_revision_id);

                CREATE TABLE IF NOT EXISTS asset_usage (
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    revision_id TEXT NOT NULL REFERENCES revisions(revision_id),
                    asset_revision_id TEXT NOT NULL REFERENCES asset_revisions(asset_revision_id),
                    usage_role TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(project_id, revision_id, asset_revision_id, usage_role)
                );
                CREATE INDEX IF NOT EXISTS idx_asset_usage_revision
                    ON asset_usage(project_id, revision_id);
            """)
        candidate_columns = {
            row["name"] for row in self.connection.execute(
                "PRAGMA table_info(online_model_candidates)"
            ).fetchall()
        }
        if "license_reviewer" not in candidate_columns:
            self.connection.execute(
                "ALTER TABLE online_model_candidates ADD COLUMN license_reviewer TEXT NOT NULL DEFAULT ''"
            )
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
        if table not in {"projects", "revisions", "artifacts", "evidence", "assets",
                         "asset_revisions", "physical_files", "asset_fingerprints", "derivations",
                         "library_roots", "library_scan_runs"}:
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
