"""Offline feature-edit planning and guarded worker contract."""
from __future__ import absolute_import

import hashlib
import math
import os

def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _inside_any_root(path, roots):
    canonical = os.path.realpath(path)
    for root in roots:
        root = os.path.realpath(root)
        try:
            if os.path.commonpath([root, canonical]) == root:
                return True
        except ValueError:
            continue
    return False


SUPPORTED_STRATEGIES = frozenset(("PARAMETER_UPDATE", "FEATURE_SUPPRESS",
                                  "REFERENCE_REBIND", "FEATURE_REBUILD"))


class FeatureEditPlanError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


class FeatureEditPlanner(object):
    def plan(self, request, allowed_roots):
        if not isinstance(request, dict):
            raise FeatureEditPlanError("FEATURE_EDIT_REQUEST_INVALID", "Request must be an object")
        required = ("source_revision_id", "source_file_id", "source_path",
                    "source_hash", "configuration", "strategy", "feature_node_id",
                    "output_dir", "output_name", "expected_dependencies")
        missing = [key for key in required if not request.get(key)]
        if missing:
            raise FeatureEditPlanError("FEATURE_EDIT_FIELDS_REQUIRED",
                                       "Missing fields: " + ", ".join(missing))
        if request["strategy"] not in SUPPORTED_STRATEGIES:
            raise FeatureEditPlanError("FEATURE_EDIT_STRATEGY_UNSUPPORTED", "Unsupported edit strategy")
        if not os.path.isfile(request["source_path"]):
            raise FeatureEditPlanError("FEATURE_EDIT_SOURCE_MISSING", "Source file is missing")
        source_path = os.path.realpath(request["source_path"])
        if not _inside_any_root(source_path, allowed_roots):
            raise FeatureEditPlanError("FEATURE_EDIT_SOURCE_PATH_FORBIDDEN",
                                       "Source file is outside registered library roots")
        if _sha256_file(source_path) != request["source_hash"]:
            raise FeatureEditPlanError("FEATURE_EDIT_SOURCE_HASH_MISMATCH",
                                       "Source file hash does not match the requested baseline")
        if not os.path.isdir(request["output_dir"]):
            raise FeatureEditPlanError("FEATURE_EDIT_OUTPUT_DIR_MISSING", "Output directory must exist")
        output_dir = os.path.realpath(request["output_dir"])
        if not _inside_any_root(output_dir, allowed_roots):
            raise FeatureEditPlanError("FEATURE_EDIT_OUTPUT_PATH_FORBIDDEN",
                                       "Output directory is outside registered roots")
        if (request["output_name"] in ("", ".", "..")
                or os.path.basename(request["output_name"]) != request["output_name"]
                or "/" in request["output_name"] or "\\" in request["output_name"]):
            raise FeatureEditPlanError("FEATURE_EDIT_OUTPUT_NAME_INVALID",
                                       "Output name must not contain a path")
        output_path = os.path.join(output_dir, request["output_name"])
        if os.path.exists(output_path):
            raise FeatureEditPlanError("FEATURE_EDIT_OUTPUT_EXISTS", "Refusing to overwrite output")
        dependencies = request["expected_dependencies"]
        if (not isinstance(dependencies, list)
                or any(not isinstance(item, str) or not item.strip() for item in dependencies)
                or len(dependencies) != len(set(dependencies))):
            raise FeatureEditPlanError("FEATURE_EDIT_DEPENDENCIES_INVALID",
                                       "expected_dependencies must be a unique list of non-empty IDs")
        change = request.get("change")
        if request["strategy"] == "PARAMETER_UPDATE":
            if not isinstance(change, dict):
                raise FeatureEditPlanError("FEATURE_EDIT_CHANGE_REQUIRED", "Parameter change is required")
            for key in ("parameter", "expected_current", "target", "unit", "min", "max"):
                if key not in change:
                    raise FeatureEditPlanError("FEATURE_EDIT_CHANGE_REQUIRED",
                                               "Missing change field: " + key)
            values = [change[key] for key in ("expected_current", "target", "min", "max")]
            if any(isinstance(v, bool) for v in values):
                raise FeatureEditPlanError("FEATURE_EDIT_NUMBER_INVALID", "Boolean parameter is forbidden")
            try:
                values = [float(v) for v in values]
            except (TypeError, ValueError):
                raise FeatureEditPlanError("FEATURE_EDIT_NUMBER_INVALID", "Change values must be numeric")
            if any(not math.isfinite(v) for v in values):
                raise FeatureEditPlanError("FEATURE_EDIT_NUMBER_INVALID", "Change values must be finite")
            if change["unit"] not in ("mm", "deg", "rad", "count"):
                raise FeatureEditPlanError("FEATURE_EDIT_UNIT_UNSUPPORTED",
                                           "Parameter unit must be explicit and supported")
            if (values[2] > values[3]
                    or not values[2] <= values[0] <= values[3]
                    or not values[2] <= values[1] <= values[3]):
                raise FeatureEditPlanError("FEATURE_EDIT_OUT_OF_RANGE",
                                           "Baseline and target must be inside approved bounds")
        return {
            "plan_version": "1.0", "strategy": request["strategy"],
            "source_revision_id": request["source_revision_id"],
            "source_file_id": request["source_file_id"],
            "source_path": source_path,
            "source_hash": request["source_hash"],
            "configuration": request["configuration"],
            "feature_node_id": request["feature_node_id"],
            "expected_dependencies": sorted(dependencies),
            "change": dict(change) if isinstance(change, dict) else None,
            "output_path": output_path,
            "execution_state": "PLAN_ONLY",
            "machine_validation_state": "MACHINE_VALIDATION_PENDING",
            "overwrite": False,
        }
