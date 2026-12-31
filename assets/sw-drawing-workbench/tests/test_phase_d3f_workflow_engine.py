"""D3-F persistent workflow engine, approval, lease and recovery tests."""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.protocol import stable_fingerprint
from swwb_core.store import WorkbenchStore
from swwb_core.projects import ProjectManager
from swwb_core.workflow_engine import WorkflowEngine, WorkflowError


def make_plan():
    body = {
        "plan_schema": "swwb.design-workflow-plan.v1",
        "design_id": "fixture-assembly",
        "design_input_fingerprint": "sha256:design-input",
        "component_order": ["base", "bracket"],
        "components": [],
        "tasks": [
            {"task_id": "base.build", "component_id": "base",
             "kind": "BUILD_BASE", "title": "Build base",
             "depends_on": [], "approval_required": True},
            {"task_id": "bracket.build", "component_id": "bracket",
             "kind": "BUILD_BRACKET", "title": "Build bracket",
             "depends_on": ["base.build"], "approval_required": True},
        ],
        "approval_policy": {"require_approval_before_cad_mutation": True},
        "execution_state": "PLAN_ONLY",
        "machine_validation_state": "MACHINE_VALIDATION_PENDING",
    }
    body["plan_fingerprint"] = stable_fingerprint(body)
    return body


class WorkflowEngineFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.temp.name, "workflow.sqlite3")
        self.store = WorkbenchStore(self.db)
        self.plan = make_plan()
        baseline = {
            "design_workflow_plan_fingerprint": self.plan["plan_fingerprint"],
            "design_input_fingerprint": self.plan["design_input_fingerprint"],
        }
        created = ProjectManager(self.store).create_project(
            "PROJECT-F", "D3-F test", os.path.join(self.temp.name, "workspace"),
            initial_baseline=baseline,
        )
        self.revision_id = created["revision"]["revision_id"]
        from swwb_core.revisions import RevisionManager
        RevisionManager(self.store).freeze(self.revision_id)
        self.engine = WorkflowEngine(self.store)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def create_run(self, plan=None, key="idem-1"):
        return self.engine.create_run(
            plan or self.plan, "PROJECT-F", self.revision_id,
            "test-author", key,
        )

    def approve(self, run_id, task_id, attempt=1):
        return self.engine.approve_task(
            run_id, task_id, "test-reviewer", "Approved test fixture",
            "APPROVED", self.plan["plan_fingerprint"],
        )


class WorkflowCliTests(WorkflowEngineFixture):
    def test_cli_import_and_status_round_trip(self):
        run = self.create_run(key="cli-fixture")
        plan_path = os.path.join(self.temp.name, "plan.json")
        with open(plan_path, "w", encoding="utf-8") as handle:
            json.dump(self.plan, handle)
        script = os.path.join(SCRIPTS, "part_intelligence.py")
        command = [
            sys.executable, script, "--db", self.db, "workflow", "import",
            "--plan-json", plan_path, "--project-id", "PROJECT-F",
            "--revision-id", self.revision_id, "--idempotency-key", "cli-fixture",
            "--actor", "cli-test",
        ]
        imported = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True, timeout=30)
        self.assertEqual(imported.returncode, 0, msg=imported.stderr)
        self.assertEqual(json.loads(imported.stdout)["run_id"], run["run_id"])
        status = subprocess.run(
            [sys.executable, script, "--db", self.db, "workflow", "status",
             "--run-id", run["run_id"]],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=30,
        )
        self.assertEqual(status.returncode, 0, msg=status.stderr)
        self.assertEqual(json.loads(status.stdout)["state"], "WAITING_APPROVAL")


class WorkflowImportTests(WorkflowEngineFixture):
    def test_import_persists_run_and_task_dag(self):
        run = self.create_run()
        self.assertEqual(run["state"], "WAITING_APPROVAL")
        self.assertEqual(len(run["tasks"]), 2)
        self.assertEqual(run["plan_fingerprint"], self.plan["plan_fingerprint"])

    def test_idempotency_key_returns_same_run(self):
        first = self.create_run()
        second = self.create_run()
        self.assertEqual(first["run_id"], second["run_id"])

    def test_idempotency_key_conflict_rejects_different_plan(self):
        self.create_run()
        changed = make_plan()
        changed["tasks"][0]["title"] = "Changed title"
        changed.pop("plan_fingerprint")
        changed["plan_fingerprint"] = stable_fingerprint(changed)
        from swwb_core.revisions import RevisionManager
        revision = RevisionManager(self.store).create_revision(
            "PROJECT-F",
            {"design_workflow_plan_fingerprint": changed["plan_fingerprint"],
             "design_input_fingerprint": changed["design_input_fingerprint"]},
            "Changed plan baseline",
        )
        RevisionManager(self.store).freeze(revision["revision_id"])
        with self.assertRaises(WorkflowError) as caught:
            self.engine.create_run(changed, "PROJECT-F", revision["revision_id"],
                                   "test-author", "idem-1")
        self.assertEqual(caught.exception.code, "WORKFLOW_IDEMPOTENCY_CONFLICT")

    def test_plan_tampering_is_rejected(self):
        changed = make_plan()
        changed["tasks"][0]["title"] = "Tampered"
        with self.assertRaises(WorkflowError) as caught:
            self.create_run(changed)
        self.assertEqual(caught.exception.code, "WORKFLOW_PLAN_FINGERPRINT_MISMATCH")

    def test_frozen_revision_must_bind_exact_plan_fingerprint(self):
        other_store = WorkbenchStore(os.path.join(self.temp.name, "other.sqlite3"))
        try:
            created = ProjectManager(other_store).create_project(
                "PROJECT-OTHER", "Other", os.path.join(self.temp.name, "other-workspace"),
                initial_baseline={},
            )
            from swwb_core.revisions import RevisionManager
            RevisionManager(other_store).freeze(created["revision"]["revision_id"])
            engine = WorkflowEngine(other_store)
            with self.assertRaises(WorkflowError) as caught:
                engine.create_run(self.plan, "PROJECT-OTHER",
                                  created["revision"]["revision_id"], "actor", "key")
            self.assertEqual(caught.exception.code, "WORKFLOW_BASELINE_PLAN_BINDING_REQUIRED")
        finally:
            other_store.close()

    def test_task_dependency_cycle_is_rejected(self):
        changed = make_plan()
        changed["tasks"][0]["depends_on"] = ["bracket.build"]
        changed.pop("plan_fingerprint")
        changed["plan_fingerprint"] = stable_fingerprint(changed)
        with self.assertRaises(WorkflowError) as caught:
            self.create_run(changed)
        self.assertEqual(caught.exception.code, "WORKFLOW_TASK_DEPENDENCY_CYCLE")

    def test_only_plan_only_state_can_be_imported(self):
        changed = make_plan()
        changed["execution_state"] = "SUCCEEDED"
        changed.pop("plan_fingerprint")
        changed["plan_fingerprint"] = stable_fingerprint(changed)
        with self.assertRaises(WorkflowError) as caught:
            self.create_run(changed)
        self.assertEqual(caught.exception.code, "WORKFLOW_PLAN_STATE_INVALID")

    def test_cad_mutation_task_cannot_bypass_approval(self):
        changed = make_plan()
        changed["tasks"][0]["kind"] = "EXECUTE_FEATURE_GRAPH"
        changed["tasks"][0]["approval_required"] = False
        changed.pop("plan_fingerprint")
        changed["plan_fingerprint"] = stable_fingerprint(changed)
        with self.assertRaises(WorkflowError) as caught:
            self.create_run(changed)
        self.assertEqual(caught.exception.code, "WORKFLOW_MUTATION_APPROVAL_REQUIRED")


class WorkflowExecutionTests(WorkflowEngineFixture):
    def test_approval_and_dependency_gates_control_claim_order(self):
        run = self.create_run()
        self.assertIsNone(self.engine.claim_task(run["run_id"], "worker-1"))
        self.approve(run["run_id"], "base.build")
        first = self.engine.claim_task(run["run_id"], "worker-1")
        self.assertEqual(first["task_id"], "base.build")
        self.assertEqual(first["execution_state"], "CLAIMED_NOT_EXECUTED")
        self.approve(run["run_id"], "bracket.build")
        self.assertIsNone(self.engine.claim_task(run["run_id"], "worker-2"))
        self.engine.complete_task(
            run["run_id"], first["task_id"], first["attempt_id"],
            first["lease_token"], {"artifact": "base.sldprt", "hash": "sha256:base"},
            "worker-1",
        )
        second = self.engine.claim_task(run["run_id"], "worker-2")
        self.assertEqual(second["task_id"], "bracket.build")

    def test_wrong_lease_token_cannot_complete_task(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker")
        with self.assertRaises(WorkflowError) as caught:
            self.engine.complete_task(run["run_id"], claim["task_id"],
                                      claim["attempt_id"], "wrong-token", {}, "worker")
        self.assertEqual(caught.exception.code, "WORKFLOW_LEASE_TOKEN_INVALID")

    def test_lease_can_be_renewed_with_current_fencing_token(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker", lease_seconds=10)
        renewed = self.engine.renew_lease(
            run["run_id"], claim["task_id"], claim["attempt_id"],
            claim["lease_token"], "worker", lease_seconds=60,
        )
        self.assertTrue(renewed["lease_renewed"])
        self.assertGreater(renewed["lease_expires_at"], claim["lease_expires_at"])
        result = self.engine.complete_task(
            run["run_id"], claim["task_id"], claim["attempt_id"],
            claim["lease_token"], {"hash": "sha256:ok"}, "worker",
        )
        self.assertEqual(result["tasks"][0]["state"], "SUCCEEDED")

    def test_successful_completion_is_idempotent_for_same_output(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker")
        output = {"artifact": "base.sldprt", "hash": "sha256:base"}
        first = self.engine.complete_task(run["run_id"], claim["task_id"],
                                          claim["attempt_id"], claim["lease_token"],
                                          output, "worker")
        second = self.engine.complete_task(run["run_id"], claim["task_id"],
                                           claim["attempt_id"], claim["lease_token"],
                                           output, "worker")
        self.assertEqual(first["state"], second["state"])
        with self.assertRaises(WorkflowError):
            self.engine.complete_task(run["run_id"], claim["task_id"],
                                      claim["attempt_id"], claim["lease_token"],
                                      {"different": True}, "worker")

    def test_retry_requires_explicit_operator_action_and_fresh_approval(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker")
        self.engine.fail_task(run["run_id"], claim["task_id"], claim["attempt_id"],
                              claim["lease_token"], {"code": "TEMP"},
                              "worker", retryable=True)
        self.assertIsNone(self.engine.claim_task(run["run_id"], "worker"))
        self.engine.retry_task(run["run_id"], "base.build", "operator", "Retry after inspection")
        self.assertIsNone(self.engine.claim_task(run["run_id"], "worker"))
        self.approve(run["run_id"], "base.build", attempt=2)
        retry = self.engine.claim_task(run["run_id"], "worker")
        self.assertEqual(retry["attempt_number"], 2)

    def test_final_failure_blocks_downstream_tasks(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker")
        result = self.engine.fail_task(run["run_id"], claim["task_id"],
                                       claim["attempt_id"], claim["lease_token"],
                                       {"code": "BAD_GEOMETRY"}, "worker", retryable=False)
        states = {task["task_id"]: task["state"] for task in result["tasks"]}
        self.assertEqual(states["bracket.build"], "BLOCKED")
        self.assertEqual(result["state"], "FAILED")


class WorkflowRecoveryTests(WorkflowEngineFixture):
    def test_expired_lease_becomes_unknown_outcome_not_auto_retried(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker", lease_seconds=10)
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30)
        recovered = self.engine.recover_expired_leases(run["run_id"], now=future)
        self.assertEqual(recovered["reconciliation_required"], ["base.build"])
        self.assertEqual(recovered["run_state"], "NEEDS_RECONCILIATION")
        self.assertIsNone(self.engine.claim_task(run["run_id"], "worker-2"))

    def test_reconcile_not_executed_requires_evidence_and_fresh_approval(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker", lease_seconds=10)
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30)
        self.engine.recover_expired_leases(run["run_id"], now=future)
        with self.assertRaises(WorkflowError):
            self.engine.reconcile_attempt(run["run_id"], "base.build", claim["attempt_id"],
                                          "NOT_EXECUTED", "operator", "", "checked")
        result = self.engine.reconcile_attempt(
            run["run_id"], "base.build", claim["attempt_id"], "NOT_EXECUTED",
            "operator", "inspection://evidence-001", "Verified no CAD mutation occurred",
        )
        self.assertEqual(result["state"], "WAITING_APPROVAL")
        self.assertIsNone(self.engine.claim_task(run["run_id"], "worker-2"))
        self.approve(run["run_id"], "base.build", attempt=2)
        next_claim = self.engine.claim_task(run["run_id"], "worker-2")
        self.assertEqual(next_claim["attempt_number"], 2)

    def test_reconcile_success_records_evidence_and_unblocks_next_task(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        claim = self.engine.claim_task(run["run_id"], "worker", lease_seconds=10)
        future = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30)
        self.engine.recover_expired_leases(run["run_id"], now=future)
        result = self.engine.reconcile_attempt(
            run["run_id"], "base.build", claim["attempt_id"], "SUCCEEDED",
            "operator", "inspection://evidence-002", "Verified output file and geometry",
        )
        self.assertEqual(result["tasks"][0]["state"], "SUCCEEDED")
        self.approve(run["run_id"], "bracket.build")
        next_claim = self.engine.claim_task(run["run_id"], "worker-2")
        self.assertEqual(next_claim["task_id"], "bracket.build")

    def test_event_log_is_append_only_and_ordered(self):
        run = self.create_run()
        self.approve(run["run_id"], "base.build")
        events = self.engine.list_events(run["run_id"])
        sequences = [item["sequence"] for item in events]
        self.assertEqual(sequences, sorted(sequences))
        self.assertIn("TASK_APPROVED", [item["event_type"] for item in events])


if __name__ == "__main__":
    unittest.main()
