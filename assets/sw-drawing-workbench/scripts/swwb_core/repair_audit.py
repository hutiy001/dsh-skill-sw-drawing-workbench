"""G6.4 host-independent repair audit evidence binder."""
from __future__ import absolute_import
import hashlib
import json
import os
import time

SCHEMA = "swwb.assembly-repair-audit.v1"
TERMINAL_STATES = frozenset(("VERIFIED", "NOOP", "FAILED", "BLOCKED",
                             "OUTCOME_UNKNOWN", "INTEGRITY_BREACH",
                             "FAILED_EVIDENCE_INCOMPLETE"))

class RepairAuditError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code

def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)

def fingerprint(value):
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()

def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise RepairAuditError("REPAIR_AUDIT_INPUT_INVALID", field + " must be non-empty")
    return value.strip()

def _obj(value, field):
    if not isinstance(value, dict):
        raise RepairAuditError("REPAIR_AUDIT_INPUT_INVALID", field + " must be an object")
    return value

def _evidence(value, field):
    if value is None:
        return None
    value = _obj(value, field)
    path = os.path.abspath(_text(value.get("path"), field + ".path"))
    digest = _text(value.get("sha256"), field + ".sha256")
    if not digest.startswith("sha256:"):
        raise RepairAuditError("REPAIR_AUDIT_HASH_INVALID", field + " hash must be SHA-256")
    return {"path": path, "sha256": digest}

def build_repair_audit_record(context, created_at=None):
    """Bind workflow, source, plan, approval, execution and G5 evidence."""
    _obj(context, "context")
    workflow = _obj(context.get("workflow"), "workflow")
    source = _obj(context.get("source"), "source")
    plan = _obj(context.get("plan"), "plan")
    execution = _obj(context.get("execution"), "execution")
    pre = _obj(context.get("pre_quality"), "pre_quality")
    run_id = _text(workflow.get("run_id"), "workflow.run_id")
    task_id = _text(workflow.get("task_id"), "workflow.task_id")
    attempt = workflow.get("attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise RepairAuditError("REPAIR_AUDIT_ATTEMPT_INVALID", "attempt must be positive")
    source_path = os.path.abspath(_text(source.get("path"), "source.path"))
    source_hash = _text(source.get("sha256"), "source.sha256")
    if not source_hash.startswith("sha256:") or plan.get("baseline_assembly_sha256") != source_hash:
        raise RepairAuditError("REPAIR_AUDIT_SOURCE_PLAN_MISMATCH", "source hash does not match G6 baseline")
    plan_fp = _text(plan.get("plan_fingerprint"), "plan.plan_fingerprint")
    if not plan_fp.startswith("sha256:"):
        raise RepairAuditError("REPAIR_AUDIT_HASH_INVALID", "plan fingerprint must be SHA-256")
    proposals = plan.get("proposals")
    if not isinstance(proposals, list):
        raise RepairAuditError("REPAIR_AUDIT_PLAN_INVALID", "proposals must be a list")
    outcome = _text(execution.get("outcome"), "execution.outcome")
    if outcome not in ("SUCCESS", "FAILED", "BLOCKED", "OUTCOME_UNKNOWN", "NO_REPAIR_PROPOSALS"):
        raise RepairAuditError("REPAIR_AUDIT_OUTCOME_INVALID", "unsupported execution outcome")
    approval_ref = None
    if proposals and outcome != "NO_REPAIR_PROPOSALS":
        approval = _obj(context.get("approval"), "approval")
        if approval.get("plan_fingerprint") != plan_fp:
            raise RepairAuditError("REPAIR_AUDIT_APPROVAL_MISMATCH", "approval is not bound to exact plan")
        if approval.get("attempt") != attempt:
            raise RepairAuditError("REPAIR_AUDIT_APPROVAL_ATTEMPT_MISMATCH", "approval attempt mismatch")
        if approval.get("independent_engineer_review") is not True:
            raise RepairAuditError("REPAIR_AUDIT_REVIEW_ATTESTATION_MISSING", "review attestation required")
        approval_ref = {
            "approval_id": _text(approval.get("approval_id"), "approval.approval_id"),
            "reviewer": _text(approval.get("reviewer"), "approval.reviewer"),
            "plan_fingerprint": plan_fp, "attempt": attempt,
            "identity_assurance": "CALLER_ATTESTATION_NOT_AUTHENTICATED_IDENTITY"
        }
    output_ref = _evidence(context.get("output"), "output")
    if output_ref and os.path.normcase(output_ref["path"]) == os.path.normcase(source_path):
        raise RepairAuditError("REPAIR_AUDIT_SOURCE_OVERWRITE", "output cannot overwrite source")
    pre_ref = _evidence(context.get("pre_quality_evidence"), "pre_quality_evidence")
    post_ref = _evidence(context.get("post_quality_evidence"), "post_quality_evidence")
    plan_artifact_ref = _evidence(context.get("plan_artifact_evidence"), "plan_artifact_evidence")
    post = context.get("post_quality")
    source_after = context.get("source_after_sha256")
    if source_after is not None and source_after != source_hash:
        status = "INTEGRITY_BREACH"
    elif outcome == "NO_REPAIR_PROPOSALS":
        if proposals:
            raise RepairAuditError("REPAIR_AUDIT_NOOP_WITH_PROPOSALS", "no-op cannot contain proposals")
        status = "NOOP"
    elif outcome == "OUTCOME_UNKNOWN":
        status = "OUTCOME_UNKNOWN"
    elif outcome == "BLOCKED":
        status = "BLOCKED"
    elif outcome == "FAILED":
        status = "FAILED" if execution.get("derived_output_removed") is True else "FAILED_EVIDENCE_INCOMPLETE"
    elif outcome == "SUCCESS":
        if not output_ref or not isinstance(post, dict) or not post_ref:
            status = "FAILED_EVIDENCE_INCOMPLETE"
        elif post.get("status") != "PASS":
            status = "FAILED"
        else:
            status = "VERIFIED"
    else:
        status = "FAILED_EVIDENCE_INCOMPLETE"
    if not isinstance(pre.get("status"), str):
        raise RepairAuditError("REPAIR_AUDIT_PRECHECK_INVALID", "pre_quality.status required")
    record = {
        "schema_version": SCHEMA,
        "created_at": created_at if created_at is not None else int(time.time()),
        "workflow": {"run_id": run_id, "task_id": task_id, "attempt": attempt},
        "source": {"path": source_path, "sha256_before": source_hash,
                   "sha256_after": source_after or source_hash,
                   "immutable": source_after in (None, source_hash)},
        "plan": {"fingerprint": plan_fp, "proposal_count": len(proposals)},
        "approval": approval_ref,
        "execution": {"outcome": outcome, "status": status,
                      "worker_request_id": execution.get("worker_request_id"),
                      "derived_output_removed": execution.get("derived_output_removed")},
        "evidence": {"plan_artifact": plan_artifact_ref, "pre_quality": pre_ref, "post_quality": post_ref,
                     "derived_output": output_ref,
                     "pre_quality_status": pre.get("status"),
                     "post_quality_status": post.get("status") if isinstance(post, dict) else None},
        "limitations": [
            "Reviewer role is a caller attestation until trusted identity integration.",
            "VERIFIED means configured G5 post-check passed; it is not proof of fit, strength or manufacturability.",
            "This record does not independently authenticate the worker or CAD host."
        ]
    }
    record["record_fingerprint"] = fingerprint(record)
    return record

def verify_repair_audit_record(record):
    _obj(record, "record")
    if record.get("schema_version") != SCHEMA:
        raise RepairAuditError("REPAIR_AUDIT_SCHEMA_UNSUPPORTED", "unsupported audit schema")
    expected = record.get("record_fingerprint")
    unsigned = dict(record)
    unsigned.pop("record_fingerprint", None)
    if not isinstance(expected, str) or fingerprint(unsigned) != expected:
        raise RepairAuditError("REPAIR_AUDIT_FINGERPRINT_MISMATCH", "audit record was changed")
    if record.get("execution", {}).get("status") not in TERMINAL_STATES:
        raise RepairAuditError("REPAIR_AUDIT_STATUS_INVALID", "unknown terminal status")
    return True

def append_audit_record(path, record):
    """Append verified canonical JSONL; never truncate prior audit history."""
    verify_repair_audit_record(record)
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        stream.write(canonical_json(record) + chr(10))
        stream.flush()
        os.fsync(stream.fileno())
    return path
