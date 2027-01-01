"""G6.3 dynamic repair-plan approval and worker no-op safety tests."""
import hashlib
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.protocol import stable_fingerprint
from swwb_core.store import WorkbenchStore
from swwb_core.projects import ProjectManager
from swwb_core.revisions import RevisionManager
from swwb_core.workflow_engine import WorkflowEngine, WorkflowError
from swwb_core.workflow_dispatcher import WorkflowWorkerAdapter
from swwb_core.assembly_repair import _fingerprint
import solidworks_worker


def dynamic_plan(proposals=None):
    plan = {
        "schema_version": "swwb.assembly-repair-plan.v1",
        "assembly_path": "C:/fixture/source.SLDASM",
        "baseline_assembly_sha256": "sha256:source",
        "quality_report_fingerprint": "sha256:quality",
        "baseline_quality_status": "FAIL",
        "proposals": proposals if proposals is not None else [{"action": "ADJUST_MATE_DISTANCE"}],
        "manual_review": [], "execution_state": "PLAN_ONLY",
        "approval_required": bool(proposals if proposals is not None else [1]),
        "safety_rules": [],
    }
    plan["plan_fingerprint"] = _fingerprint(plan)
    return plan


class DynamicApprovalFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = WorkbenchStore(os.path.join(self.temp.name, "state.sqlite3"))
        self.plan = {
            "plan_schema": "swwb.design-workflow-plan.v1",
            "design_id": "g63-fixture",
            "design_input_fingerprint": "sha256:input",
            "component_order": [], "components": [],
            "tasks": [
                {"task_id": "assembly.plan", "component_id": "ASSEMBLY",
                 "kind": "PLAN_ASSEMBLY_REPAIRS", "title": "Plan repairs",
                 "depends_on": [], "approval_required": False,
                 "worker_request": {"operation": "plan_assembly_repairs", "payload": {}}},
                {"task_id": "assembly.execute", "component_id": "ASSEMBLY",
                 "kind": "EXECUTE_ASSEMBLY_REPAIR", "title": "Execute approved repair",
                 "depends_on": ["assembly.plan"], "approval_required": False,
                 "worker_request": {"operation": "execute_assembly_repair", "payload": {
                     "assembly_path": "C:/fixture/source.SLDASM",
                     "quality_report_path": "C:/fixture/review/quality.json",
                     "repair_plan_path": "C:/fixture/review/repair-plan.json",
                     "output_path": "C:/fixture/repair/assembly_repaired.SLDASM",
                     "post_quality_report_path": "C:/fixture/repair/review/post.json",
                     "allowed_roots": ["C:/fixture"],
                 }}},
            ],
            "approval_policy": {"require_independent_engineering_review": True},
            "execution_state": "PLAN_ONLY",
            "machine_validation_state": "MACHINE_VALIDATION_PENDING",
        }
        self.plan["plan_fingerprint"] = stable_fingerprint(self.plan)
        baseline = {"design_workflow_plan_fingerprint": self.plan["plan_fingerprint"],
                    "design_input_fingerprint": self.plan["design_input_fingerprint"]}
        project = ProjectManager(self.store).create_project(
            "PROJECT-G63", "G6.3 dynamic approval fixture",
            os.path.join(self.temp.name, "workspace"), initial_baseline=baseline,
        )
        self.revision_id = project["revision"]["revision_id"]
        RevisionManager(self.store).freeze(self.revision_id)
        self.engine = WorkflowEngine(self.store)
        self.run = self.engine.create_run(
            self.plan, "PROJECT-G63", self.revision_id, "fixture", "g63-idem",
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def complete_plan_task(self, proposals=None):
        claim = self.engine.claim_task(self.run["run_id"], "planner", 300)
        self.assertEqual(claim["task_id"], "assembly.plan")
        plan = dynamic_plan(proposals)
        self.engine.complete_task(
            self.run["run_id"], claim["task_id"], claim["attempt_id"],
            claim["lease_token"],
            {"plan": plan, "artifact": {"sha256": "sha256:plan-artifact"}},
            "planner",
        )
        return plan

    def test_static_workflow_fingerprint_cannot_approve_dynamic_repair(self):
        plan = self.complete_plan_task()
        with self.assertRaises(WorkflowError) as caught:
            self.engine.approve_task(
                self.run["run_id"], "assembly.execute", "engineer",
                "Reviewed dynamic repair", "APPROVED",
                self.plan["plan_fingerprint"], independent_engineer_review=True,
            )
        self.assertEqual(caught.exception.code, "WORKFLOW_APPROVAL_STALE")
        self.assertEqual(self.engine.required_approval_fingerprint(
            self.run["run_id"], "assembly.execute"), plan["plan_fingerprint"])

    def test_exact_dynamic_plan_requires_independent_engineer_attestation(self):
        plan = self.complete_plan_task()
        with self.assertRaises(WorkflowError) as caught:
            self.engine.approve_task(
                self.run["run_id"], "assembly.execute", "operator",
                "Looks okay", "APPROVED", plan["plan_fingerprint"],
            )
        self.assertEqual(caught.exception.code, "WORKFLOW_INDEPENDENT_ENGINEER_REVIEW_REQUIRED")
        approved = self.engine.approve_task(
            self.run["run_id"], "assembly.execute", "independent-engineer",
            "Reviewed target, bounds, baseline and evidence", "APPROVED",
            plan["plan_fingerprint"], independent_engineer_review=True,
        )
        execute_task = next(item for item in approved["tasks"]
                            if item["task_id"] == "assembly.execute")
        self.assertEqual(execute_task["state"], "PENDING")
        claim = self.engine.claim_task(self.run["run_id"], "repair-worker", 300)
        self.assertEqual(claim["task_id"], "assembly.execute")

    def test_dispatcher_passes_exact_runtime_approval_and_attempt_paths(self):
        plan = self.complete_plan_task()
        self.engine.approve_task(
            self.run["run_id"], "assembly.execute", "independent-engineer",
            "Reviewed target, bounds and baseline", "APPROVED",
            plan["plan_fingerprint"], independent_engineer_review=True,
        )
        claim = self.engine.claim_task(self.run["run_id"], "repair-worker", 300)
        class FakeSupervisor:
            def __init__(self): self.request = None
            def execute(self, request, timeout_seconds=None):
                self.request = request
                return {"transport_state": "COMPLETED", "outcome_unknown": False,
                        "response": {"protocol_version": "1.0",
                                     "message_type": "RESPONSE",
                                     "request_id": request["request_id"],
                                     "status": "SUCCEEDED", "result": {"execution_state": "NO_REPAIR_PROPOSALS"}}}
        supervisor = FakeSupervisor()
        adapter = WorkflowWorkerAdapter(self.store, self.engine, supervisor, "repair-worker")
        dispatch_result = adapter.execute_claimed_task(self.run["run_id"], claim)
        self.assertIsNotNone(supervisor.request, msg="Worker was not launched: " + repr(dispatch_result))
        payload = supervisor.request["payload"]
        self.assertEqual(payload["expected_repair_plan_fingerprint"], plan["plan_fingerprint"])
        self.assertEqual(payload["expected_repair_plan_artifact_sha256"], "sha256:plan-artifact")
        self.assertEqual(payload["approval"]["plan_fingerprint"], plan["plan_fingerprint"])
        self.assertTrue(payload["approval"]["independent_engineer"])
        self.assertEqual(payload["approval"]["attempt_number"], 1)
        self.assertIn("attempt-0001", payload["output_path"])
        self.assertIn("attempt-0001", payload["post_quality_report_path"])

    def test_no_proposals_needs_no_approval_and_can_close_as_noop(self):
        plan = self.complete_plan_task([])
        self.assertIsNone(self.engine.required_approval_fingerprint(
            self.run["run_id"], "assembly.execute"))
        claim = self.engine.claim_task(self.run["run_id"], "repair-worker", 300)
        self.assertEqual(claim["task_id"], "assembly.execute")
        self.assertEqual(plan["proposals"], [])

    def test_dynamic_approval_is_attempt_specific(self):
        plan = self.complete_plan_task()
        self.engine.approve_task(
            self.run["run_id"], "assembly.execute", "independent-engineer",
            "Approved attempt one", "APPROVED", plan["plan_fingerprint"],
            independent_engineer_review=True,
        )
        claim = self.engine.claim_task(self.run["run_id"], "repair-worker", 300)
        self.engine.fail_task(
            self.run["run_id"], claim["task_id"], claim["attempt_id"],
            claim["lease_token"], {"code": "SIMULATED_FAILURE"},
            "repair-worker", retryable=True,
        )
        self.engine.retry_task(
            self.run["run_id"], "assembly.execute", "operator",
            "Retry only after inspection",
        )
        self.assertIsNone(self.engine.claim_task(self.run["run_id"], "repair-worker", 300))
        self.engine.approve_task(
            self.run["run_id"], "assembly.execute", "independent-engineer",
            "Reapproved retry attempt", "APPROVED", plan["plan_fingerprint"],
            independent_engineer_review=True,
        )
        retry = self.engine.claim_task(self.run["run_id"], "repair-worker", 300)
        self.assertEqual(retry["attempt_number"], 2)


class RepairWorkerNoOpTests(unittest.TestCase):
    def test_empty_plan_returns_noop_without_opening_solidworks(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "source.SLDASM")
            quality_path = os.path.join(root, "quality.json")
            plan_path = os.path.join(root, "plan.json")
            with open(source, "wb") as handle:
                handle.write(b"source assembly")
            quality = {"schema_version": "swwb.assembly-quality.v1",
                       "status": "PASS", "issues": [],
                       "summary": {"error_count": 0, "warning_count": 0}}
            with open(quality_path, "w", encoding="utf-8") as handle:
                json.dump(quality, handle, sort_keys=True)
            from swwb_core.assembly_repair import _fingerprint
            plan = {
                "schema_version": "swwb.assembly-repair-plan.v1",
                "assembly_path": source,
                "baseline_assembly_sha256": "sha256:" + hashlib.sha256(b"source assembly").hexdigest(),
                "quality_report_fingerprint": _fingerprint(quality),
                "baseline_quality_status": "PASS", "proposals": [],
                "manual_review": [], "execution_state": "PLAN_ONLY",
                "approval_required": False, "safety_rules": [],
            }
            plan["plan_fingerprint"] = _fingerprint(plan)
            with open(plan_path, "w", encoding="utf-8") as handle:
                json.dump(plan, handle, sort_keys=True)
            with open(plan_path, "rb") as handle:
                artifact_hash = "sha256:" + hashlib.sha256(handle.read()).hexdigest()
            payload = {
                "assembly_path": source, "quality_report_path": quality_path,
                "repair_plan_path": plan_path,
                "output_path": os.path.join(root, "repair", "repaired.SLDASM"),
                "post_quality_report_path": os.path.join(root, "repair", "post.json"),
                "allowed_roots": [root],
                "expected_repair_plan_fingerprint": plan["plan_fingerprint"],
                "expected_repair_plan_artifact_sha256": artifact_hash,
                "workflow_context": {"run_id": "RUN-1", "task_id": "assembly.execute",
                                     "attempt_id": "ATT-1", "attempt_number": 1,
                                     "worker_id": "worker-1", "input_fingerprint": "sha256:input"},
            }
            from swwb_core.worker_protocol import create_worker_request
            response = solidworks_worker.dispatch(create_worker_request(
                "execute_assembly_repair", payload, request_id="g63-noop"))
            self.assertEqual(response["status"], "SUCCEEDED")
            self.assertEqual(response["result"]["execution_state"], "NO_REPAIR_PROPOSALS")
            self.assertFalse(os.path.exists(payload["output_path"]))
            self.assertEqual(open(source, "rb").read(), b"source assembly")

    def test_invalid_plan_artifact_hash_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "source.SLDASM")
            quality_path = os.path.join(root, "quality.json")
            plan_path = os.path.join(root, "plan.json")
            with open(source, "wb") as handle: handle.write(b"s")
            quality = {"schema_version": "swwb.assembly-quality.v1", "status": "PASS", "issues": []}
            with open(quality_path, "w", encoding="utf-8") as handle: json.dump(quality, handle)
            plan = {"schema_version": "swwb.assembly-repair-plan.v1",
                    "assembly_path": source, "baseline_assembly_sha256": "sha256:" + hashlib.sha256(b"s").hexdigest(),
                    "quality_report_fingerprint": _fingerprint(quality), "baseline_quality_status": "PASS",
                    "proposals": [], "manual_review": [], "execution_state": "PLAN_ONLY",
                    "approval_required": False, "safety_rules": []}
            plan["plan_fingerprint"] = _fingerprint(plan)
            with open(plan_path, "w", encoding="utf-8") as handle: json.dump(plan, handle)
            payload = {"assembly_path": source, "quality_report_path": quality_path,
                       "repair_plan_path": plan_path, "output_path": os.path.join(root, "out.SLDASM"),
                       "post_quality_report_path": os.path.join(root, "post.json"),
                       "allowed_roots": [root], "expected_repair_plan_fingerprint": plan["plan_fingerprint"],
                       "expected_repair_plan_artifact_sha256": "sha256:wrong",
                       "workflow_context": {"run_id": "RUN", "task_id": "task", "attempt_id": "att",
                                            "attempt_number": 1, "worker_id": "worker",
                                            "input_fingerprint": "sha256:input"}}
            with self.assertRaises(ValueError):
                solidworks_worker._validate_execute_repair_payload(payload)


if __name__ == "__main__":
    unittest.main()