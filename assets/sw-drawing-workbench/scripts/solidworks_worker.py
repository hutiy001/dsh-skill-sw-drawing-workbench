"""Isolated Windows worker for explicitly approved SolidWorks operations.

Importing this module is safe on non-Windows hosts. COM libraries are imported
only inside operations that actually require SolidWorks.
"""
from __future__ import absolute_import

import contextlib
import hashlib
import io
import json
import os
import sys

from swwb_core.worker_protocol import (
    WorkerProtocolError, validate_worker_request,
)

MAX_LOG_CHARS = 32 * 1024
SUPPORTED_OPERATIONS = frozenset(("probe_host", "build_assembly_recipe", "build_feature_graph_part", "validate_assembly_quality", "plan_assembly_repairs", "execute_assembly_repair", "plan_engineering_drawing", "verify_engineering_drawing_delivery", "analyze_revision_impact", "create_revision_baseline"))


def _response(request_id, status, result=None, error=None):
    response = {
        "protocol_version": "1.0",
        "message_type": "RESPONSE",
        "request_id": request_id,
        "status": status,
        "result": result or {},
    }
    if error:
        response["error"] = error
    return response


def _path_in_roots(path, roots, must_exist=False):
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Path must be a non-empty string")
    canonical = os.path.realpath(os.path.abspath(path))
    if must_exist and not os.path.exists(canonical):
        raise ValueError("Path does not exist: " + canonical)
    for root in roots:
        if not isinstance(root, str) or not root.strip():
            continue
        canonical_root = os.path.realpath(os.path.abspath(root))
        try:
            root_cmp = os.path.normcase(canonical_root)
            path_cmp = os.path.normcase(canonical)
            if os.path.commonpath([root_cmp, path_cmp]) == root_cmp:
                return canonical
        except ValueError:
            continue
    raise ValueError("Path is outside all approved roots: " + canonical)


def _validate_build_payload(payload):
    approval = payload.get("approval")
    if not isinstance(approval, dict) or approval.get("approved") is not True:
        raise ValueError("A positive workflow approval record is required")
    for key in ("approval_ref", "reviewer", "plan_fingerprint"):
        if not isinstance(approval.get(key), str) or not approval[key].strip():
            raise ValueError("Approval field is required: " + key)
    context = payload.get("workflow_context")
    if not isinstance(context, dict):
        raise ValueError("Database-bound workflow_context is required")
    for key in ("run_id", "task_id", "attempt_id", "worker_id", "input_fingerprint"):
        if not isinstance(context.get(key), str) or not context[key].strip():
            raise ValueError("Workflow context field is required: " + key)
    if (isinstance(context.get("attempt_number"), bool)
            or not isinstance(context.get("attempt_number"), int)
            or context["attempt_number"] < 1):
        raise ValueError("workflow_context.attempt_number must be a positive integer")
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    recipe_path = _path_in_roots(payload.get("recipe_path"), roots, True)
    if not os.path.isfile(recipe_path) or os.path.splitext(recipe_path)[1].lower() != ".json":
        raise ValueError("recipe_path must be an existing JSON file")
    output_path = payload.get("output_path")
    if not isinstance(output_path, str) or not output_path.strip():
        raise ValueError("output_path is required")
    output_path = os.path.abspath(output_path)
    _path_in_roots(os.path.dirname(output_path), roots, True)
    if os.path.exists(output_path):
        raise ValueError("Refusing to overwrite an existing native assembly")
    if os.path.splitext(output_path)[1].lower() != ".sldasm":
        raise ValueError("output_path must end in .SLDASM")
    with open(recipe_path, "r", encoding="utf-8") as handle:
        recipe = json.load(handle)
    from swwb_core.assembly_validation import validate_assembly_recipe
    assembly_contract = validate_assembly_recipe(
        recipe, allowed_roots=roots, require_files=True,
    )
    # The builder writes these fixed-name run artifacts. A unique run directory
    # is mandatory: never overwrite another attempt's evidence or recovery copy.
    output_dir = os.path.dirname(output_path)
    reserved = (
        os.path.join(output_dir, "review", "native_build.json"),
        os.path.join(output_dir, "logs", "vba_exec.log"),
        os.path.join(output_dir, "logs", "_early.SLDASM"),
        os.path.join(output_dir, "_verify_copy.SLDASM"),
    )
    collisions = [path for path in reserved if os.path.exists(path)]
    if collisions:
        raise ValueError("Assembly run directory contains reserved prior artifacts: "
                         + ", ".join(collisions))
    base = recipe.get("base") or {}
    if not base.get("path"):
        raise ValueError("Assembly recipe base.path is required")
    base_path = _path_in_roots(base["path"], roots, True)
    if not os.path.isfile(base_path) or os.path.splitext(base_path)[1].lower() != ".sldprt":
        raise ValueError("Assembly base must be an existing .SLDPRT file")
    components = recipe.get("components") or []
    if not isinstance(components, list):
        raise ValueError("Assembly recipe components must be a list")
    for component in components:
        if not isinstance(component, dict) or not component.get("path"):
            raise ValueError("Every assembly component requires a source path")
        component_path = _path_in_roots(component["path"], roots, True)
        if (not os.path.isfile(component_path)
                or os.path.splitext(component_path)[1].lower() != ".sldprt"):
            raise ValueError("Every assembly component must be an existing .SLDPRT file")
    return recipe_path, output_path, roots, approval, context, assembly_contract


def _validate_repair_plan_payload(payload):
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    assembly_path = _path_in_roots(payload.get("assembly_path"), roots, True)
    report_path = _path_in_roots(payload.get("quality_report_path"), roots, True)
    if not os.path.isfile(assembly_path) or os.path.splitext(assembly_path)[1].lower() != ".sldasm":
        raise ValueError("assembly_path must be an existing .SLDASM file")
    if not os.path.isfile(report_path) or os.path.splitext(report_path)[1].lower() != ".json":
        raise ValueError("quality_report_path must be an existing .json file")
    output_path = payload.get("output_path")
    if not isinstance(output_path, str) or not output_path.strip():
        raise ValueError("output_path is required")
    output_path = os.path.abspath(output_path)
    _path_in_roots(os.path.dirname(output_path), roots, False)
    if os.path.splitext(output_path)[1].lower() != ".json":
        raise ValueError("output_path must end in .json")
    if os.path.exists(output_path):
        raise ValueError("Refusing to overwrite an existing repair plan")
    policy = payload.get("policy", {})
    if not isinstance(policy, dict):
        raise ValueError("policy must be an object")
    return assembly_path, report_path, output_path, policy


def _run_repair_plan(payload):
    assembly_path, report_path, output_path, policy = _validate_repair_plan_payload(payload)
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import assembly_repair_planner
    plan = assembly_repair_planner.create_repair_plan(
        assembly_path, report_path, output_path, policy,
    )
    if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
        return "FAILED", {"plan": plan}, {
            "code": "ASSEMBLY_REPAIR_PLAN_MISSING",
            "message": "G6 planner did not persist its plan artifact",
        }
    return "SUCCEEDED", {
        "plan": plan,
        "artifact": {
            "path": output_path,
            "sha256": _sha256_file(output_path),
            "size_bytes": os.path.getsize(output_path),
            "document_type": "JSON",
            "execution_state": "PLAN_ONLY",
        },
    }, None


def _validate_assembly_quality_payload(payload):
    approval = payload.get("approval")
    if not isinstance(approval, dict) or approval.get("approved") is not True:
        raise ValueError("A positive workflow approval record is required")
    for key in ("approval_ref", "reviewer", "plan_fingerprint"):
        if not isinstance(approval.get(key), str) or not approval[key].strip():
            raise ValueError("Approval field is required: " + key)
    context = payload.get("workflow_context")
    if not isinstance(context, dict):
        raise ValueError("Database-bound workflow_context is required")
    for key in ("run_id", "task_id", "attempt_id", "worker_id", "input_fingerprint"):
        if not isinstance(context.get(key), str) or not context[key].strip():
            raise ValueError("Workflow context field is required: " + key)
    if (isinstance(context.get("attempt_number"), bool)
            or not isinstance(context.get("attempt_number"), int)
            or context["attempt_number"] < 1):
        raise ValueError("workflow_context.attempt_number must be a positive integer")
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    assembly_path = _path_in_roots(payload.get("assembly_path"), roots, True)
    if (not os.path.isfile(assembly_path) or os.path.getsize(assembly_path) <= 0
            or os.path.splitext(assembly_path)[1].lower() != ".sldasm"):
        raise ValueError("assembly_path must be a non-empty existing .SLDASM file")
    report_path = payload.get("report_path")
    if not isinstance(report_path, str) or not report_path.strip():
        raise ValueError("report_path is required")
    report_path = os.path.abspath(report_path)
    _path_in_roots(os.path.dirname(report_path), roots, False)
    if os.path.splitext(report_path)[1].lower() != ".json":
        raise ValueError("report_path must end in .json")
    if os.path.normcase(os.path.realpath(report_path)) == os.path.normcase(os.path.realpath(assembly_path)):
        raise ValueError("Quality report cannot overwrite the assembly")
    if os.path.exists(report_path):
        raise ValueError("Refusing to overwrite an existing assembly quality report")
    return assembly_path, report_path, roots, approval, context


def _validate_feature_graph_payload(payload):
    approval = payload.get("approval")
    if not isinstance(approval, dict) or approval.get("approved") is not True:
        raise ValueError("A positive workflow approval record is required")
    for key in ("approval_ref", "reviewer", "plan_fingerprint"):
        if not isinstance(approval.get(key), str) or not approval[key].strip():
            raise ValueError("Approval field is required: " + key)
    context = payload.get("workflow_context")
    if not isinstance(context, dict):
        raise ValueError("Database-bound workflow_context is required")
    for key in ("run_id", "task_id", "attempt_id", "worker_id", "input_fingerprint"):
        if not isinstance(context.get(key), str) or not context[key].strip():
            raise ValueError("Workflow context field is required: " + key)
    if (isinstance(context.get("attempt_number"), bool)
            or not isinstance(context.get("attempt_number"), int)
            or context["attempt_number"] < 1):
        raise ValueError("workflow_context.attempt_number must be a positive integer")
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    graph_path = _path_in_roots(payload.get("graph_path"), roots, True)
    if not os.path.isfile(graph_path) or os.path.splitext(graph_path)[1].lower() != ".json":
        raise ValueError("graph_path must be an existing JSON file")
    template_path = _path_in_roots(payload.get("part_template_path"), roots, True)
    if (not os.path.isfile(template_path)
            or os.path.splitext(template_path)[1].lower() != ".prtdot"):
        raise ValueError("part_template_path must be an existing .PRTDOT file")
    output_path = payload.get("output_path")
    if not isinstance(output_path, str) or not output_path.strip():
        raise ValueError("output_path is required")
    output_path = os.path.abspath(output_path)
    _path_in_roots(os.path.dirname(output_path), roots, True)
    if os.path.exists(output_path):
        raise ValueError("Refusing to overwrite an existing native part")
    evidence_path = output_path + ".validation.json"
    _path_in_roots(os.path.dirname(evidence_path), roots, True)
    if os.path.exists(evidence_path):
        raise ValueError("Refusing to overwrite an existing geometry evidence report")
    if os.path.splitext(output_path)[1].lower() != ".sldprt":
        raise ValueError("output_path must end in .SLDPRT")
    from swwb_core.feature_graph import FeatureGraphValidator
    with open(graph_path, "r", encoding="utf-8") as handle:
        graph = json.load(handle)
    validated = FeatureGraphValidator().validate(graph)
    require_validation = payload.get("require_geometry_validation", False)
    if not isinstance(require_validation, bool):
        raise ValueError("require_geometry_validation must be an explicit boolean")
    if require_validation and not validated["graph"].get("acceptance_criteria"):
        raise ValueError("G3 execution requires non-empty Feature Graph acceptance_criteria")
    supported = {"sketch_profile", "extrude", "cut_extrude"}
    graph_nodes = validated["graph"]["nodes"]
    unsupported = sorted(set(node["operation"] for node in graph_nodes) - supported)
    if unsupported:
        raise ValueError("G2 does not support Feature Graph operations: " + ", ".join(unsupported))
    by_id = {node["id"]: node for node in graph_nodes}
    sketch_consumers = dict((node["id"], 0) for node in graph_nodes
                            if node["operation"] == "sketch_profile")
    for node in graph_nodes:
        operation = node["operation"]
        if operation == "sketch_profile" and not isinstance(node.get("geometry"), dict):
            raise ValueError("G2 execution requires explicit sketch_profile.geometry")
        if operation in ("extrude", "cut_extrude"):
            profile_deps = [dep for dep in node.get("depends_on", [])
                            if by_id[dep]["operation"] == "sketch_profile"]
            if len(profile_deps) != 1:
                raise ValueError("G2 extrude/cut_extrude requires exactly one sketch_profile dependency")
            sketch_consumers[profile_deps[0]] += 1
    unused = sorted(node_id for node_id, count in sketch_consumers.items() if count != 1)
    if unused:
        raise ValueError("Each G2 sketch_profile must be consumed by exactly one extrude/cut_extrude: "
                         + ", ".join(unused))
    return graph_path, output_path, template_path, approval, context, require_validation


def _run_feature_graph_part(payload):
    graph_path, output_path, template_path, approval, context, require_validation = _validate_feature_graph_payload(payload)
    if os.name != "nt":
        return "BLOCKED", {}, {
            "code": "SOLIDWORKS_WINDOWS_REQUIRED",
            "message": "SolidWorks COM execution is supported only on Windows",
        }
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import comtypes
    comtypes.CoInitialize()
    captured = io.StringIO()
    try:
        import solidworks_feature_executor
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            result = solidworks_feature_executor.execute_feature_graph(
                graph_path, output_path, template_path,
                execution_context={
                    "approval_ref": approval["approval_ref"],
                    "reviewer": approval["reviewer"],
                    "plan_fingerprint": approval["plan_fingerprint"],
                    "workflow_context": context,
                },
            )
        artifact = result.get("artifact") or {}
        if (result.get("execution_state") != "SUCCEEDED"
                or artifact.get("saved_verified") is not True
                or not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0):
            return "FAILED", {"executor_result": result}, {
                "code": "FEATURE_GRAPH_NATIVE_VERIFICATION_FAILED",
                "message": "Native Feature Graph executor did not pass saved-part verification",
            }
        validation = result.get("geometry_validation") or {}
        if require_validation and validation.get("status") != "PASS":
            return "FAILED", result, {
                "code": "NATIVE_GEOMETRY_ACCEPTANCE_FAILED",
                "message": "Native part failed one or more required geometry acceptance checks",
                "details": {
                    "artifact_path": artifact.get("path"),
                    "artifact_lifecycle": artifact.get("lifecycle"),
                    "validation_evidence": result.get("validation_evidence"),
                    "failures": validation.get("failures", []),
                },
            }
        artifact.update({
            "approval_ref": approval["approval_ref"],
            "reviewer": approval["reviewer"],
            "plan_fingerprint": approval["plan_fingerprint"],
            "workflow_context": context,
        })
        result["artifact"] = artifact
        result["log_tail"] = captured.getvalue()[-MAX_LOG_CHARS:]
        return "SUCCEEDED", result, None
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _run_assembly_quality(payload):
    assembly_path, report_path, roots, approval, context = _validate_assembly_quality_payload(payload)
    if os.name != "nt":
        return "BLOCKED", {}, {
            "code": "SOLIDWORKS_WINDOWS_REQUIRED",
            "message": "SolidWorks COM execution is supported only on Windows",
        }
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import comtypes
    comtypes.CoInitialize()
    captured = io.StringIO()
    try:
        import assembly_quality_executor
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            result = assembly_quality_executor.validate_saved_assembly(
                assembly_path, report_path,
            )
        if not os.path.isfile(report_path) or os.path.getsize(report_path) <= 0:
            return "FAILED", {"quality": result}, {
                "code": "ASSEMBLY_QUALITY_REPORT_MISSING",
                "message": "Quality executor did not persist its report",
            }
        result["artifact"] = {
            "report_path": report_path,
            "sha256": _sha256_file(report_path),
            "size_bytes": os.path.getsize(report_path),
            "document_type": "JSON",
            "assembly_path": assembly_path,
            "approval_ref": approval["approval_ref"],
            "reviewer": approval["reviewer"],
            "plan_fingerprint": approval["plan_fingerprint"],
            "workflow_context": context,
        }
        result["log_tail"] = captured.getvalue()[-MAX_LOG_CHARS:]
        return "SUCCEEDED", result, None
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def _validate_execute_repair_payload(payload):
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    source_path = _path_in_roots(payload.get("assembly_path"), roots, True)
    quality_path = _path_in_roots(payload.get("quality_report_path"), roots, True)
    plan_path = _path_in_roots(payload.get("repair_plan_path"), roots, True)
    output_path = os.path.abspath(payload.get("output_path") or "")
    post_report_path = os.path.abspath(payload.get("post_quality_report_path") or "")
    _path_in_roots(os.path.dirname(output_path), roots, False)
    _path_in_roots(os.path.dirname(post_report_path), roots, False)
    if not os.path.isfile(source_path) or os.path.splitext(source_path)[1].lower() != ".sldasm":
        raise ValueError("assembly_path must be an existing .SLDASM file")
    if not os.path.isfile(quality_path) or os.path.splitext(quality_path)[1].lower() != ".json":
        raise ValueError("quality_report_path must be an existing G5 JSON report")
    if not os.path.isfile(plan_path) or os.path.splitext(plan_path)[1].lower() != ".json":
        raise ValueError("repair_plan_path must be an existing G6 JSON plan")
    if os.path.splitext(output_path)[1].lower() != ".sldasm" or os.path.exists(output_path):
        raise ValueError("output_path must be a new, non-existing .SLDASM path")
    if os.path.splitext(post_report_path)[1].lower() != ".json" or os.path.exists(post_report_path):
        raise ValueError("post_quality_report_path must be a new, non-existing JSON path")
    if os.path.normcase(os.path.realpath(source_path)) == os.path.normcase(os.path.realpath(output_path)):
        raise ValueError("Repair output must not overwrite the source assembly")
    if os.path.normcase(os.path.realpath(quality_path)) in {
            os.path.normcase(os.path.realpath(output_path)),
            os.path.normcase(os.path.realpath(post_report_path))}:
        raise ValueError("Repair output/report paths must not overwrite G5 source evidence")
    from swwb_core.assembly_repair import _fingerprint
    with open(plan_path, "r", encoding="utf-8") as handle:
        plan = json.load(handle)
    with open(quality_path, "r", encoding="utf-8") as handle:
        quality_report = json.load(handle)
    if not isinstance(plan, dict) or plan.get("schema_version") != "swwb.assembly-repair-plan.v1":
        raise ValueError("Unsupported G6 repair plan schema")
    supplied_fp = plan.get("plan_fingerprint")
    body = dict(plan)
    body.pop("plan_fingerprint", None)
    if not isinstance(supplied_fp, str) or _fingerprint(body) != supplied_fp:
        raise ValueError("G6 repair plan fingerprint is invalid")
    if payload.get("expected_repair_plan_fingerprint") != supplied_fp:
        raise ValueError("G6 repair plan differs from the completed planner output")
    expected_artifact_hash = payload.get("expected_repair_plan_artifact_sha256")
    if not isinstance(expected_artifact_hash, str) or _sha256_file(plan_path) != expected_artifact_hash:
        raise ValueError("G6 repair plan artifact hash differs from the completed planner output")
    if os.path.normcase(os.path.realpath(plan.get("assembly_path", ""))) != os.path.normcase(os.path.realpath(source_path)):
        raise ValueError("G6 plan source assembly path does not match execution source")
    source_hash = _sha256_file(source_path)
    if plan.get("baseline_assembly_sha256") != source_hash:
        raise ValueError("Source assembly hash differs from the G6 repair baseline")
    if plan.get("quality_report_fingerprint") != _fingerprint(quality_report):
        raise ValueError("G5 report content differs from the G6 plan evidence fingerprint")
    context = payload.get("workflow_context")
    if not isinstance(context, dict):
        raise ValueError("Database-bound workflow_context is required for native repair")
    for key in ("run_id", "task_id", "attempt_id", "worker_id", "input_fingerprint"):
        if not isinstance(context.get(key), str) or not context[key].strip():
            raise ValueError("workflow_context field is required: " + key)
    if (isinstance(context.get("attempt_number"), bool)
            or not isinstance(context.get("attempt_number"), int)
            or context["attempt_number"] < 1):
        raise ValueError("workflow_context.attempt_number must be a positive integer")
    approval = payload.get("approval")
    proposals = plan.get("proposals")
    if not isinstance(proposals, list):
        raise ValueError("G6 proposals must be a list")
    if proposals:
        if not isinstance(approval, dict) or approval.get("approved") is not True:
            raise ValueError("Independent approval of the exact G6 repair plan is required")
        for key in ("approval_ref", "reviewer", "reason"):
            if not isinstance(approval.get(key), str) or not approval[key].strip():
                raise ValueError("Repair approval field is required: " + key)
        if approval.get("plan_fingerprint") != supplied_fp:
            raise ValueError("Approval is not bound to this exact G6 repair plan")
        if approval.get("independent_engineer") is not True:
            raise ValueError("Independent engineer attestation is required for native repair")
        if approval.get("attempt_number") != context["attempt_number"]:
            raise ValueError("Repair approval attempt number does not match this worker attempt")
    return source_path, quality_path, plan_path, output_path, post_report_path, roots, plan, approval


def _persist_repair_audit(payload, source_path, quality_path, plan_path,
                             output_path, post_report_path, plan, approval,
                             outcome, result=None, cleanup_confirmed=None):
    """Persist a tamper-evident G6.4 record before reporting worker success."""
    from swwb_core.repair_audit import build_repair_audit_record, append_audit_record
    context = payload.get("workflow_context") or {}
    with open(quality_path, "r", encoding="utf-8") as handle:
        pre_quality = json.load(handle)
    pre_ref = {"path": quality_path, "sha256": _sha256_file(quality_path)}
    audit_context = {
        "workflow": {
            "run_id": context.get("run_id"),
            "task_id": context.get("task_id"),
            "attempt": context.get("attempt_number"),
        },
        "source": {"path": source_path, "sha256": _sha256_file(source_path)},
        "plan": plan,
        "execution": {
            "outcome": outcome,
            "worker_request_id": payload.get("worker_request_id"),
            "derived_output_removed": cleanup_confirmed,
        },
        "pre_quality": pre_quality,
        "pre_quality_evidence": pre_ref,
        "plan_artifact_evidence": {"path": plan_path, "sha256": _sha256_file(plan_path)},
        "source_after_sha256": _sha256_file(source_path),
    }
    if approval:
        audit_context["approval"] = {
            "approval_id": approval.get("approval_ref"),
            "reviewer": approval.get("reviewer"),
            "plan_fingerprint": approval.get("plan_fingerprint"),
            "attempt": approval.get("attempt_number"),
            "independent_engineer_review": approval.get("independent_engineer") is True,
        }
    if outcome == "SUCCESS":
        with open(post_report_path, "r", encoding="utf-8") as handle:
            post_quality = json.load(handle)
        audit_context["post_quality"] = post_quality
        audit_context["post_quality_evidence"] = {
            "path": post_report_path, "sha256": _sha256_file(post_report_path),
        }
        audit_context["output"] = {
            "path": output_path, "sha256": _sha256_file(output_path),
        }
    audit_record = build_repair_audit_record(audit_context)
    ledger_path = os.path.join(os.path.dirname(post_report_path), "repair_audit.jsonl")
    append_audit_record(ledger_path, audit_record)
    return {"path": ledger_path, "record_fingerprint": audit_record["record_fingerprint"],
            "status": audit_record["execution"]["status"]}


def _run_assembly_repair(payload):
    (source_path, quality_path, plan_path, output_path, post_report_path,
     roots, plan, approval) = _validate_execute_repair_payload(payload)
    if not plan.get("proposals"):
        audit = _persist_repair_audit(
            payload, source_path, quality_path, plan_path, output_path,
            post_report_path, plan, approval, "NO_REPAIR_PROPOSALS",
        )
        return "SUCCEEDED", {
            "execution_state": "NO_REPAIR_PROPOSALS",
            "repair_plan_fingerprint": plan["plan_fingerprint"],
            "source_sha256": _sha256_file(source_path),
            "audit": audit,
            "message": "G6 produced no actionable native repair proposals; no CAD file was opened or modified.",
        }, None
    if os.name != "nt":
        return "BLOCKED", {}, {
            "code": "SOLIDWORKS_WINDOWS_REQUIRED",
            "message": "SolidWorks COM repair is supported only on Windows",
        }
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import comtypes
    comtypes.CoInitialize()
    captured = io.StringIO()
    try:
        from swwb_core.assembly_repair import execute_repair_transaction
        from solidworks_repair_executor import SolidWorks2024RepairBackend
        os.makedirs(os.path.dirname(post_report_path), exist_ok=True)
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        backend = SolidWorks2024RepairBackend(
            roots, post_report_path, source_path, _sha256_file(source_path),
        )
        approval_record = {
            "approved": True,
            "plan_fingerprint": approval["plan_fingerprint"],
            "independent_engineer": approval["independent_engineer"],
            "approval_ref": approval["approval_ref"],
            "reviewer": approval["reviewer"],
            "reason": approval["reason"],
        }
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            result = execute_repair_transaction(
                plan, approval_record, source_path, output_path, backend,
            )
        if (result.get("execution_state") != "SUCCEEDED"
                or not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0
                or not os.path.isfile(post_report_path) or os.path.getsize(post_report_path) <= 0):
            return "FAILED", {"repair_result": result}, {
                "code": "ASSEMBLY_REPAIR_ARTIFACT_VERIFICATION_FAILED",
                "message": "Repair transaction did not persist both repaired assembly and G5 report",
            }
        result["artifact"] = {
            "path": output_path, "sha256": _sha256_file(output_path),
            "size_bytes": os.path.getsize(output_path), "document_type": "SLDASM",
            "source_sha256": result["source_sha256_before"],
            "repair_plan_fingerprint": plan["plan_fingerprint"],
            "approval_ref": approval["approval_ref"],
            "reviewer": approval["reviewer"],
            "post_quality_report_path": post_report_path,
            "post_quality_report_sha256": _sha256_file(post_report_path),
        }
        result["audit"] = _persist_repair_audit(
            payload, source_path, quality_path, plan_path, output_path,
            post_report_path, plan, approval, "SUCCESS", result,
        )
        if result["audit"]["status"] != "VERIFIED":
            raise ValueError("G6.4 audit did not verify the successful repair evidence")
        result["log_tail"] = captured.getvalue()[-MAX_LOG_CHARS:]
        return "SUCCEEDED", result, None
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass

def _run_drawing_plan(payload):
    """Create a validated PLAN_ONLY drawing specification without launching COM."""
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    output_path = _path_in_roots(payload.get("output_path"), roots, False)
    if os.path.splitext(output_path)[1].lower() != ".json":
        raise ValueError("drawing plan output_path must end in .json")
    if os.path.exists(output_path):
        raise ValueError("Refusing to overwrite an existing drawing plan")
    model = payload.get("model")
    request = payload.get("request")
    if not isinstance(model, dict) or not isinstance(request, dict):
        raise ValueError("model and request objects are required")
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from swwb_core.drawing_plan import create_drawing_plan, verify_drawing_plan
    plan = create_drawing_plan(model, request, roots)
    verify_drawing_plan(plan)
    parent = os.path.dirname(output_path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    serialized = json.dumps(plan, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    fd = os.open(output_path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(serialized)
        stream.flush()
        os.fsync(stream.fileno())
    return "SUCCEEDED", {
        "plan": plan,
        "artifact": {"path": output_path, "sha256": _sha256_file(output_path),
                     "size_bytes": os.path.getsize(output_path),
                     "document_type": "JSON", "execution_state": "PLAN_ONLY"},
        "cad_host_invoked": False,
    }, None


def _run_drawing_delivery_verification(payload):
    """Verify drawing artifact manifest without opening or modifying CAD documents."""
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    plan_path = _path_in_roots(payload.get("plan_path"), roots, True)
    manifest_path = _path_in_roots(payload.get("manifest_path"), roots, True)
    output_path = _path_in_roots(payload.get("output_path"), roots, False)
    for path in (plan_path, manifest_path):
        if not os.path.isfile(path) or os.path.splitext(path)[1].lower() != ".json":
            raise ValueError("plan_path and manifest_path must be existing JSON files")
    if os.path.splitext(output_path)[1].lower() != ".json" or os.path.exists(output_path):
        raise ValueError("output_path must be a new JSON file")
    with open(plan_path, "r", encoding="utf-8") as stream:
        plan = json.load(stream)
    with open(manifest_path, "r", encoding="utf-8") as stream:
        manifest = json.load(stream)
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from swwb_core.drawing_delivery import verify_drawing_delivery
    report = verify_drawing_delivery(plan, manifest, roots)
    parent = os.path.dirname(output_path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    serialized = json.dumps(report, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False)
    fd = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(serialized)
        stream.flush()
        os.fsync(stream.fileno())
    return "SUCCEEDED", {
        "report": report,
        "artifact": {"path": output_path, "sha256": _sha256_file(output_path),
                     "size_bytes": os.path.getsize(output_path),
                     "document_type": "JSON", "status": report["status"]},
        "cad_host_invoked": False,
    }, None


def _run_revision_impact(payload):
    """Analyze immutable baseline differences without touching CAD documents."""
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    output_path = _path_in_roots(payload.get("output_path"), roots, False)
    if os.path.splitext(output_path)[1].lower() != ".json" or os.path.exists(output_path):
        raise ValueError("output_path must be a new JSON file")
    previous = payload.get("previous_baseline")
    current = payload.get("current_baseline")
    if not isinstance(previous, dict) or not isinstance(current, dict):
        raise ValueError("previous_baseline and current_baseline objects are required")
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from swwb_core.revision_impact import analyze_revision_impact, verify_revision_impact
    impact = analyze_revision_impact(previous, current, payload.get("dependency_graph"))
    verify_revision_impact(impact)
    parent = os.path.dirname(output_path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    serialized = json.dumps(impact, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False)
    fd = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(serialized)
        stream.flush()
        os.fsync(stream.fileno())
    return "SUCCEEDED", {
        "impact": impact,
        "artifact": {"path": output_path, "sha256": _sha256_file(output_path),
                     "size_bytes": os.path.getsize(output_path),
                     "document_type": "JSON", "execution_state": "PLAN_ONLY"},
        "cad_host_invoked": False,
    }, None


def _run_baseline_snapshot(payload):
    """Create a content-addressed frozen-baseline candidate without CAD mutation."""
    roots = payload.get("allowed_roots")
    if not isinstance(roots, list) or not roots:
        raise ValueError("allowed_roots must be a non-empty list")
    output_path = _path_in_roots(payload.get("output_path"), roots, False)
    if os.path.splitext(output_path)[1].lower() != ".json" or os.path.exists(output_path):
        raise ValueError("output_path must be a new JSON file")
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from swwb_core.baseline_snapshot import create_baseline_snapshot, verify_baseline_snapshot
    snapshot = create_baseline_snapshot(
        payload.get("project_id"), payload.get("revision_label"),
        payload.get("design_input"), payload.get("design_contract"),
        payload.get("feature_graph"), payload.get("dependency_graph"),
        payload.get("artifacts"), roots,
    )
    verify_baseline_snapshot(snapshot, roots, verify_files=True)
    parent = os.path.dirname(output_path)
    if not os.path.isdir(parent):
        os.makedirs(parent)
    serialized = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False)
    fd = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(serialized)
        stream.flush()
        os.fsync(stream.fileno())
    return "SUCCEEDED", {
        "baseline": snapshot,
        "artifact": {"path": output_path, "sha256": _sha256_file(output_path),
                     "size_bytes": os.path.getsize(output_path),
                     "document_type": "JSON", "execution_state": "BASELINE_FROZEN_CANDIDATE"},
        "cad_host_invoked": False,
    }, None


def _run_probe():
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import sw_native
    ok, detail = sw_native.probe_host()
    if not ok:
        return "BLOCKED", {}, {
            "code": "SOLIDWORKS_HOST_UNAVAILABLE",
            "message": "SolidWorks host prerequisites are not available",
            "details": {"probe": detail},
        }
    return "SUCCEEDED", {"host_ready": True, "probe": detail}, None


def _run_assembly_recipe(payload):
    recipe_path, output_path, roots, approval, context, assembly_contract = _validate_build_payload(payload)
    if os.name != "nt":
        return "BLOCKED", {}, {
            "code": "SOLIDWORKS_WINDOWS_REQUIRED",
            "message": "SolidWorks COM execution is supported only on Windows",
        }
    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import comtypes
    comtypes.CoInitialize()
    captured = io.StringIO()
    try:
        import build_assembly
        log_dir = os.path.join(os.path.dirname(output_path), "logs")
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            exit_code = build_assembly.run(
                recipe_path, output_path, log_dir, None, None,
            )
        summary_path = os.path.join(
            os.path.dirname(output_path), "review", "native_build.json",
        )
        summary = {}
        if os.path.isfile(summary_path):
            with open(summary_path, "r", encoding="utf-8") as handle:
                summary = json.load(handle)
        valid = (
            exit_code == 0 and summary.get("saved") is True
            and summary.get("saved_verified") is True
            and os.path.isfile(output_path) and os.path.getsize(output_path) > 0
        )
        if not valid:
            return "FAILED", {"exit_code": exit_code, "summary": summary,
                              "log_tail": captured.getvalue()[-MAX_LOG_CHARS:]}, {
                "code": "SOLIDWORKS_ASSEMBLY_BUILD_FAILED",
                "message": "Native builder did not pass its saved-content verification",
            }
        artifact = {
            "path": output_path,
            "sha256": _sha256_file(output_path),
            "size_bytes": os.path.getsize(output_path),
            "document_type": "SLDASM",
            "saved_verified": True,
            "source_recipe": recipe_path,
            "approval_ref": approval["approval_ref"],
            "reviewer": approval["reviewer"],
            "plan_fingerprint": approval["plan_fingerprint"],
            "workflow_context": context,
            "assembly_contract": assembly_contract,
        }
        return "SUCCEEDED", {
            "artifact": artifact, "builder_summary": summary,
            "assembly_contract": assembly_contract,
            "log_tail": captured.getvalue()[-MAX_LOG_CHARS:],
        }, None
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def dispatch(request):
    request = validate_worker_request(request)
    request_id = request["request_id"]
    operation = request["operation"]
    if operation not in SUPPORTED_OPERATIONS:
        return _response(request_id, "BLOCKED", error={
            "code": "WORKER_OPERATION_UNSUPPORTED",
            "message": "Worker operation is not registered: " + operation,
        })
    try:
        if operation == "probe_host":
            status, result, error = _run_probe()
        elif operation == "build_assembly_recipe":
            status, result, error = _run_assembly_recipe(request["payload"])
        elif operation == "build_feature_graph_part":
            status, result, error = _run_feature_graph_part(request["payload"])
        elif operation == "validate_assembly_quality":
            status, result, error = _run_assembly_quality(request["payload"])
        elif operation == "plan_assembly_repairs":
            status, result, error = _run_repair_plan(request["payload"])
        elif operation == "execute_assembly_repair":
            status, result, error = _run_assembly_repair(request["payload"])
        elif operation == "plan_engineering_drawing":
            status, result, error = _run_drawing_plan(request["payload"])
        elif operation == "verify_engineering_drawing_delivery":
            status, result, error = _run_drawing_delivery_verification(request["payload"])
        elif operation == "analyze_revision_impact":
            status, result, error = _run_revision_impact(request["payload"])
        elif operation == "create_revision_baseline":
            status, result, error = _run_baseline_snapshot(request["payload"])
        else:
            status, result, error = "BLOCKED", {}, {
                "code": "WORKER_OPERATION_UNSUPPORTED",
                "message": "Worker operation is not registered",
            }
        return _response(request_id, status, result, error)
    except WorkerProtocolError as exc:
        return _response(request_id, "FAILED", error={
            "code": exc.code, "message": str(exc),
        })
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return _response(request_id, "FAILED", error={
            "code": "WORKER_INPUT_OR_IO_ERROR", "message": str(exc),
        })
    except Exception as exc:
        details = {}
        if getattr(exc, "node_id", None):
            details["node_id"] = exc.node_id
        return _response(request_id, "FAILED", error={
            "code": getattr(exc, "code", "SOLIDWORKS_WORKER_EXCEPTION"),
            "message": type(exc).__name__ + ": " + str(exc),
            "details": details,
        })


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv != ["--stdio"]:
        sys.stderr.write("Usage: solidworks_worker.py --stdio\n")
        return 2
    raw = sys.stdin.buffer.readline(1024 * 1024 + 2)
    if not raw or len(raw) > 1024 * 1024 + 1 or not raw.endswith(b"\n"):
        return 3
    try:
        request = json.loads(raw.decode("utf-8"))
        response = dispatch(request)
    except Exception as exc:
        request_id = ""
        try:
            request_id = json.loads(raw.decode("utf-8")).get("request_id", "")
        except Exception:
            pass
        response = _response(request_id, "FAILED", error={
            "code": getattr(exc, "code", "WORKER_REQUEST_INVALID"),
            "message": str(exc),
        })
    sys.stdout.write(json.dumps(
        response, ensure_ascii=False, allow_nan=False,
        sort_keys=True, separators=(",", ":"),
    ) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
