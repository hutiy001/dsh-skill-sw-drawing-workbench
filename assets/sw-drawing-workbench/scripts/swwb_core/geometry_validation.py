"""Deterministic geometry acceptance and evidence helpers for D3-G3.

The pure validation layer is deliberately independent of SolidWorks COM so the
same acceptance rules can be exercised in offline CI and applied to native
inspection metrics on the Windows worker.
"""
from __future__ import absolute_import

import hashlib
import json
import math
import os
import tempfile
from datetime import datetime, timezone

SPEC_KEYS = frozenset(("solid_body_count", "volume_mm3",
                       "bounding_box_mm", "face_count",
                       "required_feature_names"))
RANGE_KEYS = frozenset(("min", "max"))


class GeometryValidationError(ValueError):
    def __init__(self, code, message, path=None):
        ValueError.__init__(self, message)
        self.code = code
        self.path = path


def _fail(code, message, path=None):
    raise GeometryValidationError(code, message, path)


def _finite_number(value, path):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail("GEOMETRY_CRITERIA_NUMBER_INVALID", "Expected a finite number", path)
    value = float(value)
    if not math.isfinite(value):
        _fail("GEOMETRY_CRITERIA_NUMBER_INVALID", "Expected a finite number", path)
    return value


def _range(value, path, positive=False):
    if not isinstance(value, dict) or not value or set(value) - RANGE_KEYS:
        _fail("GEOMETRY_CRITERIA_RANGE_INVALID",
              "Range must contain min and/or max only", path)
    result = {}
    for key, raw in value.items():
        number = _finite_number(raw, path + "." + key)
        if positive and number < 0:
            _fail("GEOMETRY_CRITERIA_RANGE_INVALID",
                  "Range values cannot be negative", path + "." + key)
        result[key] = number
    if "min" in result and "max" in result and result["min"] > result["max"]:
        _fail("GEOMETRY_CRITERIA_RANGE_INVALID",
              "Range min must not exceed max", path)
    return result


def normalize_acceptance_criteria(criteria):
    """Validate and normalize the optional graph-level acceptance contract."""
    if criteria is None:
        return None
    if not isinstance(criteria, dict) or not criteria:
        _fail("GEOMETRY_CRITERIA_INVALID",
              "acceptance_criteria must be a non-empty object")
    unknown = set(criteria) - SPEC_KEYS
    if unknown:
        _fail("GEOMETRY_CRITERIA_UNKNOWN_KEY",
              "Unknown acceptance criteria: " + ", ".join(sorted(unknown)))
    result = {}
    if "solid_body_count" in criteria:
        value = criteria["solid_body_count"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            _fail("GEOMETRY_CRITERIA_BODY_COUNT_INVALID",
                  "solid_body_count must be a positive integer")
        result["solid_body_count"] = value
    if "volume_mm3" in criteria:
        result["volume_mm3"] = _range(criteria["volume_mm3"], "volume_mm3", True)
    if "bounding_box_mm" in criteria:
        box = criteria["bounding_box_mm"]
        if not isinstance(box, dict) or set(box) != {"x", "y", "z"}:
            _fail("GEOMETRY_CRITERIA_BBOX_INVALID",
                  "bounding_box_mm must define x, y and z ranges")
        result["bounding_box_mm"] = {
            axis: _range(box[axis], "bounding_box_mm." + axis, True)
            for axis in ("x", "y", "z")
        }
    if "face_count" in criteria:
        face = criteria["face_count"]
        if isinstance(face, bool) or not isinstance(face, int) or face < 1:
            _fail("GEOMETRY_CRITERIA_FACE_COUNT_INVALID",
                  "face_count must be a positive integer")
        result["face_count"] = face
    if "required_feature_names" in criteria:
        names = criteria["required_feature_names"]
        if (not isinstance(names, list) or not names
                or any(not isinstance(name, str) or not name.strip() for name in names)
                or len(names) != len(set(names))):
            _fail("GEOMETRY_CRITERIA_FEATURE_NAMES_INVALID",
                  "required_feature_names must be a unique non-empty list of names")
        result["required_feature_names"] = list(names)
    return result


def _metric_range_check(name, actual, expected, checks, failures):
    if actual is None:
        checks.append({"metric": name, "status": "UNAVAILABLE",
                       "expected": expected, "actual": None})
        failures.append(name + ": metric unavailable from SolidWorks inspection")
        return
    actual = _finite_number(actual, "metrics." + name)
    passed = True
    if "min" in expected and actual < expected["min"]:
        passed = False
    if "max" in expected and actual > expected["max"]:
        passed = False
    checks.append({"metric": name, "status": "PASS" if passed else "FAIL",
                   "expected": expected, "actual": actual})
    if not passed:
        failures.append(name + ": actual value outside accepted range")


def validate_geometry_metrics(criteria, metrics):
    """Return a stable PASS/FAIL report. Missing required metrics fail closed."""
    normalized = normalize_acceptance_criteria(criteria)
    if normalized is None:
        return {
            "schema_version": "swwb.geometry-validation.v1",
            "status": "NOT_REQUESTED", "checks": [], "failures": [],
            "criteria": None, "metrics": metrics or {},
        }
    if not isinstance(metrics, dict):
        _fail("GEOMETRY_METRICS_INVALID", "metrics must be an object")
    checks, failures = [], []
    if "solid_body_count" in normalized:
        actual = metrics.get("solid_body_count")
        passed = (isinstance(actual, int) and not isinstance(actual, bool)
                  and actual == normalized["solid_body_count"])
        checks.append({"metric": "solid_body_count",
                       "status": "PASS" if passed else "FAIL",
                       "expected": normalized["solid_body_count"],
                       "actual": actual})
        if not passed:
            failures.append("solid_body_count: body count mismatch or unavailable")
    if "volume_mm3" in normalized:
        _metric_range_check("volume_mm3", metrics.get("volume_mm3"),
                            normalized["volume_mm3"], checks, failures)
    if "bounding_box_mm" in normalized:
        actual_box = metrics.get("bounding_box_mm")
        for axis in ("x", "y", "z"):
            actual = actual_box.get(axis) if isinstance(actual_box, dict) else None
            _metric_range_check("bounding_box_mm." + axis, actual,
                                normalized["bounding_box_mm"][axis],
                                checks, failures)
    if "face_count" in normalized:
        actual = metrics.get("face_count")
        passed = (isinstance(actual, int) and not isinstance(actual, bool)
                  and actual == normalized["face_count"])
        checks.append({"metric": "face_count",
                       "status": "PASS" if passed else "FAIL",
                       "expected": normalized["face_count"], "actual": actual})
        if not passed:
            failures.append("face_count: face count mismatch or unavailable")
    if "required_feature_names" in normalized:
        actual = metrics.get("feature_names")
        actual_set = set(actual) if isinstance(actual, list) else set()
        missing = sorted(set(normalized["required_feature_names"]) - actual_set)
        checks.append({"metric": "required_feature_names",
                       "status": "PASS" if not missing else "FAIL",
                       "expected": normalized["required_feature_names"],
                       "actual": sorted(actual_set), "missing": missing})
        if missing:
            failures.append("required_feature_names: missing " + ", ".join(missing))
    return {
        "schema_version": "swwb.geometry-validation.v1",
        "status": "PASS" if not failures else "FAIL",
        "checks": checks, "failures": failures,
        "criteria": normalized, "metrics": metrics,
    }


def _safe_call(obj, name):
    try:
        value = getattr(obj, name)
        return value() if callable(value) else value
    except Exception:
        return None


def inspect_native_part(doc, sw_native):
    """Read-only native geometry snapshot; unavailable COM metrics stay null."""
    bodies = sw_native._bodies(doc)
    face_count = 0
    volumes = []
    body_boxes = []
    solid_flags = []
    for body in bodies:
        solid_flag = _safe_call(body, "IsSolid")
        if isinstance(solid_flag, bool):
            solid_flags.append(solid_flag)
        elif isinstance(solid_flag, int) and solid_flag in (0, 1):
            solid_flags.append(bool(solid_flag))
        else:
            solid_flags.append(None)
        faces = list(sw_native._faces(body))
        face_count += len(faces)
        volume = _safe_call(body, "GetVolume")
        if volume is not None:
            try:
                volume = float(volume)
                if math.isfinite(volume) and volume >= 0:
                    volumes.append(volume * 1e9)  # m^3 -> mm^3
            except (TypeError, ValueError):
                pass
        body_box = _safe_call(body, "GetBodyBox")
        if body_box is not None:
            try:
                values = [float(x) for x in body_box]
                if len(values) >= 6 and all(math.isfinite(x) for x in values[:6]):
                    body_boxes.append(values[:6])
            except (TypeError, ValueError):
                pass
        if body_box is None and faces:
            face_boxes = [sw_native._face_box(face) for face in faces]
            face_boxes = [box for box in face_boxes if box and len(box) >= 6]
            if face_boxes:
                body_boxes.append([
                    min(box[0] for box in face_boxes),
                    min(box[1] for box in face_boxes),
                    min(box[2] for box in face_boxes),
                    max(box[3] for box in face_boxes),
                    max(box[4] for box in face_boxes),
                    max(box[5] for box in face_boxes),
                ])
    feature_names = []
    for _type_name, feature, _specific in sw_native._walk_features(doc):
        name = _safe_call(feature, "Name")
        if name:
            feature_names.append(str(name))
    bbox = None
    if bodies and len(body_boxes) == len(bodies):
        bbox = {
            "x": (max(box[3] for box in body_boxes) -
                  min(box[0] for box in body_boxes)) * 1000.0,
            "y": (max(box[4] for box in body_boxes) -
                  min(box[1] for box in body_boxes)) * 1000.0,
            "z": (max(box[5] for box in body_boxes) -
                  min(box[2] for box in body_boxes)) * 1000.0,
        }
    solid_body_count = (sum(1 for flag in solid_flags if flag is True)
                        if bodies and all(flag is not None for flag in solid_flags)
                        else None)
    return {
        "body_count": len(bodies),
        "solid_body_count": solid_body_count,
        "face_count": face_count if bodies else None,
        "volume_mm3": sum(volumes) if len(volumes) == len(bodies) and bodies else None,
        "bounding_box_mm": bbox,
        "feature_names": sorted(set(feature_names)),
        "inspection_sources": {
            "body_enumerator": "sw_native._bodies",
            "face_enumerator": "sw_native._faces",
            "volume_method": "IBody2.GetVolume when available",
            "bounding_box_method": "IBody2.GetBodyBox or aggregate face GetBox",
        },
    }


def write_evidence_report(path, report):
    """Atomically write deterministic JSON content; caller owns path policy."""
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        raise IOError("Evidence report directory does not exist")
    payload = dict(report)
    payload["created_at_utc"] = datetime.now(timezone.utc).isoformat()
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=".swwb-validation-", suffix=".tmp",
                                     dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.exists(path):
            raise IOError("Refusing to overwrite existing geometry evidence report")
        if os.name == "nt":
            # Windows rename is atomic and fails when the destination exists.
            os.rename(temporary, path)
        else:
            # POSIX hard-link creation is atomic and never replaces an existing file.
            os.link(temporary, path)
            os.remove(temporary)
    except Exception:
        try:
            if os.path.exists(temporary):
                os.remove(temporary)
        except OSError:
            pass
        raise
    digest = hashlib.sha256(encoded).hexdigest()
    return {"path": os.path.abspath(path), "size_bytes": len(encoded),
            "sha256": "sha256:" + digest}
