"""Immutable project revision and design-baseline management."""
from __future__ import annotations

import json
import os
import uuid

from .errors import ErrorCategory, WorkbenchError
from .protocol import stable_fingerprint
from .store import json_dumps, utc_now


class RevisionManager:
    def __init__(self, store):
        self.store = store

    def create_revision(self, project_id, baseline, reason, parent_revision_id=None,
                        actor="revision-manager", revision_id=None):
        if not isinstance(baseline, dict):
            raise WorkbenchError("BASELINE_INVALID", "Baseline must be a JSON object",
                                 category=ErrorCategory.INPUT)
        project = self.store.get_row("projects", "project_id", project_id)
        if not project:
            raise WorkbenchError("PROJECT_NOT_FOUND", "Unknown project: " + str(project_id),
                                 category=ErrorCategory.INPUT)
        if parent_revision_id:
            parent = self.store.get_row("revisions", "revision_id", parent_revision_id)
            if not parent or parent["project_id"] != project_id:
                raise WorkbenchError("REVISION_PARENT_INVALID",
                                     "Parent revision does not belong to this project",
                                     category=ErrorCategory.VALIDATION)
        revision_id = revision_id or "REV-" + uuid.uuid4().hex[:12].upper()
        fingerprint = stable_fingerprint(baseline)
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO revisions(revision_id,project_id,parent_revision_id,reason,status,"
                "baseline_fingerprint,baseline_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (revision_id, project_id, parent_revision_id, str(reason), "DRAFT",
                 fingerprint, json_dumps(baseline), now),
            )
            self.store.connection.execute(
                "UPDATE projects SET active_revision_id=?,updated_at=? WHERE project_id=?",
                (revision_id, now, project_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "REVISION_CREATED", project_id, revision_id,
                actor, {"parent_revision_id": parent_revision_id, "baseline_fingerprint": fingerprint,
                        "reason": str(reason)},
            )
        return self.store.get_row("revisions", "revision_id", revision_id)

    def freeze(self, revision_id, actor="revision-manager"):
        revision = self.store.get_row("revisions", "revision_id", revision_id)
        if not revision:
            raise WorkbenchError("REVISION_NOT_FOUND", "Unknown revision: " + str(revision_id),
                                 category=ErrorCategory.INPUT)
        if revision["status"] == "FROZEN":
            return revision
        if revision["status"] != "DRAFT":
            raise WorkbenchError("REVISION_NOT_FREEZABLE", "Only DRAFT revisions can be frozen",
                                 category=ErrorCategory.VALIDATION)
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE revisions SET status='FROZEN',frozen_at=? WHERE revision_id=? AND status='DRAFT'",
                (now, revision_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "BASELINE_FROZEN", revision["project_id"],
                revision_id, actor, {"baseline_fingerprint": revision["baseline_fingerprint"]},
            )
        return self.store.get_row("revisions", "revision_id", revision_id)

    def get_active(self, project_id):
        project = self.store.get_row("projects", "project_id", project_id)
        if not project or not project["active_revision_id"]:
            return None
        return self.store.get_row("revisions", "revision_id", project["active_revision_id"])

    def create_revision_from_snapshot(self, project_id, snapshot_path, allowed_roots,
                                      reason, parent_revision_id=None,
                                      actor="revision-manager", revision_id=None):
        """Create a DRAFT revision only from a verified content-addressed snapshot."""
        if not isinstance(allowed_roots, list) or not allowed_roots:
            raise WorkbenchError("BASELINE_ROOTS_REQUIRED", "Allowed artifact roots are required",
                                 category=ErrorCategory.INPUT)
        if not isinstance(snapshot_path, str) or not snapshot_path.strip():
            raise WorkbenchError("BASELINE_SNAPSHOT_PATH_INVALID", "Snapshot path is required",
                                 category=ErrorCategory.INPUT)
        canonical = os.path.realpath(os.path.abspath(snapshot_path))
        inside = False
        for root in allowed_roots:
            root_path = os.path.normcase(os.path.realpath(os.path.abspath(root)))
            target_path = os.path.normcase(canonical)
            try:
                if os.path.commonpath([root_path, target_path]) == root_path:
                    inside = True
                    break
            except ValueError:
                continue
        if not inside or not os.path.isfile(canonical) or os.path.splitext(canonical)[1].lower() != ".json":
            raise WorkbenchError("BASELINE_SNAPSHOT_PATH_INVALID",
                                 "Snapshot must be an existing JSON file under allowed roots",
                                 category=ErrorCategory.VALIDATION)
        with open(canonical, "r", encoding="utf-8") as stream:
            snapshot = json.load(stream)
        from .baseline_snapshot import verify_baseline_snapshot, BaselineSnapshotError
        try:
            verify_baseline_snapshot(snapshot, allowed_roots, verify_files=True)
        except BaselineSnapshotError as exc:
            raise WorkbenchError("BASELINE_SNAPSHOT_INVALID", str(exc),
                                 category=ErrorCategory.VALIDATION,
                                 details={"snapshot_code": exc.code})
        if snapshot.get("project_id") != project_id:
            raise WorkbenchError("BASELINE_SNAPSHOT_PROJECT_MISMATCH",
                                 "Snapshot belongs to a different project",
                                 category=ErrorCategory.VALIDATION)
        return self.create_revision(
            project_id, snapshot, reason, parent_revision_id=parent_revision_id,
            actor=actor, revision_id=revision_id,
        )
