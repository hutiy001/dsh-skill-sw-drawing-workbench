"""Evidence Bus: append-only verification evidence and current-baseline eligibility."""
from __future__ import annotations

import uuid

from .errors import ErrorCategory, WorkbenchError
from .dependencies import DependencyGraph
from .store import json_dumps, utc_now
from .protocol import stable_fingerprint


EVIDENCE_STATUSES = {"PASS", "FAIL", "NOT_RUN", "BLOCKED", "WAIVED", "STALE", "ERROR"}


class EvidenceBus:
    def __init__(self, store):
        self.store = store
        self.graph = DependencyGraph(store)

    def record(self, evidence_id, project_id, revision_id, check_id, status, producer,
               method, tool_version, result, subject_artifact_id=None, input_refs=None,
               actor="evidence-bus"):
        if not all(isinstance(value, str) and value.strip()
                   for value in (evidence_id, project_id, revision_id, check_id,
                                 producer, method, tool_version)):
            raise WorkbenchError("EVIDENCE_INPUT_INVALID",
                                 "Evidence identity, check, producer, method and tool version are required",
                                 category=ErrorCategory.INPUT)
        if not isinstance(result, dict):
            raise WorkbenchError("EVIDENCE_RESULT_INVALID", "Evidence result must be an object",
                                 category=ErrorCategory.INPUT)
        if status not in EVIDENCE_STATUSES:
            raise WorkbenchError("EVIDENCE_STATUS_INVALID", "Unsupported evidence status",
                                 category=ErrorCategory.INPUT,
                                 details={"status": status, "allowed": sorted(EVIDENCE_STATUSES)})
        revision = self.store.get_row("revisions", "revision_id", revision_id)
        if not revision or revision["project_id"] != project_id:
            raise WorkbenchError("EVIDENCE_REVISION_INVALID",
                                 "Evidence revision does not belong to project",
                                 category=ErrorCategory.VALIDATION)
        subject_hash = ""
        if subject_artifact_id:
            subject = self.store.get_row("artifacts", "artifact_id", subject_artifact_id)
            if not subject or subject["project_id"] != project_id:
                raise WorkbenchError("EVIDENCE_SUBJECT_INVALID",
                                     "Subject artifact is missing or belongs to another project",
                                     category=ErrorCategory.VALIDATION)
            subject_hash = subject["content_hash"]
        refs = list(input_refs or [])
        for ref in refs:
            upstream = (self.store.get_row("artifacts", "artifact_id", ref)
                        or self.store.get_row("evidence", "evidence_id", ref))
            if not upstream or upstream["project_id"] != project_id:
                raise WorkbenchError("EVIDENCE_INPUT_REF_INVALID",
                                     "Evidence input reference is missing or belongs to another project: "
                                     + str(ref),
                                     category=ErrorCategory.INPUT)
        input_fingerprints = {}
        for ref in refs:
            upstream_artifact = self.store.get_row("artifacts", "artifact_id", ref)
            if upstream_artifact:
                input_fingerprints[ref] = {
                    "kind": "artifact", "content_hash": upstream_artifact["content_hash"]
                }
            else:
                upstream_evidence = self.store.get_row("evidence", "evidence_id", ref)
                input_fingerprints[ref] = {
                    "kind": "evidence",
                    "fingerprint": stable_fingerprint({
                        "evidence_id": ref,
                        "status": upstream_evidence["status"],
                        "revision_id": upstream_evidence["revision_id"],
                        "baseline_fingerprint": upstream_evidence["baseline_fingerprint"],
                        "subject_artifact_hash": upstream_evidence["subject_artifact_hash"],
                    }),
                }
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO evidence(evidence_id,project_id,revision_id,check_id,subject_artifact_id,"
                "subject_artifact_hash,baseline_fingerprint,status,producer,method,tool_version,"
                "result_json,input_refs_json,input_fingerprints_json,created_at,stale_reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (evidence_id, project_id, revision_id, check_id, subject_artifact_id,
                 subject_hash, revision["baseline_fingerprint"], status, producer, method,
                 tool_version, json_dumps(result), json_dumps(refs),
                 json_dumps(input_fingerprints), now),
            )
            dependencies = list(dict.fromkeys(refs + ([subject_artifact_id] if subject_artifact_id else [])))
            for dependency_id in dependencies:
                self.store.connection.execute(
                    "INSERT INTO dependency_edges(upstream_id,downstream_id,relation,created_at) "
                    "VALUES(?,?,?,?)",
                    (dependency_id, evidence_id, "evidence_input", now),
                )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "EVIDENCE_CREATED", project_id, revision_id,
                actor, {"evidence_id": evidence_id, "check_id": check_id, "status": status,
                        "subject_artifact_id": subject_artifact_id, "input_refs": refs,
                        "baseline_fingerprint": revision["baseline_fingerprint"]},
            )
        return self.store.get_row("evidence", "evidence_id", evidence_id)

    def is_eligible(self, evidence_id, project_id, revision_id):
        evidence = self.store.get_row("evidence", "evidence_id", evidence_id)
        revision = self.store.get_row("revisions", "revision_id", revision_id)
        if not evidence or not revision:
            return False
        if evidence["project_id"] != project_id or evidence["revision_id"] != revision_id:
            return False
        if evidence["status"] != "PASS":
            return False
        if evidence["baseline_fingerprint"] != revision["baseline_fingerprint"]:
            return False
        if evidence["subject_artifact_id"]:
            subject = self.store.get_row("artifacts", "artifact_id", evidence["subject_artifact_id"])
            if not subject or subject["status"] != "ACTIVE":
                return False
            if subject["content_hash"] != evidence["subject_artifact_hash"]:
                return False
        import json
        captured = json.loads(evidence["input_fingerprints_json"] or "{}")
        for ref in json.loads(evidence["input_refs_json"]):
            upstream_artifact = self.store.get_row("artifacts", "artifact_id", ref)
            upstream_evidence = self.store.get_row("evidence", "evidence_id", ref)
            if not upstream_artifact and not upstream_evidence:
                return False
            if upstream_artifact and (
                upstream_artifact["status"] != "ACTIVE"
                or captured.get(ref, {}).get("content_hash") != upstream_artifact["content_hash"]
            ):
                return False
            if upstream_evidence and (
                upstream_evidence["status"] != "PASS"
                or upstream_evidence["revision_id"] != revision_id
                or upstream_evidence["baseline_fingerprint"] != revision["baseline_fingerprint"]
                or captured.get(ref, {}).get("fingerprint") != stable_fingerprint({
                    "evidence_id": ref,
                    "status": upstream_evidence["status"],
                    "revision_id": upstream_evidence["revision_id"],
                    "baseline_fingerprint": upstream_evidence["baseline_fingerprint"],
                    "subject_artifact_hash": upstream_evidence["subject_artifact_hash"],
                })
            ):
                return False
        return True

    def current_passes(self, project_id, revision_id, check_id=None):
        sql = "SELECT evidence_id FROM evidence WHERE project_id=? AND revision_id=? AND status='PASS'"
        args = [project_id, revision_id]
        if check_id:
            sql += " AND check_id=?"
            args.append(check_id)
        rows = self.store.connection.execute(sql, args).fetchall()
        return [row["evidence_id"] for row in rows
                if self.is_eligible(row["evidence_id"], project_id, revision_id)]
