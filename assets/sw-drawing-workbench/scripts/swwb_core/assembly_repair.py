"""G6 deterministic assembly repair proposal and transaction contracts.

Planning is evidence-driven and never edits CAD. Execution requires a separately
approved plan and a registered native backend; absent backend fails closed.
"""
from __future__ import absolute_import

import hashlib
import json
import os

SCHEMA = "swwb.assembly-repair-plan.v1"
SUPPORTED_ACTIONS = frozenset(("ADJUST_MATE_DISTANCE", "SUPPRESS_REDUNDANT_MATE"))
FATAL_ISSUES = frozenset(("GEOMETRIC_INTERFERENCE", "COMPONENT_OVER_CONSTRAINED",
                          "COMPONENT_NO_SOLUTION", "COMPONENT_INVALID_SOLUTION",
                          "MATE_FEATURE_ERROR"))


class RepairPlanError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _require_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise RepairPlanError("REPAIR_INPUT_INVALID", field + " must be a non-empty string")
    return value.strip()


def build_repair_plan(quality_report, repair_context):
    """Produce conservative proposals; never infer an edit from geometry alone."""
    if not isinstance(quality_report, dict) or not isinstance(repair_context, dict):
        raise RepairPlanError("REPAIR_INPUT_INVALID", "quality_report and repair_context must be objects")
    if quality_report.get("schema_version") != "swwb.assembly-quality.v1":
        raise RepairPlanError("REPAIR_QUALITY_SCHEMA_UNSUPPORTED", "Unsupported G5 report schema")
    if quality_report.get("status") not in ("PASS", "WARN", "FAIL"):
        raise RepairPlanError("REPAIR_QUALITY_STATUS_INVALID", "G5 report has no valid engineering status")
    assembly_path = _require_text(repair_context.get("assembly_path"), "assembly_path")
    assembly_sha256 = _require_text(repair_context.get("assembly_sha256"), "assembly_sha256")
    policy = repair_context.get("policy") or {}
    if not isinstance(policy, dict):
        raise RepairPlanError("REPAIR_POLICY_INVALID", "policy must be an object")
    proposals = []
    manual = []
    for index, issue in enumerate(quality_report.get("issues", [])):
        if not isinstance(issue, dict):
            raise RepairPlanError("REPAIR_ISSUE_INVALID", "G5 issue %d is invalid" % index)
        code = issue.get("code")
        if code == "POSSIBLE_INTERFERENCE":
            manual.append({"issue_index": index, "reason": "Possible interference requires engineer review; no geometry edit inferred."})
        elif code == "GEOMETRIC_INTERFERENCE":
            manual.append({"issue_index": index, "reason": "Confirmed penetration needs interface, motion and tolerance context; automatic movement is prohibited."})
        elif code in ("COMPONENT_UNDER_CONSTRAINED", "COMPONENT_UNKNOWN",
                      "COMPONENT_STATUS_UNAVAILABLE", "COMPONENT_AUTOSOLVE_OFF"):
            manual.append({"issue_index": index, "reason": "Mobility may be intentional; no constraint may be added automatically."})
        elif code == "MATE_FEATURE_ERROR":
            manual.append({"issue_index": index, "reason": "Mate feature error does not identify a unique safe edit; MateXpert/engineer diagnosis required."})
        elif code in ("COMPONENT_OVER_CONSTRAINED", "COMPONENT_NO_SOLUTION",
                      "COMPONENT_INVALID_SOLUTION"):
            manual.append({"issue_index": index, "reason": "Constraint conflict requires redundant-mate and mechanism intent analysis; no mate is suppressed automatically."})
        else:
            manual.append({"issue_index": index, "reason": "No reviewed deterministic repair rule exists for this issue."})
    for candidate in policy.get("approved_candidates", []):
        if not isinstance(candidate, dict):
            raise RepairPlanError("REPAIR_POLICY_INVALID", "approved_candidates entries must be objects")
        action = candidate.get("action")
        if action not in SUPPORTED_ACTIONS:
            raise RepairPlanError("REPAIR_ACTION_UNSUPPORTED", "Unsupported repair action: " + str(action))
        required = ("candidate_id", "target_feature", "expected_current", "proposed_value",
                    "rationale", "evidence_ref")
        for key in required:
            _require_text(candidate.get(key), "candidate." + key)
        if (isinstance(candidate.get("issue_index"), bool)
                or not isinstance(candidate.get("issue_index"), int)):
            raise RepairPlanError("REPAIR_POLICY_INVALID", "candidate.issue_index must be an integer G5 issue index")
        if candidate["issue_index"] < 0 or candidate["issue_index"] >= len(quality_report.get("issues", [])):
            raise RepairPlanError("REPAIR_POLICY_INVALID", "candidate.issue_index is outside G5 issues")
        if candidate.get("independent_engineer_review") is not True:
            raise RepairPlanError("REPAIR_REVIEW_REQUIRED", "Candidate must carry independent engineer review")
        if candidate.get("baseline_hash") != assembly_sha256:
            raise RepairPlanError("REPAIR_BASELINE_MISMATCH", "Candidate baseline hash does not match assembly")
        issue_record = quality_report["issues"][candidate["issue_index"]]
        candidate["issue_code"] = issue_record.get("code")
        if action == "ADJUST_MATE_DISTANCE":
            if issue_record.get("code") != "MATE_FEATURE_ERROR":
                raise RepairPlanError("REPAIR_ISSUE_ACTION_MISMATCH",
                                      "Distance-mate adjustment must be tied to a G5 mate-feature error")
            if issue_record.get("feature") and issue_record.get("feature") != candidate.get("target_feature"):
                raise RepairPlanError("REPAIR_TARGET_ISSUE_MISMATCH",
                                      "Target feature does not match the G5 mate-error feature")
            _require_text(candidate.get("configuration_name"), "candidate.configuration_name")
            bounds = candidate.get("bounds")
            if not isinstance(bounds, dict) or not all(isinstance(bounds.get(k), (int, float))
                                                       and not isinstance(bounds.get(k), bool)
                                                       for k in ("min", "max")):
                raise RepairPlanError("REPAIR_BOUNDS_REQUIRED", "Mate distance repair requires numeric min/max bounds")
            if bounds["min"] > bounds["max"]:
                raise RepairPlanError("REPAIR_BOUNDS_INVALID", "Mate distance bounds are reversed")
            try:
                proposed = float(candidate["proposed_value"])
            except (TypeError, ValueError):
                raise RepairPlanError("REPAIR_VALUE_INVALID", "Mate distance proposed_value must be numeric")
            if not bounds["min"] <= proposed <= bounds["max"]:
                raise RepairPlanError("REPAIR_VALUE_OUT_OF_BOUNDS", "Proposed mate distance is outside approved bounds")
        proposals.append(dict(candidate, state="PROPOSED_NOT_EXECUTED"))
    plan = {
        "schema_version": SCHEMA,
        "assembly_path": os.path.abspath(assembly_path),
        "baseline_assembly_sha256": assembly_sha256,
        "quality_report_fingerprint": _fingerprint(quality_report),
        "baseline_quality_status": quality_report["status"],
        "proposals": proposals,
        "manual_review": manual,
        "execution_state": "PLAN_ONLY",
        "approval_required": bool(proposals),
        "safety_rules": [
            "No geometry or mate edits are inferred from interference location alone.",
            "No mate is automatically suppressed based only on over-definition status.",
            "Every edit must be tied to a G5 issue, exact target, expected baseline and engineer-approved bounds.",
            "Execution must use a copy-on-write assembly in a unique run directory.",
            "The original assembly must remain byte-identical.",
            "The repaired copy must pass the full G5 quality gate before acceptance.",
            "Any failed post-check triggers rollback of the derived copy; original source remains untouched.",
        ],
    }
    plan["plan_fingerprint"] = _fingerprint(plan)
    return plan


class NativeRepairBackend(object):
    """Interface for a future SolidWorks 2024 adapter. Never silently emulates CAD."""
    def apply(self, assembly_copy, proposals):
        raise RepairPlanError("SOLIDWORKS_REPAIR_BACKEND_UNAVAILABLE",
                              "No validated SolidWorks native repair adapter is registered")

    def validate(self, assembly_copy):
        raise RepairPlanError("SOLIDWORKS_REPAIR_BACKEND_UNAVAILABLE",
                              "No validated G5 post-repair verifier is registered")


def execute_repair_transaction(plan, approval, source_path, copy_path, backend):
    """Copy-on-write transaction with approval/baseline checks and rollback."""
    if not isinstance(plan, dict) or plan.get("schema_version") != SCHEMA:
        raise RepairPlanError("REPAIR_PLAN_INVALID", "A supported repair plan is required")
    supplied_fingerprint = plan.get("plan_fingerprint")
    fingerprint_body = dict(plan)
    fingerprint_body.pop("plan_fingerprint", None)
    if not isinstance(supplied_fingerprint, str) or _fingerprint(fingerprint_body) != supplied_fingerprint:
        raise RepairPlanError("REPAIR_PLAN_FINGERPRINT_INVALID", "Repair plan content does not match its fingerprint")
    if not isinstance(approval, dict) or approval.get("approved") is not True:
        raise RepairPlanError("REPAIR_APPROVAL_REQUIRED", "Explicit approval is required")
    if approval.get("plan_fingerprint") != plan.get("plan_fingerprint"):
        raise RepairPlanError("REPAIR_APPROVAL_PLAN_MISMATCH", "Approval does not match this exact repair plan")
    if approval.get("independent_engineer") is not True:
        raise RepairPlanError("REPAIR_INDEPENDENT_REVIEW_REQUIRED", "Independent engineer approval is required")
    if not os.path.isfile(source_path):
        raise RepairPlanError("REPAIR_SOURCE_MISSING", "Source assembly does not exist")
    with open(source_path, "rb") as handle:
        source_bytes = handle.read()
    source_hash = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    if source_hash != plan.get("baseline_assembly_sha256"):
        raise RepairPlanError("REPAIR_BASELINE_MISMATCH", "Source assembly changed after planning")
    if os.path.exists(copy_path):
        raise RepairPlanError("REPAIR_OUTPUT_EXISTS", "Refusing to overwrite a repair output")
    if os.path.normcase(os.path.realpath(source_path)) == os.path.normcase(os.path.realpath(copy_path)):
        raise RepairPlanError("REPAIR_SOURCE_OVERWRITE", "Repair output must differ from source")
    import shutil
    shutil.copy2(source_path, copy_path)
    try:
        backend.apply(copy_path, plan.get("proposals", []))
        post = backend.validate(copy_path)
        if not isinstance(post, dict) or post.get("status") != "PASS":
            raise RepairPlanError("REPAIR_POST_VALIDATION_FAILED",
                                  "Repaired copy did not pass the full G5 quality gate")
        with open(source_path, "rb") as handle:
            after = "sha256:" + hashlib.sha256(handle.read()).hexdigest()
        if after != source_hash:
            raise RepairPlanError("REPAIR_SOURCE_MUTATED", "Original assembly changed during repair")
        return {
            "execution_state": "SUCCEEDED",
            "source_sha256_before": source_hash,
            "source_sha256_after": after,
            "derived_assembly_path": os.path.abspath(copy_path),
            "post_repair_quality": post,
            "plan_fingerprint": plan["plan_fingerprint"],
        }
    except Exception:
        try:
            os.remove(copy_path)
        except OSError:
            pass
        raise
