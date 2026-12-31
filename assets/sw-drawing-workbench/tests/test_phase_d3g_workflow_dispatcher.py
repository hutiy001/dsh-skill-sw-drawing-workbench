"""D3-G workflow-to-worker bridge tests using a fake transport (no CAD host)."""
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


def build_recipe_plan():
    plan = {
        "plan_schema": "swwb.design-workflow-plan.v1",
        "design_id": "fixture-native-assembly",
        "design_input_fingerprint": "sha256:fixture-input",
        "component_order": [],
        "components": [],
        "tasks": [{
            "task_id": "assembly.native-build",
            "component_id": "assembly",
            "kind": "BUILD_ASSEMBLY_RECIPE",
            "title": "Build native assembly from approved recipe",
            "depends_on": [],
            "approval_required": True,
            "worker_request": {
                "operation": "build_assembly_recipe",
                "payload": {
                    "recipe_path": "C:/fixture/recipe.json",
                    "output_path": "C:/fixture/out.SLDASM",
                    "allowed_roots": ["C:/fixture"],
                },
            },
        }],
        "approval_policy": {"require_approval_before_cad_mutation": True},
        "execution_state": "PLAN_ONLY",
        "machine_validation_state": "MACHINE_VALIDATION_PENDING",
    }
    plan["plan_fingerprint"] = stable_fingerprint(plan)
    return plan


class FakeSupervisor(object):
    def __init__(self, transport):
        self.transport = transport
        self.request = None

    def execute(self, request, timeout_seconds=None):
        self.request = request
        return self.transport


class WorkflowWorkerAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = WorkbenchStore(os.path.join(self.temp.name, "state.sqlite3"))
        self.plan = build_recipe_plan()
        self.baseline = {
            "design_workflow_plan_fingerprint": self.plan["plan_fingerprint"],
            "design_input_fingerprint": self.plan["design_input_fingerprint"],
        }
        project = ProjectManager(self.store).create_project(
            "PROJECT-G", "D3-G bridge fixture",
            os.path.join(self.temp.name, "workspace"),
            initial_baseline=self.baseline,
        )
        self.revision_id = project["revision"]["revision_id"]
        RevisionManager(self.store).freeze(self.revision_id)
        self.engine = WorkflowEngine(self.store)
        self.run = self.engine.create_run(
            self.plan, "PROJECT-G", self.revision_id, "fixture", "d3g-idem",
        )
        self.engine.approve_task(
            self.run["run_id"], "assembly.native-build", "reviewer",
            "Approved the exact recipe and output location", "APPROVED",
            self.plan["plan_fingerprint"],
        )
        self.claim = self.engine.claim_task(self.run["run_id"], "worker-g", 300)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_approved_claim_passes_database_approval_to_worker_and_completes(self):
        response = {
            "protocol_version": "1.0", "message_type": "RESPONSE",
            "request_id": "fixture-response", "status": "SUCCEEDED",
            "result": {"artifact": {"path": "C:/fixture/out.SLDASM",
                                    "sha256": "sha256:fixture",
                                    "saved_verified": True}},
        }
        transport = {"transport_state": "COMPLETED", "outcome_unknown": False,
                     "process_exit_code": 0, "response": response}
        supervisor = FakeSupervisor(transport)
        adapter = WorkflowWorkerAdapter(
            self.store, self.engine, supervisor, "worker-g",
        )
        result = adapter.execute_claimed_task(self.run["run_id"], self.claim)
        self.assertEqual(result["workflow"]["tasks"][0]["state"], "SUCCEEDED")
        self.assertEqual(supervisor.request["operation"], "build_assembly_recipe")
        approval = supervisor.request["payload"]["approval"]
        self.assertTrue(approval["approved"])
        self.assertEqual(approval["reviewer"], "reviewer")
        self.assertEqual(approval["plan_fingerprint"], self.plan["plan_fingerprint"])
        self.assertEqual(approval["attempt_number"], 1)
        context = supervisor.request["payload"]["workflow_context"]
        self.assertEqual(context["run_id"], self.run["run_id"])
        self.assertEqual(context["task_id"], self.claim["task_id"])
        self.assertEqual(context["attempt_id"], self.claim["attempt_id"])
        self.assertEqual(context["worker_id"], "worker-g")
        self.assertEqual(context["input_fingerprint"], self.claim["input_fingerprint"])

    def test_unknown_worker_outcome_keeps_attempt_unresolved(self):
        supervisor = FakeSupervisor({
            "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
            "error": {"code": "WORKER_TIMEOUT", "message": "Timed out"},
        })
        adapter = WorkflowWorkerAdapter(
            self.store, self.engine, supervisor, "worker-g",
        )
        result = adapter.execute_claimed_task(self.run["run_id"], self.claim)
        self.assertTrue(result["outcome_unknown"])
        state = self.engine.get_run(self.run["run_id"])["tasks"][0]["state"]
        self.assertEqual(state, "RUNNING")

    def test_native_assembly_build_cannot_be_imported_without_approval(self):
        plan = dict(self.plan)
        plan["tasks"] = [dict(self.plan["tasks"][0], approval_required=False)]
        plan.pop("plan_fingerprint")
        plan["plan_fingerprint"] = stable_fingerprint(plan)
        revision = RevisionManager(self.store).create_revision(
            "PROJECT-G", {
                "design_workflow_plan_fingerprint": plan["plan_fingerprint"],
                "design_input_fingerprint": plan["design_input_fingerprint"],
            }, "Missing assembly approval fixture",
        )
        RevisionManager(self.store).freeze(revision["revision_id"])
        with self.assertRaises(WorkflowError) as caught:
            self.engine.create_run(
                plan, "PROJECT-G", revision["revision_id"], "fixture",
                "d3g-no-approval",
            )
        self.assertEqual(caught.exception.code, "WORKFLOW_MUTATION_APPROVAL_REQUIRED")

    def test_unregistered_task_kind_fails_closed_without_worker_launch(self):
        # Replace the task's worker request with an unsupported operation in a
        # second independently baselined run.
        plan = dict(self.plan)
        plan["tasks"] = [dict(self.plan["tasks"][0], kind="EXECUTE_FEATURE_GRAPH")]
        plan.pop("plan_fingerprint")
        plan["plan_fingerprint"] = stable_fingerprint(plan)
        revision = RevisionManager(self.store).create_revision(
            "PROJECT-G", {
                "design_workflow_plan_fingerprint": plan["plan_fingerprint"],
                "design_input_fingerprint": plan["design_input_fingerprint"],
            }, "Unsupported handler fixture",
        )
        RevisionManager(self.store).freeze(revision["revision_id"])
        run = self.engine.create_run(
            plan, "PROJECT-G", revision["revision_id"], "fixture", "d3g-unsupported",
        )
        self.engine.approve_task(
            run["run_id"], "assembly.native-build", "reviewer",
            "Fixture approval", "APPROVED", plan["plan_fingerprint"],
        )
        claim = self.engine.claim_task(run["run_id"], "worker-g", 300)
        supervisor = FakeSupervisor({"transport_state": "COMPLETED"})
        adapter = WorkflowWorkerAdapter(
            self.store, self.engine, supervisor, "worker-g",
        )
        result = adapter.execute_claimed_task(run["run_id"], claim)
        self.assertEqual(result["workflow"]["tasks"][0]["state"], "FAILED_FINAL")
        self.assertIsNone(supervisor.request)


if __name__ == "__main__":
    unittest.main()
