"""Pure assembly quality classification helpers (no COM imports)."""
from __future__ import absolute_import

import math

# swConstrainedStatus_e values returned by IComponent2.GetConstrainedStatus.
CONSTRAINT_STATUS = {
    1: "UNKNOWN",
    2: "UNDER_CONSTRAINED",
    3: "FULLY_CONSTRAINED",
    4: "OVER_CONSTRAINED",
    5: "NO_SOLUTION",
    6: "INVALID_SOLUTION",
    7: "AUTOSOLVE_OFF",
}
FATAL_CONSTRAINTS = frozenset(("OVER_CONSTRAINED", "NO_SOLUTION", "INVALID_SOLUTION"))


class AssemblyQualityError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _finite_nonnegative(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AssemblyQualityError("QUALITY_VALUE_INVALID", field + " must be numeric")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise AssemblyQualityError("QUALITY_VALUE_INVALID", field + " must be finite and non-negative")
    return value


def classify_component_status(code):
    if isinstance(code, bool) or not isinstance(code, int):
        return "STATUS_UNAVAILABLE"
    return CONSTRAINT_STATUS.get(code, "UNRECOGNIZED_STATUS_%s" % code)


def evaluate_quality_snapshot(snapshot):
    """Classify native measurements without inventing unavailable DOF counts."""
    if not isinstance(snapshot, dict):
        raise AssemblyQualityError("QUALITY_SNAPSHOT_INVALID", "Snapshot must be an object")
    if snapshot.get("interference_detection") != "COMPLETED":
        raise AssemblyQualityError("QUALITY_INTERFERENCE_INCOMPLETE",
                                   "Interference detection did not complete")
    interferences = snapshot.get("interferences")
    components = snapshot.get("components")
    mate_errors = snapshot.get("mate_errors")
    if not isinstance(interferences, list) or not isinstance(components, list) or not isinstance(mate_errors, list):
        raise AssemblyQualityError("QUALITY_SNAPSHOT_INVALID",
                                   "interferences, components and mate_errors must be lists")
    issues = []
    for index, item in enumerate(interferences):
        if not isinstance(item, dict):
            raise AssemblyQualityError("QUALITY_INTERFERENCE_RECORD_INVALID",
                                       "Interference record %d is invalid" % index)
        volume = _finite_nonnegative(item.get("volume_mm3"), "interferences[%d].volume_mm3" % index)
        if item.get("ignored") is True:
            continue
        if item.get("possible") is True:
            issues.append({"severity": "WARNING", "code": "POSSIBLE_INTERFERENCE",
                           "index": index, "components": item.get("components", []),
                           "volume_mm3": volume})
        else:
            issues.append({"severity": "ERROR", "code": "GEOMETRIC_INTERFERENCE",
                           "index": index, "components": item.get("components", []),
                           "volume_mm3": volume})
    component_states = []
    for item in components:
        if not isinstance(item, dict):
            raise AssemblyQualityError("QUALITY_COMPONENT_RECORD_INVALID", "Component record is invalid")
        status = classify_component_status(item.get("constraint_status_code"))
        row = dict(item)
        row["constraint_status"] = status
        component_states.append(row)
        if status in FATAL_CONSTRAINTS:
            issues.append({"severity": "ERROR", "code": "COMPONENT_" + status,
                           "component": item.get("name")})
        elif status in ("UNDER_CONSTRAINED", "UNKNOWN", "STATUS_UNAVAILABLE", "AUTOSOLVE_OFF") or status.startswith("UNRECOGNIZED"):
            issues.append({"severity": "WARNING", "code": "COMPONENT_" + status,
                           "component": item.get("name")})
    for item in mate_errors:
        if not isinstance(item, dict):
            raise AssemblyQualityError("QUALITY_MATE_RECORD_INVALID", "Mate error record is invalid")
        code = item.get("error_code")
        if code not in (0, None):
            issues.append({"severity": "ERROR" if item.get("is_warning") is not True else "WARNING",
                           "code": "MATE_FEATURE_ERROR", "feature": item.get("name"),
                           "feature_type": item.get("type"), "error_code": code,
                           "is_warning": bool(item.get("is_warning"))})
    errors = sum(1 for issue in issues if issue["severity"] == "ERROR")
    warnings = sum(1 for issue in issues if issue["severity"] == "WARNING")
    status = "FAIL" if errors else ("WARN" if warnings else "PASS")
    return {
        "schema_version": "swwb.assembly-quality.v1",
        "status": status,
        "summary": {
            "interference_count": len(interferences),
            "component_count": len(components),
            "mate_error_count": len(mate_errors),
            "error_count": errors,
            "warning_count": warnings,
        },
        "components": component_states,
        "issues": issues,
        "limitations": [
            "GetConstrainedStatus is a component constraint classification, not an exact numeric degree-of-freedom count.",
            "Motion-study DOF and redundant-mate analysis are not calculated by this report.",
            "Interference detection excludes coincident contact by default; contact is not classified as penetration.",
            "Tolerance fit, clearance stack, strength, fatigue, thermal effects and manufacturability are not evaluated.",
        ],
    }
