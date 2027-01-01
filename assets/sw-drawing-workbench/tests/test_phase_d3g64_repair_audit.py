from __future__ import absolute_import
import json
import os
import tempfile
import unittest
import sys

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)
from swwb_core.repair_audit import (
    RepairAuditError, append_audit_record, build_repair_audit_record,
    verify_repair_audit_record, load_verified_reconciliation_record, sha256_file,
)
from swwb_core.workflow_engine import WorkflowEngine


def make_context(outcome="SUCCESS", post_status="PASS", proposals=None, source_after=None, removed=True):
    proposals = [{"candidate_id": "c1"}] if proposals is None else proposals
    value = {
        "workflow": {"run_id": "run-1", "task_id": "repair-1", "attempt": 2},
        "source": {"path": "/safe/source.SLDASM", "sha256": "sha256:source"},
        "plan": {"plan_fingerprint": "sha256:plan", "baseline_assembly_sha256": "sha256:source", "proposals": proposals},
        "approval": {"approval_id": "approval-2", "plan_fingerprint": "sha256:plan", "attempt": 2,
                     "reviewer": "engineer:alice", "independent_engineer_review": True},
        "execution": {"outcome": outcome, "worker_request_id": "req-2", "derived_output_removed": removed},
        "pre_quality": {"status": "FAIL"},
        "pre_quality_evidence": {"path": "/safe/pre.json", "sha256": "sha256:pre"},
        "plan_artifact_evidence": {"path": "/safe/plan.json", "sha256": "sha256:plan-artifact"},
        "output": {"path": "/safe/attempt-2/repaired.SLDASM", "sha256": "sha256:derived"},
        "post_quality": {"status": post_status},
        "post_quality_evidence": {"path": "/safe/post.json", "sha256": "sha256:post"},
        "source_after_sha256": source_after
    }
    return value

class RepairAuditTests(unittest.TestCase):
    def test_success_verified(self):
        record = build_repair_audit_record(make_context(), created_at=100)
        self.assertEqual(record["execution"]["status"], "VERIFIED")
        self.assertTrue(verify_repair_audit_record(record))

    def test_source_drift_integrity_breach(self):
        self.assertEqual(build_repair_audit_record(make_context(source_after="sha256:changed"), 100)["execution"]["status"], "INTEGRITY_BREACH")

    def test_exact_plan_approval_required(self):
        value = make_context()
        value["approval"]["plan_fingerprint"] = "sha256:other"
        with self.assertRaises(RepairAuditError):
            build_repair_audit_record(value)

    def test_attempt_bound_approval_required(self):
        value = make_context()
        value["approval"]["attempt"] = 1
        with self.assertRaises(RepairAuditError):
            build_repair_audit_record(value)

    def test_noop_only_when_empty(self):
        value = make_context("NO_REPAIR_PROPOSALS", proposals=[])
        value["output"] = value["post_quality"] = value["post_quality_evidence"] = None
        value.pop("approval")
        self.assertEqual(build_repair_audit_record(value, 100)["execution"]["status"], "NOOP")

    def test_unknown_is_not_success(self):
        self.assertEqual(build_repair_audit_record(make_context("OUTCOME_UNKNOWN"), 100)["execution"]["status"], "OUTCOME_UNKNOWN")

    def test_failed_without_cleanup_is_incomplete(self):
        self.assertEqual(build_repair_audit_record(make_context("FAILED", removed=False), 100)["execution"]["status"], "FAILED_EVIDENCE_INCOMPLETE")

    def test_postcheck_failure(self):
        self.assertEqual(build_repair_audit_record(make_context(post_status="FAIL"), 100)["execution"]["status"], "FAILED")

    def test_no_overwrite_source(self):
        value = make_context()
        value["output"]["path"] = value["source"]["path"]
        with self.assertRaises(RepairAuditError):
            build_repair_audit_record(value)

    def test_tamper_detected(self):
        record = build_repair_audit_record(make_context(), 100)
        record["workflow"]["attempt"] = 9
        with self.assertRaises(RepairAuditError):
            verify_repair_audit_record(record)

    def test_append_only_jsonl(self):
        record = build_repair_audit_record(make_context(), 100)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "audit.jsonl")
            append_audit_record(path, record)
            append_audit_record(path, record)
            with open(path, "r", encoding="utf-8") as stream:
                rows = [json.loads(line) for line in stream]
            self.assertEqual(len(rows), 2)


    def test_verified_ledger_record_can_reconcile_matching_attempt(self):
        record = build_repair_audit_record(make_context(), created_at=100)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "repair_audit.jsonl")
            append_audit_record(path, record)
            loaded = load_verified_reconciliation_record(
                path, sha256_file(path), record["record_fingerprint"],
                [directory], "run-1", "repair-1", 2,
            )
            self.assertEqual(loaded["execution"]["status"], "VERIFIED")

    def test_reconciliation_rejects_wrong_attempt_identity(self):
        record = build_repair_audit_record(make_context(), created_at=100)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "repair_audit.jsonl")
            append_audit_record(path, record)
            with self.assertRaises(RepairAuditError):
                load_verified_reconciliation_record(
                    path, sha256_file(path), record["record_fingerprint"],
                    [directory], "run-1", "repair-1", 1,
                )

    def test_reconciliation_rejects_ledger_outside_allowed_roots(self):
        record = build_repair_audit_record(make_context(), created_at=100)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "repair_audit.jsonl")
            append_audit_record(path, record)
            with tempfile.TemporaryDirectory() as other:
                with self.assertRaises(RepairAuditError):
                    load_verified_reconciliation_record(
                        path, sha256_file(path), record["record_fingerprint"],
                        [other], "run-1", "repair-1", 2,
                    )

    def test_reconciliation_rejects_tampered_ledger_hash(self):
        record = build_repair_audit_record(make_context(), created_at=100)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "repair_audit.jsonl")
            append_audit_record(path, record)
            with open(path, "a", encoding="utf-8") as stream:
                stream.write("{}\\n")
            with self.assertRaises(RepairAuditError):
                load_verified_reconciliation_record(
                    path, "sha256:wrong", record["record_fingerprint"],
                    [directory], "run-1", "repair-1", 2,
                )


    def test_workflow_engine_reconciles_success_through_verified_audit(self):
        record = build_repair_audit_record(make_context(), created_at=100)
        class FakeCursor:
            def fetchone(self):
                return {"attempt_number": 2}
        class FakeConnection:
            def execute(self, *args):
                return FakeCursor()
        class FakeStore:
            connection = FakeConnection()
        engine = WorkflowEngine.__new__(WorkflowEngine)
        engine.store = FakeStore()
        calls = []
        engine.reconcile_attempt = lambda *args: calls.append(args) or {"state": "SUCCEEDED"}
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "repair_audit.jsonl")
            append_audit_record(path, record)
            result = engine.reconcile_attempt_with_audit(
                "run-1", "repair-1", "attempt-2", "operator",
                path, sha256_file(path), record["record_fingerprint"],
                [directory], "checked verified post-repair evidence",
            )
        self.assertEqual(result["state"], "SUCCEEDED")
        self.assertEqual(calls[0][3], "SUCCEEDED")

if __name__ == "__main__":
    unittest.main()
