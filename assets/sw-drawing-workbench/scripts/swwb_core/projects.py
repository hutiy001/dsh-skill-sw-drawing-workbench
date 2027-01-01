"""Project manifest authority and project lifecycle."""
from __future__ import annotations

import os
import uuid

from .errors import ErrorCategory, WorkbenchError
from .revisions import RevisionManager
from .store import json_dumps, utc_now


class ProjectManager:
    def __init__(self, store):
        self.store = store
        self.revisions = RevisionManager(store)

    def create_project(self, project_id, name, workspace_root, initial_baseline=None,
                       metadata=None, actor="project-manager"):
        if not all(isinstance(x, str) and x.strip()
                   for x in (project_id, name, workspace_root)):
            raise WorkbenchError("PROJECT_INPUT_INVALID",
                                 "project_id, name and workspace_root are required",
                                 category=ErrorCategory.INPUT)
        root = os.path.realpath(os.path.abspath(workspace_root))
        os.makedirs(root, exist_ok=True)
        manifest = {
            "manifest_schema": "swwb.project.v1",
            "project_id": project_id,
            "name": name,
            "workspace_root": root,
            "metadata": dict(metadata or {}),
        }
        now = utc_now()
        try:
            with self.store.transaction():
                self.store.connection.execute(
                    "INSERT INTO projects(project_id,name,workspace_root,active_revision_id,"
                    "manifest_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (project_id, name, root, None, json_dumps(manifest), now, now),
                )
                self.store.emit_event(
                    "EVT-" + uuid.uuid4().hex, "PROJECT_CREATED", project_id, None,
                    actor, manifest,
                )
        except Exception as exc:
            if "UNIQUE constraint failed" in str(exc):
                raise WorkbenchError("PROJECT_ALREADY_EXISTS", "Project already exists: " + project_id,
                                     category=ErrorCategory.VALIDATION) from exc
            raise
        revision = self.revisions.create_revision(
            project_id, initial_baseline or {}, "Initial project baseline", actor=actor
        )
        return {"project": self.store.get_row("projects", "project_id", project_id),
                "revision": revision}

    def get_project(self, project_id):
        project = self.store.get_row("projects", "project_id", project_id)
        if not project:
            raise WorkbenchError("PROJECT_NOT_FOUND", "Unknown project: " + str(project_id),
                                 category=ErrorCategory.INPUT)
        return project
