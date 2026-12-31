"""Immutable artifact registration and content-hash change detection."""
from __future__ import annotations

import hashlib
import os
import uuid

from .errors import ErrorCategory, WorkbenchError
from .dependencies import DependencyGraph
from .store import json_dumps, utc_now


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


class ArtifactRegistry:
    def __init__(self, store):
        self.store = store
        self.graph = DependencyGraph(store)

    def register(self, artifact_id, project_id, revision_id, artifact_type, path,
                 producer, metadata=None, dependencies=None, source_refs=None,
                 actor="artifact-registry"):
        if not all(isinstance(value, str) and value.strip()
                   for value in (artifact_id, project_id, revision_id, artifact_type, producer)):
            raise WorkbenchError("ARTIFACT_INPUT_INVALID",
                                 "Artifact identity, project, revision, type and producer are required",
                                 category=ErrorCategory.INPUT)
        revision = self.store.get_row("revisions", "revision_id", revision_id)
        if not revision or revision["project_id"] != project_id:
            raise WorkbenchError("ARTIFACT_REVISION_INVALID",
                                 "Artifact revision does not belong to project",
                                 category=ErrorCategory.VALIDATION)
        project = self.store.get_row("projects", "project_id", project_id)
        workspace_root = os.path.realpath(project["workspace_root"])
        full_path = os.path.realpath(os.path.abspath(path))
        try:
            inside_workspace = os.path.commonpath([workspace_root, full_path]) == workspace_root
        except ValueError:
            inside_workspace = False
        if not inside_workspace:
            raise WorkbenchError(
                "ARTIFACT_PATH_FORBIDDEN",
                "Artifact path must remain inside the project workspace",
                category=ErrorCategory.SECURITY,
                details={"workspace_root": workspace_root, "path": full_path},
            )
        if not os.path.isfile(full_path):
            raise WorkbenchError("ARTIFACT_FILE_MISSING", "Artifact file does not exist: " + full_path,
                                 category=ErrorCategory.IO)
        content_hash = sha256_file(full_path)
        now = utc_now()
        details = dict(metadata or {})
        details["source_refs"] = list(source_refs or [])
        dependency_ids = list(dict.fromkeys(dependencies or []))
        for dependency_id in dependency_ids:
            dependency = (self.store.get_row("artifacts", "artifact_id", dependency_id)
                          or self.store.get_row("evidence", "evidence_id", dependency_id))
            if not dependency or dependency["project_id"] != project_id:
                raise WorkbenchError("ARTIFACT_DEPENDENCY_INVALID",
                                     "Artifact dependency is missing or belongs to another project",
                                     category=ErrorCategory.VALIDATION,
                                     details={"dependency_id": dependency_id})
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO artifacts(artifact_id,project_id,revision_id,artifact_type,path,"
                "content_hash,producer,status,metadata_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (artifact_id, project_id, revision_id, artifact_type, full_path,
                 content_hash, producer, "ACTIVE", json_dumps(details), now, now),
            )
            for dependency_id in dependency_ids:
                self.store.connection.execute(
                    "INSERT INTO dependency_edges(upstream_id,downstream_id,relation,created_at) "
                    "VALUES(?,?,?,?)",
                    (dependency_id, artifact_id, "depends_on", now),
                )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ARTIFACT_REGISTERED", project_id, revision_id,
                actor, {"artifact_id": artifact_id, "content_hash": content_hash,
                        "artifact_type": artifact_type, "dependencies": dependency_ids},
            )
        return self.store.get_row("artifacts", "artifact_id", artifact_id)

    def refresh_hash(self, artifact_id, actor="artifact-registry"):
        artifact = self.store.get_row("artifacts", "artifact_id", artifact_id)
        if not artifact:
            raise WorkbenchError("ARTIFACT_NOT_FOUND", "Unknown artifact: " + artifact_id,
                                 category=ErrorCategory.INPUT)
        if not os.path.isfile(artifact["path"]):
            raise WorkbenchError("ARTIFACT_FILE_MISSING", "Registered artifact file is missing",
                                 category=ErrorCategory.IO)
        new_hash = sha256_file(artifact["path"])
        if new_hash == artifact["content_hash"]:
            return {"changed": False, "artifact": artifact, "stale_ids": []}
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE artifacts SET content_hash=?,status='ACTIVE',updated_at=? WHERE artifact_id=?",
                (new_hash, now, artifact_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ARTIFACT_CHANGED", artifact["project_id"],
                artifact["revision_id"], actor,
                {"artifact_id": artifact_id, "old_hash": artifact["content_hash"],
                 "new_hash": new_hash},
            )
            stale_ids = self.graph.mark_stale_from(
                artifact_id, "Upstream artifact content hash changed",
                actor=actor, connection=self.store.connection
            )
        return {"changed": True,
                "artifact": self.store.get_row("artifacts", "artifact_id", artifact_id),
                "stale_ids": stale_ids}
