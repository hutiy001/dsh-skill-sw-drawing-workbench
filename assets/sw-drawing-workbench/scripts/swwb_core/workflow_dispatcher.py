"""Bridge approved D3-F task attempts to isolated SolidWorks workers.

Only task kinds with a registered, reviewed handler are dispatched. The initial
D3-G handler wraps the repository's native assembly builder. Feature Graph and
PartForge handlers are deliberately not inferred or silently substituted.
"""
from __future__ import absolute_import

import datetime
import os

from .worker_protocol import WorkerProtocolError, create_worker_request
from .worker_supervisor import WorkerSupervisorError


class WorkflowWorkerAdapter(object):
    SUPPORTED_TASKS = {
        "BUILD_ASSEMBLY_RECIPE": "build_assembly_recipe",
        "BUILD_FEATURE_GRAPH_PART": "build_feature_graph_part",
        "VALIDATE_ASSEMBLY_QUALITY": "validate_assembly_quality",
        "PLAN_ASSEMBLY_REPAIRS": "plan_assembly_repairs",
        "EXECUTE_ASSEMBLY_REPAIR": "execute_assembly_repair",
        "PLAN_ENGINEERING_DRAWING": "plan_engineering_drawing",
        "VERIFY_ENGINEERING_DRAWING_DELIVERY": "verify_engineering_drawing_delivery",
        "ANALYZE_REVISION_IMPACT": "analyze_revision_impact",
        "CREATE_REVISION_BASELINE": "create_revision_baseline",
    }

    def __init__(self, store, engine, supervisor, worker_id):
        self.store = store
        self.engine = engine
        self.supervisor = supervisor
        self.worker_id = worker_id

    def _fail_claim(self, run_id, claim, code, message, retryable=False):
        return self.engine.fail_task(
            run_id, claim["task_id"], claim["attempt_id"],
            claim["lease_token"], {"code": code, "message": message},
            self.worker_id, retryable=retryable,
        )

    def execute_claimed_task(self, run_id, claim):
        """Execute a claim returned by WorkflowEngine.claim_task exactly once."""
        if not isinstance(claim, dict) or not claim.get("attempt_id"):
            raise ValueError("A live D3-F task claim is required")
        if claim.get("worker_id") and claim["worker_id"] != self.worker_id:
            raise ValueError("Claim belongs to a different worker identity")
        task_id = claim["task_id"]
        run = self.engine.get_run(run_id)
        task_plan = next((item for item in run["plan"].get("tasks", [])
                          if item.get("task_id") == task_id), None)
        if not task_plan:
            return {
                "transport_state": "NOT_STARTED", "outcome_unknown": False,
                "workflow": self._fail_claim(
                    run_id, claim, "WORKFLOW_TASK_PLAN_MISSING",
                    "Claimed task is missing from the immutable workflow plan",
                ),
            }
        expected_operation = self.SUPPORTED_TASKS.get(task_plan.get("kind"))
        worker_request = task_plan.get("worker_request")
        if not expected_operation or not isinstance(worker_request, dict):
            return {
                "transport_state": "NOT_STARTED", "outcome_unknown": False,
                "workflow": self._fail_claim(
                    run_id, claim, "WORKER_TASK_HANDLER_UNAVAILABLE",
                    "No D3-G worker handler is registered for task kind: "
                    + str(task_plan.get("kind")),
                ),
            }
        if worker_request.get("operation") != expected_operation:
            return {
                "transport_state": "NOT_STARTED", "outcome_unknown": False,
                "workflow": self._fail_claim(
                    run_id, claim, "WORKER_OPERATION_TASK_MISMATCH",
                    "Task kind does not match the registered worker operation",
                ),
            }

        approval = None
        if task_plan.get("approval_required") or task_plan.get("kind") == "EXECUTE_ASSEMBLY_REPAIR":
            required_fingerprint = self.engine.required_approval_fingerprint(run_id, task_id)
            if required_fingerprint is not None:
                approval_sql = (
                    "SELECT * FROM workflow_approvals WHERE run_id=? AND task_id=? "
                    "AND attempt_number=? AND decision='APPROVED' AND plan_fingerprint=? "
                )
                if task_plan.get("kind") == "EXECUTE_ASSEMBLY_REPAIR":
                    approval_sql += "AND independent_engineer_review=1 "
                approval_sql += "ORDER BY created_at DESC LIMIT 1"
                approval = self.store.connection.execute(
                    approval_sql, (run_id, task_id, claim["attempt_number"], required_fingerprint),
                ).fetchone()
            if required_fingerprint is not None and not approval:
                return {
                    "transport_state": "NOT_STARTED", "outcome_unknown": False,
                    "workflow": self._fail_claim(
                        run_id, claim, "WORKFLOW_APPROVAL_RECORD_MISSING",
                        "D3-F claim has no matching approval record",
                    ),
                }

        payload = dict(worker_request.get("payload") or {})
        if task_plan.get("kind") == "EXECUTE_ASSEMBLY_REPAIR":
            base_output = payload.get("output_path")
            base_report = payload.get("post_quality_report_path")
            if not isinstance(base_output, str) or not isinstance(base_report, str):
                return {
                    "transport_state": "NOT_STARTED", "outcome_unknown": False,
                    "workflow": self._fail_claim(
                        run_id, claim, "WORKFLOW_REPAIR_OUTPUT_PATHS_MISSING",
                        "G6.3 repair task must reserve output and post-check report paths",
                    ),
                }
            attempt_dir = "attempt-%04d" % claim["attempt_number"]
            output_dir = os.path.join(os.path.dirname(base_output), attempt_dir)
            payload["output_path"] = os.path.join(output_dir, os.path.basename(base_output))
            payload["post_quality_report_path"] = os.path.join(
                output_dir, "review", os.path.basename(base_report))
            deps = task_plan.get("depends_on") or []
            dep = next((item for item in run.get("tasks", [])
                        if item.get("task_id") == deps[0]), None) if len(deps) == 1 else None
            plan_output = (dep or {}).get("output") or {}
            dynamic_plan = plan_output.get("plan") or {}
            artifact = plan_output.get("artifact") or {}
            if (not isinstance(dynamic_plan, dict)
                    or not isinstance(dynamic_plan.get("plan_fingerprint"), str)):
                return {
                    "transport_state": "NOT_STARTED", "outcome_unknown": False,
                    "workflow": self._fail_claim(
                        run_id, claim, "WORKFLOW_REPAIR_PLAN_OUTPUT_MISSING",
                        "The completed G6 planner task has no dynamic repair plan",
                    ),
                }
            payload["expected_repair_plan_fingerprint"] = dynamic_plan["plan_fingerprint"]
            payload["expected_repair_plan_artifact_sha256"] = artifact.get("sha256")
        payload["workflow_context"] = {
            "run_id": run_id, "task_id": task_id,
            "attempt_id": claim["attempt_id"],
            "attempt_number": claim["attempt_number"],
            "worker_id": self.worker_id,
            "input_fingerprint": claim["input_fingerprint"],
        }
        if approval:
            payload["approval"] = {
                "approved": True,
                "approval_ref": approval["approval_id"],
                "reviewer": approval["actor"],
                "reason": approval["reason"],
                "plan_fingerprint": approval["plan_fingerprint"],
                "attempt_number": approval["attempt_number"],
                "independent_engineer": bool(approval["independent_engineer_review"]),
            }
        try:
            remaining = (
                datetime.datetime.fromisoformat(claim["lease_expires_at"])
                - datetime.datetime.now(datetime.timezone.utc)
            ).total_seconds()
            timeout_seconds = min(600.0, remaining - 5.0)
            if timeout_seconds < 1.0:
                self.engine.recover_expired_leases(run_id, self.worker_id)
                return {
                    "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
                    "error": {"code": "WORKFLOW_LEASE_NEAR_EXPIRY",
                              "message": "Insufficient lease time remains to start the worker"},
                }
            timeout_ms = min(600000, max(1000, int(timeout_seconds * 1000)))
            request = create_worker_request(
                expected_operation, payload, timeout_ms=timeout_ms,
            )
            transport = self.supervisor.execute(request, timeout_seconds)
        except (WorkerSupervisorError, WorkerProtocolError) as exc:
            return {
                "transport_state": "NOT_STARTED", "outcome_unknown": False,
                "workflow": self._fail_claim(
                    run_id, claim, exc.code, str(exc), retryable=False,
                ),
            }

        if transport.get("outcome_unknown"):
            # Keep the attempt RUNNING. D3-F lease recovery will convert it to
            # NEEDS_RECONCILIATION after expiry; never mark it retryable here.
            return {
                "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
                "attempt_id": claim["attempt_id"],
                "lease_expires_at": claim["lease_expires_at"],
                "error": transport.get("error", {}),
            }

        if transport.get("transport_state") != "COMPLETED":
            workflow = self._fail_claim(
                run_id, claim, "WORKER_NOT_STARTED",
                str(transport.get("error", {}).get("message", "Worker did not start")),
                retryable=True,
            )
            return dict(transport, workflow=workflow)

        response = transport.get("response") or {}
        status = response.get("status")
        if status == "SUCCEEDED":
            workflow = self.engine.complete_task(
                run_id, task_id, claim["attempt_id"], claim["lease_token"],
                response.get("result") or {}, self.worker_id,
            )
        elif status == "BLOCKED":
            workflow = self._fail_claim(
                run_id, claim,
                (response.get("error") or {}).get("code", "WORKER_BLOCKED"),
                (response.get("error") or {}).get("message", "Worker precondition blocked"),
                retryable=True,
            )
        else:
            workflow = self._fail_claim(
                run_id, claim,
                (response.get("error") or {}).get("code", "WORKER_FAILED"),
                (response.get("error") or {}).get("message", "Worker operation failed"),
                retryable=False,
            )
        return dict(transport, workflow=workflow)
