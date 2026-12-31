"""Versioned, deterministic Feature Graph IR and offline validator.

This module deliberately has no SolidWorks dependency. Validation/planning results
are software evidence only; they do not establish native CAD execution success.
"""
from __future__ import absolute_import

import copy
import json
import math

FEATURE_GRAPH_SCHEMA_VERSION = "1.0"

ALLOWED_OPERATIONS = frozenset({
    "datum_plane", "datum_axis", "sketch_profile", "extrude", "cut_extrude",
    "revolve", "cut_revolve", "hole", "fillet", "chamfer", "shell",
    "pattern_linear", "pattern_circular", "mirror", "boolean_union",
    "boolean_subtract",
})
REQUIRED_PARAMETER_NAMES = {
    "extrude": ("depth",), "cut_extrude": ("depth",),
    "revolve": ("angle",), "cut_revolve": ("angle",),
    "hole": ("diameter", "depth"),
    "fillet": ("radius",), "chamfer": ("distance",),
    "shell": ("thickness",),
    "pattern_linear": ("count", "spacing"),
    "pattern_circular": ("count", "angle"),
}
LENGTH_UNITS = frozenset(("mm",))
ANGLE_UNITS = frozenset(("rad", "deg"))
SCHEMA_KEYS = frozenset(("schema_version", "graph_id", "units", "nodes", "provenance"))
NODE_KEYS = frozenset(("id", "operation", "parameters", "depends_on",
                       "references", "output_role", "geometry_assertions", "provenance", "geometry"))


class FeatureGraphError(ValueError):
    def __init__(self, code, message, path=None):
        ValueError.__init__(self, message)
        self.code = code
        self.path = path


def _fail(code, message, path=None):
    raise FeatureGraphError(code, message, path)


def _number(value, path):
    if isinstance(value, bool):
        _fail("FEATURE_GRAPH_NUMBER_INVALID", "Boolean is not a numeric parameter", path)
    try:
        number = float(value)
    except (TypeError, ValueError):
        _fail("FEATURE_GRAPH_NUMBER_INVALID", "Parameter must be numeric", path)
    if not math.isfinite(number):
        _fail("FEATURE_GRAPH_NUMBER_INVALID", "Parameter must be finite", path)
    return number


def _stable_topological_order(nodes):
    by_id = dict((node["id"], node) for node in nodes)
    incoming = dict((node_id, set(node.get("depends_on") or [])) for node_id, node in by_id.items())
    ready = sorted(node_id for node_id, deps in incoming.items() if not deps)
    ordered = []
    while ready:
        current = ready.pop(0)
        ordered.append(current)
        for node_id in sorted(incoming):
            if current in incoming[node_id]:
                incoming[node_id].remove(current)
                if not incoming[node_id] and node_id not in ordered and node_id not in ready:
                    ready.append(node_id)
                    ready.sort()
    if len(ordered) != len(nodes):
        _fail("FEATURE_GRAPH_CYCLE", "Feature dependencies contain a cycle", "nodes")
    return ordered


class FeatureGraphValidator(object):
    def validate(self, graph, policy=None):
        if not isinstance(graph, dict):
            _fail("FEATURE_GRAPH_INVALID", "Graph must be an object")
        unknown = set(graph) - SCHEMA_KEYS
        if unknown:
            _fail("FEATURE_GRAPH_UNKNOWN_KEY", "Unknown graph keys: " + ", ".join(sorted(unknown)))
        version = graph.get("schema_version")
        if version != FEATURE_GRAPH_SCHEMA_VERSION:
            _fail("FEATURE_GRAPH_SCHEMA_UNSUPPORTED",
                  "Unsupported Feature Graph schema version: " + str(version), "schema_version")
        graph_id = graph.get("graph_id")
        if not isinstance(graph_id, str) or not graph_id.strip():
            _fail("FEATURE_GRAPH_ID_REQUIRED", "graph_id is required", "graph_id")
        if graph.get("units") != {"length": "mm", "angle": "rad"}:
            _fail("FEATURE_GRAPH_UNITS_INVALID",
                  "Canonical graph units must be length=mm and angle=rad", "units")
        nodes = graph.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            _fail("FEATURE_GRAPH_NODES_REQUIRED", "At least one feature node is required", "nodes")
        ids = set()
        normalized_nodes = []
        for index, raw in enumerate(nodes):
            path = "nodes[%d]" % index
            if not isinstance(raw, dict):
                _fail("FEATURE_GRAPH_NODE_INVALID", "Node must be an object", path)
            extra = set(raw) - NODE_KEYS
            if extra:
                _fail("FEATURE_GRAPH_UNKNOWN_NODE_KEY",
                      "Unknown node keys: " + ", ".join(sorted(extra)), path)
            node_id = raw.get("id")
            if (not isinstance(node_id, str) or not node_id.strip()
                    or len(node_id) > 100 or any(ord(c) < 33 for c in node_id)):
                _fail("FEATURE_GRAPH_NODE_ID_INVALID", "Node id must be a stable non-empty token", path + ".id")
            if node_id in ids:
                _fail("FEATURE_GRAPH_NODE_ID_DUPLICATE", "Node IDs must be unique", path + ".id")
            ids.add(node_id)
            operation = raw.get("operation")
            if operation not in ALLOWED_OPERATIONS:
                _fail("FEATURE_GRAPH_OPERATION_UNSUPPORTED",
                      "Unsupported feature operation: " + str(operation), path + ".operation")
            params = raw.get("parameters", {})
            if not isinstance(params, dict):
                _fail("FEATURE_GRAPH_PARAMETERS_INVALID", "parameters must be an object", path + ".parameters")
            required = REQUIRED_PARAMETER_NAMES.get(operation, ())
            for key in required:
                if key not in params:
                    _fail("FEATURE_GRAPH_PARAMETER_REQUIRED",
                          "Missing required parameter: " + key, path + ".parameters." + key)
            normalized_params = {}
            for key, item in sorted(params.items()):
                ppath = path + ".parameters." + str(key)
                if not isinstance(item, dict) or set(item) - {"value", "unit", "min", "max"}:
                    _fail("FEATURE_GRAPH_PARAMETER_INVALID",
                          "Each parameter requires value, unit, and optional min/max", ppath)
                if "value" not in item or "unit" not in item:
                    _fail("FEATURE_GRAPH_PARAMETER_INVALID", "Parameter value and unit are required", ppath)
                value = _number(item["value"], ppath + ".value")
                unit = item["unit"]
                if unit not in LENGTH_UNITS | ANGLE_UNITS | frozenset(("count",)):
                    _fail("FEATURE_GRAPH_UNIT_UNSUPPORTED", "Unsupported explicit parameter unit", ppath + ".unit")
                if key in ("depth", "diameter", "radius", "distance", "thickness", "spacing") and unit != "mm":
                    _fail("FEATURE_GRAPH_UNIT_MISMATCH", "Length parameter must use mm", ppath + ".unit")
                if key == "angle" and unit not in ANGLE_UNITS:
                    _fail("FEATURE_GRAPH_UNIT_MISMATCH", "Angle parameter must use rad or deg", ppath + ".unit")
                if unit == "deg":
                    value = math.radians(value)
                    unit = "rad"
                entry = {"value": value, "unit": unit}
                if "min" in item:
                    minimum = _number(item["min"], ppath + ".min")
                    entry["min"] = math.radians(minimum) if item["unit"] == "deg" else minimum
                if "max" in item:
                    maximum = _number(item["max"], ppath + ".max")
                    entry["max"] = math.radians(maximum) if item["unit"] == "deg" else maximum
                if key in ("depth", "diameter", "radius", "distance", "thickness", "spacing") and value <= 0:
                    _fail("FEATURE_GRAPH_PARAMETER_NONPOSITIVE", "Length parameter must be positive", ppath)
                if unit == "count" and (value <= 0 or int(value) != value):
                    _fail("FEATURE_GRAPH_COUNT_INVALID", "Count must be a positive integer", ppath)
                if "min" in entry and "max" in entry and entry["min"] > entry["max"]:
                    _fail("FEATURE_GRAPH_RANGE_INVALID", "Parameter min exceeds max", ppath)
                if ("min" in entry and value < entry["min"]) or ("max" in entry and value > entry["max"]):
                    _fail("FEATURE_GRAPH_OUT_OF_RANGE", "Parameter value is outside approved bounds", ppath)
                normalized_params[key] = entry
            geometry = raw.get("geometry")
            if operation == "sketch_profile":
                if not isinstance(geometry, dict) or set(geometry) - {"plane", "profile"}:
                    _fail("FEATURE_GRAPH_PROFILE_GEOMETRY_REQUIRED",
                          "sketch_profile requires geometry with plane and profile", path + ".geometry")
                plane = geometry.get("plane")
                if plane not in ("Front Plane", "Top Plane", "Right Plane"):
                    _fail("FEATURE_GRAPH_SKETCH_PLANE_UNSUPPORTED",
                          "Only the three default reference planes are supported in G2", path + ".geometry.plane")
                profile = geometry.get("profile")
                if not isinstance(profile, dict) or profile.get("type") not in ("rectangle", "circle"):
                    _fail("FEATURE_GRAPH_PROFILE_UNSUPPORTED",
                          "G2 supports rectangle and circle sketch profiles only", path + ".geometry.profile")
                allowed_profile_keys = ({"type", "width_mm", "height_mm", "center_mm"}
                                        if profile.get("type") == "rectangle"
                                        else {"type", "diameter_mm", "center_mm"})
                if set(profile) - allowed_profile_keys:
                    _fail("FEATURE_GRAPH_PROFILE_KEY_UNSUPPORTED",
                          "Unknown profile geometry fields", path + ".geometry.profile")
                center = profile.get("center_mm", [0.0, 0.0])
                if (not isinstance(center, list) or len(center) != 2
                        or any(not isinstance(v, (int, float)) or isinstance(v, bool)
                               or not math.isfinite(float(v)) for v in center)):
                    _fail("FEATURE_GRAPH_PROFILE_CENTER_INVALID",
                          "center_mm must contain two finite coordinates", path + ".geometry.profile.center_mm")
                if profile["type"] == "rectangle":
                    for key in ("width_mm", "height_mm"):
                        value = profile.get(key)
                        if (not isinstance(value, (int, float)) or isinstance(value, bool)
                                or not math.isfinite(float(value)) or float(value) <= 0):
                            _fail("FEATURE_GRAPH_PROFILE_DIMENSION_INVALID",
                                  key + " must be a positive finite millimetre value",
                                  path + ".geometry.profile." + key)
                else:
                    value = profile.get("diameter_mm")
                    if (not isinstance(value, (int, float)) or isinstance(value, bool)
                            or not math.isfinite(float(value)) or float(value) <= 0):
                        _fail("FEATURE_GRAPH_PROFILE_DIMENSION_INVALID",
                              "diameter_mm must be a positive finite millimetre value",
                              path + ".geometry.profile.diameter_mm")
            elif geometry is not None:
                _fail("FEATURE_GRAPH_GEOMETRY_NOT_ALLOWED",
                      "geometry is only valid on sketch_profile nodes in G2", path + ".geometry")
            if operation in ("extrude", "cut_extrude"):
                if not any(dep in ids for dep in (raw.get("depends_on") or [])):
                    _fail("FEATURE_GRAPH_FEATURE_DEPENDENCY_REQUIRED",
                          operation + " must depend on a preceding feature node", path + ".depends_on")
            deps = raw.get("depends_on", [])
            if not isinstance(deps, list) or any(not isinstance(x, str) for x in deps):
                _fail("FEATURE_GRAPH_DEPENDENCIES_INVALID", "depends_on must be a list of node IDs", path)
            if len(deps) != len(set(deps)):
                _fail("FEATURE_GRAPH_DEPENDENCIES_DUPLICATE", "Dependencies must be unique", path)
            refs = raw.get("references", [])
            if not isinstance(refs, list):
                _fail("FEATURE_GRAPH_REFERENCES_INVALID", "references must be a list", path)
            for ref in refs:
                if not isinstance(ref, dict) or not ref.get("kind") or not ref.get("semantic_role"):
                    _fail("FEATURE_GRAPH_REFERENCE_INVALID",
                          "References require kind and semantic_role; ordinal-only refs are forbidden", path)
                if ref.get("kind") in ("face_ordinal", "edge_ordinal"):
                    _fail("FEATURE_GRAPH_REFERENCE_ORDINAL_FORBIDDEN",
                          "Face/edge ordinal is not a durable reference identity", path)
            provenance = raw.get("provenance")
            if not isinstance(provenance, dict) or not provenance:
                _fail("FEATURE_GRAPH_PROVENANCE_REQUIRED", "Each node requires provenance", path + ".provenance")
            normalized = copy.deepcopy(raw)
            normalized["parameters"] = normalized_params
            normalized["depends_on"] = sorted(deps)
            normalized["references"] = copy.deepcopy(refs)
            normalized_nodes.append(normalized)
        for index, node in enumerate(normalized_nodes):
            missing = set(node["depends_on"]) - ids
            if missing:
                _fail("FEATURE_GRAPH_DEPENDENCY_MISSING",
                      "Unknown dependencies: " + ", ".join(sorted(missing)), "nodes[%d]" % index)
            for ref in node["references"]:
                target = ref.get("target_node_id")
                if target and target not in ids:
                    _fail("FEATURE_GRAPH_REFERENCE_TARGET_MISSING",
                          "Reference target node does not exist", "nodes[%d].references" % index)
        by_node_id = dict((node["id"], node) for node in normalized_nodes)
        for index, node in enumerate(normalized_nodes):
            if node["operation"] in ("extrude", "cut_extrude"):
                profile_deps = [dep for dep in node["depends_on"]
                                if by_node_id[dep]["operation"] == "sketch_profile"]
                if len(profile_deps) != 1:
                    _fail("FEATURE_GRAPH_PROFILE_DEPENDENCY_REQUIRED",
                          "Each extrude/cut_extrude must depend on exactly one sketch_profile",
                          "nodes[%d].depends_on" % index)
        order = _stable_topological_order(normalized_nodes)
        normalized = {
            "schema_version": FEATURE_GRAPH_SCHEMA_VERSION,
            "graph_id": graph_id.strip(),
            "units": {"length": "mm", "angle": "rad"},
            "nodes": normalized_nodes,
            "provenance": copy.deepcopy(graph.get("provenance") or {}),
        }
        if not isinstance(normalized["provenance"], dict) or not normalized["provenance"]:
            _fail("FEATURE_GRAPH_PROVENANCE_REQUIRED", "Graph provenance is required", "provenance")
        return {"graph": normalized, "topological_order": order, "diagnostics": []}


class FeatureGraphPlanner(object):
    def __init__(self, validator=None):
        self.validator = validator or FeatureGraphValidator()

    def plan(self, graph, source_context=None):
        result = self.validator.validate(graph)
        by_id = dict((node["id"], node) for node in result["graph"]["nodes"])
        steps = []
        for index, node_id in enumerate(result["topological_order"]):
            node = by_id[node_id]
            steps.append({
                "sequence": index + 1, "node_id": node_id,
                "operation": node["operation"],
                "parameters": copy.deepcopy(node["parameters"]),
                "depends_on": list(node["depends_on"]),
                "references": copy.deepcopy(node["references"]),
                "geometry": copy.deepcopy(node.get("geometry")),
                "output_role": node.get("output_role"),
                "geometry_assertions": copy.deepcopy(node.get("geometry_assertions") or []),
            })
        return {
            "plan_version": "1.0", "graph_id": result["graph"]["graph_id"],
            "schema_version": result["graph"]["schema_version"],
            "source_context": copy.deepcopy(source_context or {}),
            "steps": steps, "execution_state": "PLAN_ONLY",
            "machine_validation_state": "MACHINE_VALIDATION_PENDING",
        }

    def diff(self, source_graph, target_graph):
        source = self.validator.validate(source_graph)["graph"]
        target = self.validator.validate(target_graph)["graph"]
        old = dict((n["id"], n) for n in source["nodes"])
        new = dict((n["id"], n) for n in target["nodes"])
        changes = []
        for node_id in sorted(set(old) | set(new)):
            if node_id not in old:
                changes.append({"node_id": node_id, "change": "ADDED"})
            elif node_id not in new:
                changes.append({"node_id": node_id, "change": "REMOVED"})
            elif old[node_id] != new[node_id]:
                changes.append({"node_id": node_id, "change": "MODIFIED"})
        return {"source_graph_id": source["graph_id"],
                "target_graph_id": target["graph_id"], "changes": changes}


class FeatureGraphSerializer(object):
    def __init__(self, validator=None):
        self.validator = validator or FeatureGraphValidator()

    def dumps(self, graph):
        normalized = self.validator.validate(graph)["graph"]
        return json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))

    def loads(self, payload):
        try:
            graph = json.loads(payload)
        except (TypeError, ValueError):
            _fail("FEATURE_GRAPH_JSON_INVALID", "Feature Graph JSON is invalid")
        return self.validator.validate(graph)["graph"]
