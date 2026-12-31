#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local-first part intelligence CLI: rank library candidates before generating."""
from __future__ import print_function

import argparse
import json
import os
import sys

from swwb_core import (
    AssetLibrary, GeometryFingerprintService, NativePartDerivationService,
    PartForgeGenerationService, PartReuseService, WorkbenchStore,
    FeatureGraphValidator, FeatureGraphPlanner, FeatureGraphSerializer,
    FeatureEditPlanner, NativeStepExportService,
    EngineeringAcceptanceService, generate_fmea, DesignWorkflowPlanner,
    WorkflowEngine, WorkerSupervisor, WorkflowWorkerAdapter,
)
from partforge_catalog import classify_part, load_catalog


def default_database_path():
    override = os.environ.get("DSH_SW_WORKBENCH_HOME")
    if override:
        base = os.path.abspath(os.path.expanduser(override))
    else:
        base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
                or os.path.join(os.path.expanduser("~"), ".sw-workbench"))
        base = os.path.abspath(os.path.expanduser(base))
    return os.path.join(base, "SWWorkbench", "state", "workbench.sqlite3")


def _write_json(value, stream=None):
    """Write UTF-8 JSON consistently to Windows consoles and redirected pipes."""
    stream = stream or sys.stdout
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if not stream.isatty() and hasattr(stream, "buffer"):
        stream.buffer.write(payload.encode("utf-8"))
        stream.buffer.flush()
        return
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")
    stream.write(payload)
    stream.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description="SW Workbench local-first part intelligence")
    parser.add_argument("--db", default=default_database_path())
    sub = parser.add_subparsers(dest="command")
    plan = sub.add_parser("plan", help="Compare a target part profile with local library assets")
    plan.add_argument("--target-json", required=True, help="JSON file with name, geometry and optional interfaces")
    plan.add_argument("--category")
    plan.add_argument("--include-unverified", action="store_true")
    plan.add_argument("--limit", type=int, default=20)
    index = sub.add_parser("index-geometry", help="Analyze already-indexed STEP/SLDPRT files")
    index.add_argument("--format", choices=["STEP", "SLDPRT", "BOTH"], default="BOTH")
    index.add_argument("--limit", type=int, default=100)
    catalog = sub.add_parser("catalog", help="List supported PartForge archetypes without loading build123d")
    classify = sub.add_parser("classify", help="Suggest PartForge archetypes for a part description")
    classify.add_argument("--name", required=True)
    classify.add_argument("--category", default="")
    classify.add_argument("--features-json")
    classify.add_argument("--limit", type=int, default=8)
    derive = sub.add_parser("derive-native", help="Copy-on-write edit named driving dimensions in a verified SLDPRT")
    derive.add_argument("--request-json", required=True)
    forge = sub.add_parser("forge-native", help="Generate a PartForge archetype and convert it to native SLDPRT")
    forge.add_argument("--request-json", required=True)
    graph_cmd = sub.add_parser("feature-graph", help="Validate or plan a versioned Feature Graph")
    graph_cmd.add_argument("action", choices=["validate", "plan"])
    graph_cmd.add_argument("--request-json", required=True)
    edit_plan = sub.add_parser("edit-features-plan", help="Create a guarded plan for native feature edits (no COM execution)")
    edit_plan.add_argument("--request-json", required=True)
    step_plan = sub.add_parser("export-step-plan", help="Create a guarded native STEP export plan (no COM execution)")
    step_plan.add_argument("--request-json", required=True)
    acceptance = sub.add_parser("acceptance-evaluate", help="Evaluate engineering evidence completeness")
    acceptance.add_argument("--request-json", required=True)
    fmea = sub.add_parser("fmea-generate", help="Generate an FMEA worksheet from a Feature Graph")
    fmea.add_argument("--request-json", required=True)
    design_plan = sub.add_parser("design-plan", help="Create a reviewable multi-part design workflow plan")
    design_plan.add_argument("--request-json", required=True)
    design_plan.add_argument("--include-unverified-sources", action="store_true")
    workflow = sub.add_parser("workflow", help="Persist, inspect and recover an approved design workflow")
    workflow_actions = workflow.add_subparsers(dest="workflow_action")
    wf_import = workflow_actions.add_parser("import", help="Import a plan into a frozen project revision")
    wf_import.add_argument("--plan-json", required=True)
    wf_import.add_argument("--project-id", required=True)
    wf_import.add_argument("--revision-id", required=True)
    wf_import.add_argument("--idempotency-key", required=True)
    wf_import.add_argument("--actor", required=True)
    wf_status = workflow_actions.add_parser("status", help="Show workflow run and task states")
    wf_status.add_argument("--run-id", required=True)
    wf_approve = workflow_actions.add_parser("approve", help="Approve or reject the next task attempt")
    wf_approve.add_argument("--run-id", required=True)
    wf_approve.add_argument("--task-id", required=True)
    wf_approve.add_argument("--actor", required=True)
    wf_approve.add_argument("--reason", required=True)
    wf_approve.add_argument("--decision", choices=["APPROVED", "REJECTED"], default="APPROVED")
    wf_approve.add_argument("--plan-fingerprint")
    wf_claim = workflow_actions.add_parser("claim", help="Claim one ready task; does not execute CAD")
    wf_claim.add_argument("--run-id", required=True)
    wf_claim.add_argument("--worker-id", required=True)
    wf_claim.add_argument("--lease-seconds", type=int, default=300)
    wf_heartbeat = workflow_actions.add_parser("heartbeat", help="Renew a currently valid worker lease")
    wf_heartbeat.add_argument("--run-id", required=True)
    wf_heartbeat.add_argument("--task-id", required=True)
    wf_heartbeat.add_argument("--attempt-id", required=True)
    wf_heartbeat.add_argument("--lease-token", required=True)
    wf_heartbeat.add_argument("--actor", required=True)
    wf_heartbeat.add_argument("--lease-seconds", type=int, default=300)
    wf_complete = workflow_actions.add_parser("complete", help="Record a known successful task result")
    for item in (wf_complete,):
        item.add_argument("--run-id", required=True)
        item.add_argument("--task-id", required=True)
        item.add_argument("--attempt-id", required=True)
        item.add_argument("--lease-token", required=True)
        item.add_argument("--actor", required=True)
        item.add_argument("--output-json", required=True)
    wf_fail = workflow_actions.add_parser("fail", help="Record a known task failure")
    wf_fail.add_argument("--run-id", required=True)
    wf_fail.add_argument("--task-id", required=True)
    wf_fail.add_argument("--attempt-id", required=True)
    wf_fail.add_argument("--lease-token", required=True)
    wf_fail.add_argument("--actor", required=True)
    wf_fail.add_argument("--error-json", required=True)
    wf_fail.add_argument("--retryable", action="store_true")
    wf_retry = workflow_actions.add_parser("retry", help="Request an explicit retry after a known retryable failure")
    wf_retry.add_argument("--run-id", required=True)
    wf_retry.add_argument("--task-id", required=True)
    wf_retry.add_argument("--actor", required=True)
    wf_retry.add_argument("--reason", required=True)
    wf_recover = workflow_actions.add_parser("recover", help="Find expired leases and require reconciliation")
    wf_recover.add_argument("--run-id", required=True)
    wf_recover.add_argument("--actor", default="workflow-recovery")
    wf_reconcile = workflow_actions.add_parser("reconcile", help="Resolve an unknown attempt outcome with evidence")
    wf_reconcile.add_argument("--run-id", required=True)
    wf_reconcile.add_argument("--task-id", required=True)
    wf_reconcile.add_argument("--attempt-id", required=True)
    wf_reconcile.add_argument("--outcome", choices=["SUCCEEDED", "NOT_EXECUTED", "FAILED"], required=True)
    wf_reconcile.add_argument("--actor", required=True)
    wf_reconcile.add_argument("--evidence-ref", required=True)
    wf_reconcile.add_argument("--notes", required=True)
    wf_events = workflow_actions.add_parser("events", help="Read ordered workflow events")
    wf_events.add_argument("--run-id", required=True)
    wf_events.add_argument("--after-sequence", type=int, default=0)
    wf_dispatch = workflow_actions.add_parser("dispatch-claimed", help="Dispatch a previously approved and claimed task to its registered worker")
    wf_dispatch.add_argument("--run-id", required=True)
    wf_dispatch.add_argument("--task-id", required=True)
    wf_dispatch.add_argument("--attempt-id", required=True)
    wf_dispatch.add_argument("--worker-id", required=True)
    worker = sub.add_parser("worker", help="Run isolated SolidWorks worker diagnostics")
    worker_actions = worker.add_subparsers(dest="worker_action")
    worker_probe = worker_actions.add_parser("probe", help="Check SolidWorks host prerequisites in a worker process")
    worker_probe.add_argument("--timeout-seconds", type=float, default=30)
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("a command is required")
    if args.command == "catalog":
        _write_json(load_catalog())
        return 0
    if args.command == "classify":
        features = {}
        if args.features_json:
            with open(args.features_json, "r", encoding="utf-8") as handle:
                features = json.load(handle)
        result = classify_part(args.name, args.category, features, limit=args.limit)
        _write_json(result)
        return 0
    try:
        if args.command == "worker":
            if not args.worker_action:
                parser.error("worker requires an action")
            scripts_dir = os.path.dirname(os.path.abspath(__file__))
            worker_script = os.path.join(scripts_dir, "solidworks_worker.py")
            supervisor = WorkerSupervisor(
                worker_script, python_executable=getattr(args, "python", None),
                cwd=scripts_dir,
            )
            if args.worker_action != "probe":
                parser.error("worker requires the probe action")
            from swwb_core.worker_protocol import create_worker_request
            request = create_worker_request("probe_host", {}, timeout_ms=30000)
            result = supervisor.execute(request, args.timeout_seconds)
            _write_json(result)
            return 0 if (result.get("transport_state") == "COMPLETED"
                         and (result.get("response") or {}).get("status") == "SUCCEEDED") else 1
        if args.command == "workflow":
            if not args.workflow_action:
                parser.error("workflow requires an action")
            store = WorkbenchStore(os.path.abspath(args.db))
            try:
                engine = WorkflowEngine(store)
                if args.workflow_action == "import":
                    with open(args.plan_json, "r", encoding="utf-8") as handle:
                        plan_payload = json.load(handle)
                    result = engine.create_run(
                        plan_payload, args.project_id, args.revision_id,
                        args.actor, args.idempotency_key,
                    )
                elif args.workflow_action == "status":
                    result = engine.get_run(args.run_id)
                elif args.workflow_action == "approve":
                    result = engine.approve_task(
                        args.run_id, args.task_id, args.actor, args.reason,
                        args.decision, args.plan_fingerprint,
                    )
                elif args.workflow_action == "claim":
                    result = engine.claim_task(args.run_id, args.worker_id, args.lease_seconds)
                elif args.workflow_action == "heartbeat":
                    result = engine.renew_lease(
                        args.run_id, args.task_id, args.attempt_id,
                        args.lease_token, args.actor, args.lease_seconds,
                    )
                elif args.workflow_action == "complete":
                    with open(args.output_json, "r", encoding="utf-8") as handle:
                        output = json.load(handle)
                    result = engine.complete_task(
                        args.run_id, args.task_id, args.attempt_id,
                        args.lease_token, output, args.actor,
                    )
                elif args.workflow_action == "fail":
                    with open(args.error_json, "r", encoding="utf-8") as handle:
                        error = json.load(handle)
                    result = engine.fail_task(
                        args.run_id, args.task_id, args.attempt_id,
                        args.lease_token, error, args.actor, args.retryable,
                    )
                elif args.workflow_action == "retry":
                    result = engine.retry_task(args.run_id, args.task_id, args.actor, args.reason)
                elif args.workflow_action == "recover":
                    result = engine.recover_expired_leases(args.run_id, args.actor)
                elif args.workflow_action == "reconcile":
                    result = engine.reconcile_attempt(
                        args.run_id, args.task_id, args.attempt_id, args.outcome,
                        args.actor, args.evidence_ref, args.notes,
                    )
                elif args.workflow_action == "dispatch-claimed":
                    attempt = store.connection.execute(
                        "SELECT * FROM workflow_attempts WHERE attempt_id=? AND run_id=? AND task_id=?",
                        (args.attempt_id, args.run_id, args.task_id),
                    ).fetchone()
                    task = store.connection.execute(
                        "SELECT * FROM workflow_tasks WHERE run_id=? AND task_id=?",
                        (args.run_id, args.task_id),
                    ).fetchone()
                    if (not attempt or not task or task["state"] != "RUNNING"
                            or task["active_attempt_id"] != args.attempt_id
                            or attempt["worker_id"] != args.worker_id):
                        raise ValueError("Claim, attempt, or worker identity is not current")
                    claim = {
                        "run_id": args.run_id, "task_id": args.task_id,
                        "attempt_id": args.attempt_id,
                        "attempt_number": attempt["attempt_number"],
                        "lease_token": attempt["lease_token"],
                        "lease_expires_at": attempt["lease_expires_at"],
                        "input_fingerprint": attempt["input_fingerprint"],
                        "worker_id": attempt["worker_id"],
                    }
                    scripts_dir = os.path.dirname(os.path.abspath(__file__))
                    supervisor = WorkerSupervisor(
                        os.path.join(scripts_dir, "solidworks_worker.py"), cwd=scripts_dir,
                    )
                    adapter = WorkflowWorkerAdapter(
                        store, engine, supervisor, args.worker_id,
                    )
                    result = adapter.execute_claimed_task(args.run_id, claim)
                    _write_json(result)
                    if result.get("outcome_unknown"):
                        return 2
                    workflow = result.get("workflow") or {}
                    states = [item.get("state") for item in workflow.get("tasks", [])]
                    response_status = (result.get("response") or {}).get("status")
                    return 0 if (result.get("transport_state") == "COMPLETED"
                                  and response_status == "SUCCEEDED"
                                  and "SUCCEEDED" in states) else 1
                else:
                    result = engine.list_events(args.run_id, args.after_sequence)
                _write_json(result)
                return 0
            finally:
                store.close()
        if args.command == "feature-graph":
            with open(args.request_json, "r", encoding="utf-8") as handle:
                request = json.load(handle)
            graph = request.get("graph", request) if isinstance(request, dict) else request
            if args.action == "validate":
                result = FeatureGraphValidator().validate(graph)
            else:
                result = FeatureGraphPlanner().plan(graph, request.get("source_context", {}))
            _write_json(result)
            return 0
        if args.command == "acceptance-evaluate":
            with open(args.request_json, "r", encoding="utf-8") as handle:
                request = json.load(handle)
            result = EngineeringAcceptanceService().evaluate(
                request["asset_context"], request.get("requirements", []),
                request.get("evidence", []),
                require_independent_reviewer=request.get("require_independent_reviewer", True),
            )
            _write_json(result)
            return 0 if result["outcome"] == "ACCEPTED" else 2
        if args.command == "fmea-generate":
            with open(args.request_json, "r", encoding="utf-8") as handle:
                request = json.load(handle)
            result = generate_fmea(request["graph"], request.get("risk_inputs"))
            _write_json(result)
            return 0
        if args.command in ("index-geometry", "derive-native", "forge-native",
                            "edit-features-plan", "export-step-plan", "design-plan"):
            store = WorkbenchStore(os.path.abspath(args.db))
            try:
                library = AssetLibrary(store)
                if args.command == "index-geometry":
                    service = GeometryFingerprintService(library)
                    formats = None if args.format == "BOTH" else [args.format]
                    result = service.index_pending(formats=formats, limit=args.limit)
                    _write_json(result)
                    return 0 if result["skipped"] == 0 else 2
                with open(args.request_json, "r", encoding="utf-8") as handle:
                    request = json.load(handle)
                if args.command == "design-plan":
                    reuse_results = {}
                    reuse_service = PartReuseService(library)
                    for component in request.get("components", []):
                        geometry = component.get("target_geometry") if isinstance(component, dict) else None
                        required_geometry = ("bbox_mm", "volume_mm3", "surface_area_mm2",
                                             "solid_count", "face_count")
                        if (isinstance(component, dict)
                                and isinstance(component.get("component_id"), str)
                                and isinstance(geometry, dict)
                                and all(key in geometry for key in required_geometry)):
                            reuse_results[component["component_id"]] = reuse_service.decide(
                                component.get("name", component["component_id"]), geometry,
                                target_interfaces=component.get("target_interfaces"),
                                category=component.get("category"),
                                include_unverified=args.include_unverified_sources,
                            )
                    result = DesignWorkflowPlanner().plan(request, reuse_results)
                    _write_json(result)
                    return 0
                if args.command == "edit-features-plan":
                    result = FeatureEditPlanner().plan(request, library.allowed_roots)
                    _write_json(result)
                    return 0
                if args.command == "export-step-plan":
                    result = NativeStepExportService().plan(request, library.allowed_roots)
                    _write_json(result)
                    return 0
                reuse = PartReuseService(library)
                if args.command == "derive-native":
                    service = NativePartDerivationService(library, reuse)
                    result = service.execute(
                        request["source_asset_revision_id"], request["source_file_id"],
                        request["output_dir"], request["output_name"],
                        request["dimension_changes"], request["configuration_name"],
                    )
                else:
                    service = PartForgeGenerationService(library, reuse)
                    result = service.generate(
                        request["archetype"], spec=request.get("spec", ""),
                        parameters=request.get("parameters"), name=request.get("name"),
                        category=request.get("category", "Unclassified"),
                        output_dir=request["output_dir"],
                    )
                _write_json(result)
                return 0
            finally:
                store.close()
        with open(args.target_json, "r", encoding="utf-8") as handle:
            target = json.load(handle)
        if not isinstance(target, dict) or not isinstance(target.get("geometry"), dict):
            raise ValueError("target JSON must contain a geometry object")
        store = WorkbenchStore(os.path.abspath(args.db))
        try:
            library = AssetLibrary(store)
            service = PartReuseService(library)
            result = service.decide(
                target.get("name", "Unnamed Part"), target["geometry"],
                target_interfaces=target.get("interfaces"),
                category=args.category or target.get("category"),
                include_unverified=args.include_unverified,
                limit=args.limit,
            )
            _write_json(result)
            return 0
        finally:
            store.close()
    except Exception as exc:
        payload = {"status": "failed", "error_type": type(exc).__name__, "message": str(exc)}
        if hasattr(exc, "to_dict"):
            payload["error"] = exc.to_dict()
        _write_json(payload, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
