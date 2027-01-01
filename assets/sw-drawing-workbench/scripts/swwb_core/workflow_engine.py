"""Persistent, approval-gated workflow execution and crash recovery.

This engine persists task state and leases. It deliberately does not execute CAD
operations: callers supply task handlers and must report a known outcome. An
expired lease is treated as an unknown external outcome and requires operator
reconciliation before the task can run again.
"""
from __future__ import absolute_import

import copy
import datetime
import json
import os
import uuid

from .protocol import stable_fingerprint
from .store import json_dumps, utc_now

RUN_STATES = {
    "READY", "WAITING_APPROVAL", "RUNNING", "BLOCKED",
    "NEEDS_RECONCILIATION", "SUCCEEDED", "FAILED", "CANCELLED",
}
TASK_STATES = {
    "PENDING_APPROVAL", "PENDING", "RUNNING", "SUCCEEDED",
    "FAILED_RETRYABLE", "FAILED_FINAL", "NEEDS_RECONCILIATION",
    "REJECTED", "BLOCKED", "CANCELLED",
}
TERMINAL_TASK_STATES = {"SUCCEEDED", "FAILED_FINAL", "REJECTED", "BLOCKED", "CANCELLED"}


class WorkflowError(ValueError):
    def __init__(self, code, message, details=None):
        ValueError.__init__(self, message)
        self.code = code
        self.details = details or {}


def _error(code, message, details=None):
    raise WorkflowError(code, message, details)


def _now_dt():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


def _decode(value, default=None):
    try:
        return json.loads(value) if value else copy.deepcopy(default)
    except (TypeError, ValueError):
        return copy.deepcopy(default)


def _validate_plan(plan):
    if not isinstance(plan, dict) or plan.get("plan_schema") != "swwb.design-workflow-plan.v1":
        _error("WORKFLOW_PLAN_INVALID", "Unsupported or missing design workflow plan schema")
    if plan.get("execution_state") != "PLAN_ONLY" or plan.get("machine_validation_state") != "MACHINE_VALIDATION_PENDING":
        _error("WORKFLOW_PLAN_STATE_INVALID",
               "Imported plans must remain PLAN_ONLY / MACHINE_VALIDATION_PENDING")
    claimed = plan.get("plan_fingerprint")
    body = dict(plan)
    body.pop("plan_fingerprint", None)
    actual = stable_fingerprint(body)
    if not isinstance(claimed, str) or claimed != actual:
        _error("WORKFLOW_PLAN_FINGERPRINT_MISMATCH",
               "Plan fingerprint does not match the supplied plan")
    tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        _error("WORKFLOW_TASKS_REQUIRED", "Plan must contain at least one task")
    by_id = {}
    for item in tasks:
        if not isinstance(item, dict):
            _error("WORKFLOW_TASK_INVALID", "Each task must be an object")
        task_id = item.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip() or task_id in by_id:
            _error("WORKFLOW_TASK_ID_INVALID", "Task IDs must be non-empty and unique")
        if not isinstance(item.get("kind"), str) or not item["kind"].strip():
            _error("WORKFLOW_TASK_KIND_REQUIRED", "Each task requires a kind")
        if not isinstance(item.get("approval_required"), bool):
            _error("WORKFLOW_TASK_APPROVAL_INVALID",
                   "approval_required must be an explicit boolean")
        mutation_kinds = {
            "COPY_SOURCE_TO_PROJECT", "ADAPT_FEATURES", "EXECUTE_FEATURE_GRAPH",
            "GENERATE_PARTFORGE_STEP", "CONVERT_TO_NATIVE_PART",
            "REGISTER_ASSET_UNVERIFIED", "BUILD_ASSEMBLY_RECIPE",
            "BUILD_FEATURE_GRAPH_PART",
        }
        if item["kind"] in mutation_kinds and not item["approval_required"]:
            _error("WORKFLOW_MUTATION_APPROVAL_REQUIRED",
                   "CAD-affecting or asset-registration tasks must require approval",
                   {"task_id": task_id, "kind": item["kind"]})
        if item["kind"] == "EXECUTE_ASSEMBLY_REPAIR":
            if item["approval_required"] is not False:
                _error("WORKFLOW_DYNAMIC_REPAIR_APPROVAL_INVALID",
                       "G6.3 repair execution uses runtime-plan approval, not static workflow approval",
                       {"task_id": task_id})
            repair_deps = item.get("depends_on", [])
            if not isinstance(repair_deps, list) or len(repair_deps) != 1:
                _error("WORKFLOW_REPAIR_DEPENDENCY_INVALID",
                       "G6.3 repair execution must depend on exactly one G6 plan task")
            worker_request = item.get("worker_request")
            if (not isinstance(worker_request, dict)
                    or worker_request.get("operation") != "execute_assembly_repair"):
                _error("WORKFLOW_REPAIR_HANDLER_INVALID",
                       "G6.3 repair task must use the registered execute_assembly_repair operation")
        deps = item.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(x, str) for x in deps):
            _error("WORKFLOW_TASK_DEPENDENCIES_INVALID", "Task depends_on must be a list of IDs")
        if len(deps) != len(set(deps)) or task_id in deps:
            _error("WORKFLOW_TASK_DEPENDENCIES_INVALID", "Task dependencies must be unique and non-self")
        by_id[task_id] = item
    incoming = {key: set(item.get("depends_on", [])) for key, item in by_id.items()}
    for key, deps in incoming.items():
        missing = deps - set(by_id)
        if missing:
            _error("WORKFLOW_TASK_DEPENDENCY_MISSING",
                   "Task references unknown dependencies",
                   {"task_id": key, "missing": sorted(missing)})
    ready = sorted(key for key, deps in incoming.items() if not deps)
    order = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for key in sorted(incoming):
            if current in incoming[key]:
                incoming[key].remove(current)
                if not incoming[key] and key not in order and key not in ready:
                    ready.append(key)
                    ready.sort()
    if len(order) != len(by_id):
        _error("WORKFLOW_TASK_DEPENDENCY_CYCLE", "Task dependency graph contains a cycle")
    return by_id


class WorkflowEngine(object):
    """SQLite-backed state machine with idempotent import and fenced task leases."""

    def __init__(self, store, default_lease_seconds=300):
        self.store = store
        self.default_lease_seconds = int(default_lease_seconds)
        if self.default_lease_seconds < 10 or self.default_lease_seconds > 3600:
            _error("WORKFLOW_LEASE_INVALID", "Default lease must be between 10 and 3600 seconds")
        self._initialize()

    def _initialize(self):
        with self.store.transaction():
            self.store.connection.executescript("""
                CREATE TABLE IF NOT EXISTS workflow_runs (
                    run_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(project_id),
                    revision_id TEXT NOT NULL REFERENCES revisions(revision_id),
                    plan_fingerprint TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL CHECK(state IN
                        ('READY','WAITING_APPROVAL','RUNNING','BLOCKED',
                         'NEEDS_RECONCILIATION','SUCCEEDED','FAILED','CANCELLED')),
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_workflow_runs_project
                    ON workflow_runs(project_id, revision_id, created_at);
                CREATE TABLE IF NOT EXISTS workflow_tasks (
                    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE CASCADE,
                    task_id TEXT NOT NULL,
                    component_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    depends_on_json TEXT NOT NULL,
                    approval_required INTEGER NOT NULL CHECK(approval_required IN (0,1)),
                    state TEXT NOT NULL CHECK(state IN
                        ('PENDING_APPROVAL','PENDING','RUNNING','SUCCEEDED',
                         'FAILED_RETRYABLE','FAILED_FINAL','NEEDS_RECONCILIATION',
                         'REJECTED','BLOCKED','CANCELLED')),
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    active_attempt_id TEXT,
                    output_json TEXT NOT NULL DEFAULT '{}',
                    error_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(run_id, task_id)
                );
                CREATE INDEX IF NOT EXISTS idx_workflow_tasks_state
                    ON workflow_tasks(run_id, state, task_id);
                CREATE TABLE IF NOT EXISTS workflow_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    worker_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    lease_expires_at TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN
                        ('RUNNING','SUCCEEDED','FAILED_RETRYABLE','FAILED_FINAL',
                         'OUTCOME_UNKNOWN','RECONCILED_SUCCEEDED',
                         'RECONCILED_NOT_EXECUTED','RECONCILED_FAILED')),
                    input_fingerprint TEXT NOT NULL,
                    output_fingerprint TEXT,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error_json TEXT NOT NULL DEFAULT '{}',
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    UNIQUE(run_id, task_id, attempt_number),
                    FOREIGN KEY(run_id, task_id) REFERENCES workflow_tasks(run_id, task_id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_workflow_attempts_task
                    ON workflow_attempts(run_id, task_id, attempt_number);
                CREATE TABLE IF NOT EXISTS workflow_approvals (
                    approval_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    plan_fingerprint TEXT NOT NULL,
                    decision TEXT NOT NULL CHECK(decision IN ('APPROVED','REJECTED')),
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(run_id, task_id) REFERENCES workflow_tasks(run_id, task_id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_workflow_approvals_task
                    ON workflow_approvals(run_id, task_id, attempt_number, created_at);
                CREATE TABLE IF NOT EXISTS workflow_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE CASCADE,
                    task_id TEXT,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_workflow_events_run
                    ON workflow_events(run_id, sequence);
            """)
            approval_columns = {
                row["name"] for row in self.store.connection.execute(
                    "PRAGMA table_info(workflow_approvals)"
                ).fetchall()
            }
            if "independent_engineer_review" not in approval_columns:
                self.store.connection.execute(
                    "ALTER TABLE workflow_approvals ADD COLUMN independent_engineer_review INTEGER NOT NULL DEFAULT 0"
                )

    def _event(self, run_id, task_id, event_type, actor, payload):
        event_id = "WFE-" + uuid.uuid4().hex
        now = utc_now()
        self.store.connection.execute(
            "INSERT INTO workflow_events(event_id,run_id,task_id,event_type,actor,payload_json,occurred_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (event_id, run_id, task_id, event_type, actor, json_dumps(payload), now),
        )
        run = self.store.connection.execute(
            "SELECT project_id,revision_id FROM workflow_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if run:
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "WORKFLOW_" + event_type,
                run["project_id"], run["revision_id"], actor,
                {"run_id": run_id, "task_id": task_id, **payload},
            )

    def _refresh_run(self, run_id):
        pending = self.store.connection.execute(
            "SELECT * FROM workflow_tasks WHERE run_id=? "
            "AND state IN ('PENDING','PENDING_APPROVAL') ORDER BY task_id", (run_id,)
        ).fetchall()
        for task in pending:
            deps = _decode(task["depends_on_json"], [])
            if not deps:
                continue
            placeholders = ",".join("?" for _ in deps)
            dep_rows = self.store.connection.execute(
                "SELECT task_id,state FROM workflow_tasks WHERE run_id=? AND task_id IN (" +
                placeholders + ")", [run_id] + deps,
            ).fetchall()
            failed = [row["task_id"] for row in dep_rows
                      if row["state"] in ("FAILED_FINAL", "REJECTED", "BLOCKED", "CANCELLED")]
            if failed:
                self.store.connection.execute(
                    "UPDATE workflow_tasks SET state='BLOCKED',updated_at=? "
                    "WHERE run_id=? AND task_id=?",
                    (utc_now(), run_id, task["task_id"]),
                )
                self._event(run_id, task["task_id"], "TASK_BLOCKED", "workflow-engine",
                            {"failed_dependencies": sorted(failed)})
        rows = self.store.connection.execute(
            "SELECT state FROM workflow_tasks WHERE run_id=?", (run_id,)
        ).fetchall()
        states = [row["state"] for row in rows]
        if not states:
            state = "BLOCKED"
        elif "NEEDS_RECONCILIATION" in states:
            state = "NEEDS_RECONCILIATION"
        elif "RUNNING" in states:
            state = "RUNNING"
        elif all(item == "SUCCEEDED" for item in states):
            state = "SUCCEEDED"
        elif any(item == "PENDING_APPROVAL" for item in states):
            state = "WAITING_APPROVAL"
        elif any(item == "PENDING" for item in states):
            state = "READY"
        elif any(item in ("FAILED_FINAL", "FAILED_RETRYABLE", "REJECTED") for item in states):
            state = "FAILED"
        elif any(item == "BLOCKED" for item in states):
            state = "BLOCKED"
        elif all(item == "CANCELLED" for item in states):
            state = "CANCELLED"
        else:
            state = "BLOCKED"
        self.store.connection.execute(
            "UPDATE workflow_runs SET state=?,updated_at=? WHERE run_id=?",
            (state, utc_now(), run_id),
        )
        return state

    def create_run(self, plan, project_id, revision_id, actor,
                   idempotency_key, run_id=None):
        by_id = _validate_plan(plan)
        if not all(isinstance(x, str) and x.strip()
                   for x in (project_id, revision_id, actor, idempotency_key)):
            _error("WORKFLOW_RUN_INPUT_INVALID",
                   "project_id, revision_id, actor and idempotency_key are required")
        project = self.store.get_row("projects", "project_id", project_id)
        revision = self.store.get_row("revisions", "revision_id", revision_id)
        if not project or not revision or revision["project_id"] != project_id:
            _error("WORKFLOW_PROJECT_REVISION_INVALID",
                   "The revision must exist and belong to the supplied project")
        if revision["status"] != "FROZEN":
            _error("WORKFLOW_BASELINE_NOT_FROZEN",
                   "Workflow runs require a frozen design baseline")
        baseline = _decode(revision["baseline_json"], {})
        expected = baseline.get("design_workflow_plan_fingerprint")
        if not expected:
            _error("WORKFLOW_BASELINE_PLAN_BINDING_REQUIRED",
                   "Frozen revision baseline must bind design_workflow_plan_fingerprint")
        if expected != plan["plan_fingerprint"]:
            _error("WORKFLOW_BASELINE_PLAN_MISMATCH",
                   "Plan fingerprint differs from the frozen revision baseline")
        design_input_fp = baseline.get("design_input_fingerprint")
        if design_input_fp and design_input_fp != plan.get("design_input_fingerprint"):
            _error("WORKFLOW_BASELINE_INPUT_MISMATCH",
                   "Plan design input fingerprint differs from the frozen revision baseline")
        run_id = run_id or "RUN-" + uuid.uuid4().hex[:16].upper()
        now = utc_now()
        existing_id = None
        with self.store.transaction():
            existing = self.store.connection.execute(
                "SELECT * FROM workflow_runs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if existing:
                if (existing["plan_fingerprint"] != plan["plan_fingerprint"]
                        or existing["project_id"] != project_id
                        or existing["revision_id"] != revision_id):
                    _error("WORKFLOW_IDEMPOTENCY_CONFLICT",
                           "Idempotency key was already used with a different plan or project baseline")
                existing_id = existing["run_id"]
            else:
                self.store.connection.execute(
                    "INSERT INTO workflow_runs(run_id,project_id,revision_id,plan_fingerprint,"
                    "plan_json,idempotency_key,state,created_by,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (run_id, project_id, revision_id, plan["plan_fingerprint"],
                     json_dumps(plan), idempotency_key, "READY", actor, now, now),
                )
                for task_id, item in by_id.items():
                    state = "PENDING_APPROVAL" if item.get("approval_required") else "PENDING"
                    self.store.connection.execute(
                        "INSERT INTO workflow_tasks(run_id,task_id,component_id,kind,title,"
                        "depends_on_json,approval_required,state,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (run_id, task_id, str(item.get("component_id") or ""),
                         item["kind"], str(item.get("title") or ""),
                         json_dumps(item.get("depends_on", [])),
                         1 if item.get("approval_required") else 0, state, now, now),
                    )
                self._event(run_id, None, "RUN_CREATED", actor, {
                    "plan_fingerprint": plan["plan_fingerprint"],
                    "task_count": len(by_id),
                    "idempotency_key": idempotency_key,
                })
                self._refresh_run(run_id)
        return self.get_run(existing_id or run_id)


    def get_run(self, run_id):
        row = self.store.connection.execute(
            "SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if not row:
            _error("WORKFLOW_RUN_NOT_FOUND", "Unknown workflow run: " + str(run_id))
        result = dict(row)
        result["plan"] = _decode(result.pop("plan_json"), {})
        result["tasks"] = self.list_tasks(run_id)
        return result

    def list_tasks(self, run_id):
        rows = self.store.connection.execute(
            "SELECT * FROM workflow_tasks WHERE run_id=? ORDER BY task_id", (run_id,)
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["depends_on"] = _decode(item.pop("depends_on_json"), [])
            item["output"] = _decode(item.pop("output_json"), {})
            item["error"] = _decode(item.pop("error_json"), {})
            result.append(item)
        return result

    def list_events(self, run_id, after_sequence=0, limit=500):
        rows = self.store.connection.execute(
            "SELECT * FROM workflow_events WHERE run_id=? AND sequence>? "
            "ORDER BY sequence LIMIT ?",
            (run_id, int(after_sequence), max(1, min(int(limit), 2000))),
        ).fetchall()
        return [dict(row, payload=_decode(row["payload_json"], {})) for row in rows]

    def _approval_fingerprint(self, run_id, task):
        """Bind repair execution approval to the dynamic G6 plan, not the static workflow."""
        if task["kind"] != "EXECUTE_ASSEMBLY_REPAIR":
            row = self.store.connection.execute(
                "SELECT plan_fingerprint FROM workflow_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            return row["plan_fingerprint"] if row else None
        deps = _decode(task["depends_on_json"], [])
        if len(deps) != 1:
            _error("WORKFLOW_REPAIR_DEPENDENCY_INVALID",
                   "Assembly repair execution must depend on exactly one G6 plan task")
        row = self.store.connection.execute(
            "SELECT output_json,state FROM workflow_tasks WHERE run_id=? AND task_id=?",
            (run_id, deps[0]),
        ).fetchone()
        if not row or row["state"] != "SUCCEEDED":
            return None
        output = _decode(row["output_json"], {})
        plan = output.get("plan") if isinstance(output, dict) else None
        if not isinstance(plan, dict) or plan.get("schema_version") != "swwb.assembly-repair-plan.v1":
            _error("WORKFLOW_REPAIR_PLAN_MISSING", "Completed G6 dependency has no supported repair plan")
        supplied = plan.get("plan_fingerprint")
        body = dict(plan)
        body.pop("plan_fingerprint", None)
        if not isinstance(supplied, str) or stable_fingerprint(body) != supplied:
            _error("WORKFLOW_REPAIR_PLAN_FINGERPRINT_INVALID", "Dynamic repair plan fingerprint is invalid")
        proposals = plan.get("proposals")
        if not isinstance(proposals, list):
            _error("WORKFLOW_REPAIR_PROPOSALS_INVALID", "Dynamic repair plan proposals must be a list")
        return supplied if proposals else None

    def required_approval_fingerprint(self, run_id, task_id):
        task = self.store.connection.execute(
            "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
            (run_id, task_id),
        ).fetchone()
        if not task:
            _error("WORKFLOW_TASK_NOT_FOUND", "Unknown workflow task")
        return self._approval_fingerprint(run_id, task)

    def approve_task(self, run_id, task_id, actor, reason, decision="APPROVED",
                     plan_fingerprint=None, independent_engineer_review=False):
        if decision not in ("APPROVED", "REJECTED"):
            _error("WORKFLOW_APPROVAL_DECISION_INVALID", "Decision must be APPROVED or REJECTED")
        if not all(isinstance(x, str) and x.strip() for x in (actor, reason)):
            _error("WORKFLOW_APPROVAL_INPUT_INVALID", "Approval actor and reason are required")
        with self.store.transaction():
            run = self.store.connection.execute(
                "SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            task = self.store.connection.execute(
                "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
            if not run or not task:
                _error("WORKFLOW_TASK_NOT_FOUND", "Unknown workflow run or task")
            expected_fingerprint = self._approval_fingerprint(run_id, task)
            if task["kind"] == "EXECUTE_ASSEMBLY_REPAIR" and expected_fingerprint is None:
                _error("WORKFLOW_REPAIR_NO_ACTION_REQUIRED",
                       "No actionable G6 repair proposals exist; native execution cannot be approved")
            if (task["kind"] == "EXECUTE_ASSEMBLY_REPAIR"
                    and independent_engineer_review is not True):
                _error("WORKFLOW_INDEPENDENT_ENGINEER_REVIEW_REQUIRED",
                       "G6.3 requires an explicit independent-engineer review attestation")
            if plan_fingerprint != expected_fingerprint:
                _error("WORKFLOW_APPROVAL_STALE",
                       "Approval must reference the exact current task approval fingerprint",
                       {"expected_fingerprint": expected_fingerprint})
            if not task["approval_required"] and task["kind"] != "EXECUTE_ASSEMBLY_REPAIR":
                _error("WORKFLOW_APPROVAL_NOT_REQUIRED", "This task does not require approval")
            if task["state"] not in ("PENDING_APPROVAL", "PENDING"):
                _error("WORKFLOW_TASK_NOT_APPROVABLE",
                       "Task is not awaiting an approval decision",
                       {"state": task["state"]})
            attempt_number = int(task["attempt_count"]) + 1
            self.store.connection.execute(
                "INSERT INTO workflow_approvals(approval_id,run_id,task_id,attempt_number,"
                "plan_fingerprint,decision,actor,reason,created_at,independent_engineer_review) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("APR-" + uuid.uuid4().hex, run_id, task_id, attempt_number,
                 expected_fingerprint, decision, actor, reason, utc_now(),
                 1 if independent_engineer_review is True else 0),
            )
            new_state = "PENDING" if decision == "APPROVED" else "REJECTED"
            self.store.connection.execute(
                "UPDATE workflow_tasks SET state=?,updated_at=? WHERE run_id=? AND task_id=?",
                (new_state, utc_now(), run_id, task_id),
            )
            self._event(run_id, task_id, "TASK_" + decision, actor, {
                "attempt_number": attempt_number, "reason": reason,
                "plan_fingerprint": expected_fingerprint,
                "workflow_plan_fingerprint": run["plan_fingerprint"],
            })
            self._refresh_run(run_id)
        return self.get_run(run_id)

    def _dependencies_satisfied(self, run_id, task):
        deps = _decode(task["depends_on_json"], [])
        if not deps:
            return True, []
        placeholders = ",".join("?" for _ in deps)
        rows = self.store.connection.execute(
            "SELECT task_id,state FROM workflow_tasks WHERE run_id=? AND task_id IN (" +
            placeholders + ")", [run_id] + deps,
        ).fetchall()
        states = {row["task_id"]: row["state"] for row in rows}
        failed = [dep for dep in deps if states.get(dep) in
                  ("FAILED_FINAL", "REJECTED", "BLOCKED", "CANCELLED")]
        if failed:
            return False, failed
        return all(states.get(dep) == "SUCCEEDED" for dep in deps), []

    def claim_task(self, run_id, worker_id, lease_seconds=None):
        if not isinstance(worker_id, str) or not worker_id.strip():
            _error("WORKFLOW_WORKER_ID_REQUIRED", "worker_id is required")
        lease_seconds = int(lease_seconds or self.default_lease_seconds)
        if lease_seconds < 10 or lease_seconds > 3600:
            _error("WORKFLOW_LEASE_INVALID", "Lease must be between 10 and 3600 seconds")
        with self.store.transaction():
            run = self.store.connection.execute(
                "SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if not run:
                _error("WORKFLOW_RUN_NOT_FOUND", "Unknown workflow run")
            if run["state"] in ("CANCELLED", "SUCCEEDED", "FAILED"):
                _error("WORKFLOW_RUN_NOT_EXECUTABLE", "Workflow run is terminal",
                       {"state": run["state"]})
            now = _now_dt()
            rows = self.store.connection.execute(
                "SELECT * FROM workflow_tasks WHERE run_id=? AND state='PENDING' "
                "ORDER BY task_id", (run_id,)
            ).fetchall()
            for task in rows:
                satisfied, failed = self._dependencies_satisfied(run_id, task)
                if failed:
                    self.store.connection.execute(
                        "UPDATE workflow_tasks SET state='BLOCKED',updated_at=? "
                        "WHERE run_id=? AND task_id=?",
                        (_iso(now), run_id, task["task_id"]),
                    )
                    self._event(run_id, task["task_id"], "TASK_BLOCKED", worker_id,
                                {"failed_dependencies": failed})
                    continue
                if not satisfied:
                    continue
                attempt_number = int(task["attempt_count"]) + 1
                if task["approval_required"] or task["kind"] == "EXECUTE_ASSEMBLY_REPAIR":
                    required_fingerprint = self._approval_fingerprint(run_id, task)
                    if required_fingerprint is None and task["kind"] == "EXECUTE_ASSEMBLY_REPAIR":
                        approval = None
                    else:
                        approval_sql = (
                            "SELECT * FROM workflow_approvals WHERE run_id=? AND task_id=? "
                            "AND attempt_number=? AND decision='APPROVED' AND plan_fingerprint=? "
                        )
                        if task["kind"] == "EXECUTE_ASSEMBLY_REPAIR":
                            approval_sql += "AND independent_engineer_review=1 "
                        approval_sql += "ORDER BY created_at DESC LIMIT 1"
                        approval = self.store.connection.execute(
                            approval_sql,
                            (run_id, task["task_id"], attempt_number, required_fingerprint),
                        ).fetchone()
                        if not approval:
                            continue
                attempt_id = "ATT-" + uuid.uuid4().hex
                lease_token = uuid.uuid4().hex
                expires = _iso(now + datetime.timedelta(seconds=lease_seconds))
                input_fingerprint = stable_fingerprint({
                    "plan_fingerprint": run["plan_fingerprint"],
                    "task_id": task["task_id"],
                    "attempt_number": attempt_number,
                    "depends_on": _decode(task["depends_on_json"], []),
                })
                self.store.connection.execute(
                    "INSERT INTO workflow_attempts(attempt_id,run_id,task_id,attempt_number,"
                    "worker_id,lease_token,lease_expires_at,state,input_fingerprint,started_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (attempt_id, run_id, task["task_id"], attempt_number, worker_id,
                     lease_token, expires, "RUNNING", input_fingerprint, _iso(now)),
                )
                self.store.connection.execute(
                    "UPDATE workflow_tasks SET state='RUNNING',attempt_count=?,"
                    "active_attempt_id=?,updated_at=? WHERE run_id=? AND task_id=?",
                    (attempt_number, attempt_id, _iso(now), run_id, task["task_id"]),
                )
                self._event(run_id, task["task_id"], "TASK_CLAIMED", worker_id, {
                    "attempt_id": attempt_id, "attempt_number": attempt_number,
                    "lease_expires_at": expires, "input_fingerprint": input_fingerprint,
                })
                self._refresh_run(run_id)
                return {
                    "run_id": run_id, "task_id": task["task_id"],
                    "kind": task["kind"], "title": task["title"],
                    "attempt_id": attempt_id, "attempt_number": attempt_number,
                    "worker_id": worker_id, "lease_token": lease_token,
                    "lease_expires_at": expires, "input_fingerprint": input_fingerprint,
                    "execution_state": "CLAIMED_NOT_EXECUTED",
                }
            self._refresh_run(run_id)
            return None

    def renew_lease(self, run_id, task_id, attempt_id, lease_token,
                    actor, lease_seconds=None):
        if not isinstance(actor, str) or not actor.strip():
            _error("WORKFLOW_LEASE_ACTOR_REQUIRED", "Lease renewal actor is required")
        lease_seconds = int(lease_seconds or self.default_lease_seconds)
        if lease_seconds < 10 or lease_seconds > 3600:
            _error("WORKFLOW_LEASE_INVALID", "Lease must be between 10 and 3600 seconds")
        with self.store.transaction():
            attempt = self.store.connection.execute(
                "SELECT * FROM workflow_attempts WHERE attempt_id=? AND run_id=? AND task_id=?",
                (attempt_id, run_id, task_id),
            ).fetchone()
            task = self.store.connection.execute(
                "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
            if not attempt or not task or task["state"] != "RUNNING" or task["active_attempt_id"] != attempt_id:
                _error("WORKFLOW_ATTEMPT_NOT_ACTIVE", "Attempt is no longer active")
            if attempt["lease_token"] != lease_token:
                _error("WORKFLOW_LEASE_TOKEN_INVALID", "Lease token does not match")
            now = _now_dt()
            if now > datetime.datetime.fromisoformat(attempt["lease_expires_at"]):
                _error("WORKFLOW_LEASE_EXPIRED",
                       "Expired lease cannot be renewed; reconcile the unknown outcome")
            expires = _iso(now + datetime.timedelta(seconds=lease_seconds))
            self.store.connection.execute(
                "UPDATE workflow_attempts SET lease_expires_at=? WHERE attempt_id=?",
                (expires, attempt_id),
            )
            self._event(run_id, task_id, "LEASE_RENEWED", actor, {
                "attempt_id": attempt_id, "lease_expires_at": expires,
            })
        return {"run_id": run_id, "task_id": task_id, "attempt_id": attempt_id,
                "lease_expires_at": expires, "lease_renewed": True}

    def complete_task(self, run_id, task_id, attempt_id, lease_token, output, actor):
        if not isinstance(actor, str) or not actor.strip():
            _error("WORKFLOW_ACTOR_REQUIRED", "Completion actor is required")
        if not isinstance(output, dict):
            _error("WORKFLOW_OUTPUT_INVALID", "Task output must be a JSON object")
        fingerprint = stable_fingerprint(output)
        with self.store.transaction():
            attempt = self.store.connection.execute(
                "SELECT * FROM workflow_attempts WHERE attempt_id=? AND run_id=? AND task_id=?",
                (attempt_id, run_id, task_id),
            ).fetchone()
            task = self.store.connection.execute(
                "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
            if not attempt or not task:
                _error("WORKFLOW_ATTEMPT_NOT_FOUND", "Unknown attempt or task")
            if attempt["lease_token"] != lease_token:
                _error("WORKFLOW_LEASE_TOKEN_INVALID", "Lease token does not match")
            if attempt["state"] in ("SUCCEEDED", "RECONCILED_SUCCEEDED"):
                if attempt["output_fingerprint"] != fingerprint:
                    _error("WORKFLOW_COMPLETION_CONFLICT",
                           "Attempt already completed with a different output")
                return self.get_run(run_id)
            if task["state"] != "RUNNING" or task["active_attempt_id"] != attempt_id:
                _error("WORKFLOW_ATTEMPT_NOT_ACTIVE", "Attempt is no longer active")
            if _now_dt() > datetime.datetime.fromisoformat(attempt["lease_expires_at"]):
                _error("WORKFLOW_LEASE_EXPIRED",
                       "Expired attempt must be reconciled; it cannot be completed as current")
            now = utc_now()
            self.store.connection.execute(
                "UPDATE workflow_attempts SET state='SUCCEEDED',output_fingerprint=?,"
                "result_json=?,finished_at=? WHERE attempt_id=?",
                (fingerprint, json_dumps(output), now, attempt_id),
            )
            self.store.connection.execute(
                "UPDATE workflow_tasks SET state='SUCCEEDED',active_attempt_id=NULL,"
                "output_json=?,error_json='{}',updated_at=? WHERE run_id=? AND task_id=?",
                (json_dumps(output), now, run_id, task_id),
            )
            self._event(run_id, task_id, "TASK_SUCCEEDED", actor, {
                "attempt_id": attempt_id, "output_fingerprint": fingerprint,
            })
            self._refresh_run(run_id)
        return self.get_run(run_id)

    def fail_task(self, run_id, task_id, attempt_id, lease_token, error,
                  actor, retryable=False):
        if not isinstance(actor, str) or not actor.strip():
            _error("WORKFLOW_ACTOR_REQUIRED", "Failure actor is required")
        if not isinstance(error, dict):
            _error("WORKFLOW_ERROR_INVALID", "Task error must be a JSON object")
        with self.store.transaction():
            attempt = self.store.connection.execute(
                "SELECT * FROM workflow_attempts WHERE attempt_id=? AND run_id=? AND task_id=?",
                (attempt_id, run_id, task_id),
            ).fetchone()
            task = self.store.connection.execute(
                "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
            if not attempt or not task or task["state"] != "RUNNING" or task["active_attempt_id"] != attempt_id:
                _error("WORKFLOW_ATTEMPT_NOT_ACTIVE", "Attempt is no longer active")
            if attempt["lease_token"] != lease_token:
                _error("WORKFLOW_LEASE_TOKEN_INVALID", "Lease token does not match")
            if _now_dt() > datetime.datetime.fromisoformat(attempt["lease_expires_at"]):
                _error("WORKFLOW_LEASE_EXPIRED",
                       "Expired attempt must be reconciled before recording a failure")
            now = utc_now()
            state = "FAILED_RETRYABLE" if retryable else "FAILED_FINAL"
            attempt_state = state
            self.store.connection.execute(
                "UPDATE workflow_attempts SET state=?,error_json=?,finished_at=? WHERE attempt_id=?",
                (attempt_state, json_dumps(error), now, attempt_id),
            )
            self.store.connection.execute(
                "UPDATE workflow_tasks SET state=?,active_attempt_id=NULL,error_json=?,updated_at=? "
                "WHERE run_id=? AND task_id=?",
                (state, json_dumps(error), now, run_id, task_id),
            )
            self._event(run_id, task_id, "TASK_" + state, actor, {
                "attempt_id": attempt_id, "retryable": bool(retryable), "error": error,
            })
            self._refresh_run(run_id)
        return self.get_run(run_id)

    def retry_task(self, run_id, task_id, actor, reason):
        if not all(isinstance(x, str) and x.strip() for x in (actor, reason)):
            _error("WORKFLOW_RETRY_INPUT_INVALID", "Retry actor and reason are required")
        with self.store.transaction():
            task = self.store.connection.execute(
                "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
            if not task:
                _error("WORKFLOW_TASK_NOT_FOUND", "Unknown workflow task")
            if task["state"] != "FAILED_RETRYABLE":
                _error("WORKFLOW_TASK_NOT_RETRYABLE",
                       "Only a known retryable failure can be retried",
                       {"state": task["state"]})
            state = "PENDING_APPROVAL" if task["approval_required"] else "PENDING"
            self.store.connection.execute(
                "UPDATE workflow_tasks SET state=?,updated_at=? WHERE run_id=? AND task_id=?",
                (state, utc_now(), run_id, task_id),
            )
            self._event(run_id, task_id, "TASK_RETRY_REQUESTED", actor, {"reason": reason})
            self._refresh_run(run_id)
        return self.get_run(run_id)

    def recover_expired_leases(self, run_id, actor="workflow-recovery", now=None):
        if not isinstance(actor, str) or not actor.strip():
            _error("WORKFLOW_ACTOR_REQUIRED", "Recovery actor is required")
        now_dt = now or _now_dt()
        now_text = _iso(now_dt)
        recovered = []
        with self.store.transaction():
            run = self.store.connection.execute(
                "SELECT run_id FROM workflow_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if not run:
                _error("WORKFLOW_RUN_NOT_FOUND", "Unknown workflow run")
            rows = self.store.connection.execute(
                "SELECT * FROM workflow_attempts WHERE run_id=? AND state='RUNNING' "
                "AND lease_expires_at<=? ORDER BY started_at",
                (run_id, now_text),
            ).fetchall()
            for attempt in rows:
                task = self.store.connection.execute(
                    "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                    (run_id, attempt["task_id"]),
                ).fetchone()
                if not task or task["state"] != "RUNNING" or task["active_attempt_id"] != attempt["attempt_id"]:
                    continue
                self.store.connection.execute(
                    "UPDATE workflow_attempts SET state='OUTCOME_UNKNOWN',finished_at=?,"
                    "error_json=? WHERE attempt_id=?",
                    (now_text, json_dumps({"code": "WORKFLOW_LEASE_EXPIRED",
                                           "message": "External side-effect outcome is unknown"}), attempt["attempt_id"]),
                )
                self.store.connection.execute(
                    "UPDATE workflow_tasks SET state='NEEDS_RECONCILIATION',"
                    "active_attempt_id=NULL,updated_at=? WHERE run_id=? AND task_id=?",
                    (now_text, run_id, attempt["task_id"]),
                )
                self._event(run_id, attempt["task_id"], "TASK_OUTCOME_UNKNOWN", actor, {
                    "attempt_id": attempt["attempt_id"],
                    "lease_expired_at": attempt["lease_expires_at"],
                    "reconciliation_required": True,
                })
                recovered.append(attempt["task_id"])
            self._refresh_run(run_id)
        return {"run_id": run_id, "reconciliation_required": recovered,
                "count": len(recovered), "run_state": self.get_run(run_id)["state"]}

    def reconcile_attempt(self, run_id, task_id, attempt_id, outcome,
                          actor, evidence_ref, notes):
        if outcome not in ("SUCCEEDED", "NOT_EXECUTED", "FAILED"):
            _error("WORKFLOW_RECONCILIATION_OUTCOME_INVALID",
                   "Outcome must be SUCCEEDED, NOT_EXECUTED or FAILED")
        if not all(isinstance(x, str) and x.strip()
                   for x in (actor, evidence_ref, notes)):
            _error("WORKFLOW_RECONCILIATION_EVIDENCE_REQUIRED",
                   "Actor, evidence_ref and notes are required")
        with self.store.transaction():
            attempt = self.store.connection.execute(
                "SELECT * FROM workflow_attempts WHERE attempt_id=? AND run_id=? AND task_id=?",
                (attempt_id, run_id, task_id),
            ).fetchone()
            task = self.store.connection.execute(
                "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
            if (not attempt or not task or task["state"] != "NEEDS_RECONCILIATION"
                    or attempt["state"] != "OUTCOME_UNKNOWN"):
                _error("WORKFLOW_RECONCILIATION_NOT_REQUIRED",
                       "Task does not have an unresolved expired attempt")
            now = utc_now()
            if outcome == "SUCCEEDED":
                state, attempt_state = "SUCCEEDED", "RECONCILED_SUCCEEDED"
            elif outcome == "NOT_EXECUTED":
                state = "PENDING_APPROVAL" if task["approval_required"] else "PENDING"
                attempt_state = "RECONCILED_NOT_EXECUTED"
            else:
                state, attempt_state = "FAILED_RETRYABLE", "RECONCILED_FAILED"
            result = {"reconciliation": outcome, "evidence_ref": evidence_ref, "notes": notes}
            self.store.connection.execute(
                "UPDATE workflow_attempts SET state=?,result_json=?,output_fingerprint=?,"
                "finished_at=? WHERE attempt_id=?",
                (attempt_state, json_dumps(result), stable_fingerprint(result), now, attempt_id),
            )
            self.store.connection.execute(
                "UPDATE workflow_tasks SET state=?,output_json=?,error_json=?,updated_at=? "
                "WHERE run_id=? AND task_id=?",
                (state, json_dumps(result) if outcome == "SUCCEEDED" else "{}",
                 json_dumps(result) if outcome == "FAILED" else "{}", now, run_id, task_id),
            )
            self._event(run_id, task_id, "TASK_RECONCILED_" + outcome, actor, result)
            self._refresh_run(run_id)
        return self.get_run(run_id)

    def reconcile_attempt_with_audit(self, run_id, task_id, attempt_id, actor,
                                     ledger_path, ledger_sha256,
                                     record_fingerprint, allowed_roots, notes):
        """Reconcile an unknown attempt as successful only from verified G6.4 evidence."""
        if not isinstance(actor, str) or not actor.strip():
            _error("WORKFLOW_ACTOR_REQUIRED", "Reconciliation actor is required")
        if not isinstance(notes, str) or not notes.strip():
            _error("WORKFLOW_RECONCILIATION_EVIDENCE_REQUIRED",
                   "Reconciliation notes are required")
        attempt = self.store.connection.execute(
            "SELECT attempt_number FROM workflow_attempts "
            "WHERE attempt_id=? AND run_id=? AND task_id=?",
            (attempt_id, run_id, task_id),
        ).fetchone()
        if not attempt:
            _error("WORKFLOW_RECONCILIATION_NOT_REQUIRED", "Unknown workflow attempt")
        from .repair_audit import load_verified_reconciliation_record, RepairAuditError
        try:
            record = load_verified_reconciliation_record(
                ledger_path, ledger_sha256, record_fingerprint, allowed_roots,
                run_id, task_id, attempt["attempt_number"],
            )
        except RepairAuditError as exc:
            _error("WORKFLOW_RECONCILIATION_AUDIT_INVALID",
                   "G6.4 audit evidence rejected: " + str(exc),
                   {"audit_code": exc.code})
        evidence_ref = (
            "audit-ledger://" + os.path.abspath(ledger_path)
            + "?sha256=" + ledger_sha256 + "#" + record_fingerprint
        )
        return self.reconcile_attempt(
            run_id, task_id, attempt_id, "SUCCEEDED", actor,
            evidence_ref, notes + " [G6.4:" + record["execution"]["status"] + "]",
        )
