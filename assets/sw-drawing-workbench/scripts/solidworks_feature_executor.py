"""Strict-subset Feature Graph to native SolidWorks part executor.

G2 supports only named default planes, rectangle/circle sketches, blind boss
extrudes and blind cut extrudes. Unsupported graph nodes fail closed. This
module is imported only inside the isolated Windows worker.
"""
from __future__ import absolute_import

import hashlib
import json
import math
import os

from swwb_core.feature_graph import FeatureGraphValidator, FeatureGraphError
from swwb_core.geometry_validation import (
    inspect_native_part, validate_geometry_metrics, write_evidence_report,
)

SUPPORTED = frozenset(("sketch_profile", "extrude", "cut_extrude"))


class NativeFeatureExecutionError(RuntimeError):
    def __init__(self, code, message, node_id=None):
        RuntimeError.__init__(self, message)
        self.code = code
        self.node_id = node_id


def _mm(value):
    return float(value) / 1000.0


def _feature_name(feature):
    try:
        return str(feature.Name)
    except Exception:
        return ""


def _check_rebuild(doc, node_id):
    result = None
    try:
        result = doc.ForceRebuild3(False)
    except Exception as exc:
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_REBUILD_CALL_FAILED", str(exc), node_id)
    if result is False:
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_REBUILD_REJECTED", "SolidWorks rejected feature rebuild", node_id)
    try:
        doc.EditRebuild3()
    except Exception as exc:
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_EDIT_REBUILD_FAILED", str(exc), node_id)


def _select_plane(doc, plane, node_id):
    try:
        doc.ClearSelection2(True)
        ok = doc.Extension.SelectByID2(
            plane, "PLANE", 0.0, 0.0, 0.0, False, 0, None, 0)
    except Exception as exc:
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_SKETCH_PLANE_SELECT_FAILED", str(exc), node_id)
    if not ok:
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_SKETCH_PLANE_NOT_FOUND",
            "Could not select named default plane: " + plane, node_id)


def _create_sketch(doc, node):
    node_id = node["id"]
    geometry = node["geometry"]
    profile = geometry["profile"]
    _select_plane(doc, geometry["plane"], node_id)
    manager = doc.SketchManager
    sketch_open = False
    try:
        manager.InsertSketch(True)
        sketch_open = True
        center = profile.get("center_mm", [0.0, 0.0])
        x, y = _mm(center[0]), _mm(center[1])
        if profile["type"] == "rectangle":
            half_w = _mm(profile["width_mm"]) / 2.0
            half_h = _mm(profile["height_mm"]) / 2.0
            sketch_entity = manager.CreateCenterRectangle(
                x - half_w, y - half_h, 0.0,
                x + half_w, y + half_h, 0.0)
        elif profile["type"] == "circle":
            radius = _mm(profile["diameter_mm"]) / 2.0
            sketch_entity = manager.CreateCircleByRadius(x, y, 0.0, radius)
        else:
            raise NativeFeatureExecutionError(
                "FEATURE_GRAPH_PROFILE_UNSUPPORTED",
                "Unsupported sketch profile type", node_id)
        if sketch_entity is None:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_SKETCH_ENTITY_CREATE_FAILED",
                "SolidWorks returned no sketch entity", node_id)
        manager.InsertSketch(True)
        sketch_open = False
        sketch_feature = doc.FeatureByPositionReverse(0)
        if sketch_feature is None:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_SKETCH_FEATURE_MISSING",
                "Sketch was created but no sketch feature was found", node_id)
        try:
            sketch_feature.Name = node_id
        except Exception as exc:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_SKETCH_RENAME_FAILED", str(exc), node_id)
    except NativeFeatureExecutionError:
        if sketch_open:
            try:
                manager.InsertSketch(True)
            except Exception:
                pass
        raise
    except Exception as exc:
        if sketch_open:
            try:
                manager.InsertSketch(True)
            except Exception:
                pass
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_SKETCH_CREATE_FAILED", str(exc), node_id)
    return {"node_id": node_id, "operation": "sketch_profile",
            "plane": geometry["plane"], "profile_type": profile["type"],
            "status": "SUCCEEDED"}

def _create_feature(doc, node, operation, profile_node_id):
    node_id = node["id"]
    depth = node["parameters"]["depth"]["value"]
    depth_m = _mm(depth)
    if not math.isfinite(depth_m) or depth_m <= 0:
        raise NativeFeatureExecutionError(
            "FEATURE_GRAPH_DEPTH_INVALID", "Feature depth must be positive", node_id)
    try:
        doc.ClearSelection2(True)
        selected = doc.Extension.SelectByID2(
            profile_node_id, "SKETCH", 0.0, 0.0, 0.0, False, 0, None, 0)
        if not selected:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_SKETCH_SELECT_FAILED",
                "Could not select sketch feature: " + profile_node_id, node_id)
        if operation == "extrude":
            feature = doc.FeatureManager.FeatureExtrusion2(
                True, False, False, 0, 0, depth_m, depth_m,
                False, False, False, False, 0.0, 0.0,
                False, False, False, False, True, True, True,
                0, 0.0, False)
        else:
            feature = doc.FeatureManager.FeatureCut3(
                True, False, False, 0, 0, depth_m, depth_m,
                False, False, False, False, 0.0, 0.0,
                False, False, False, False, False, True, True,
                True, True, False, 0.0, 0.0, False)
    except Exception as exc:
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_FEATURE_CREATE_CALL_FAILED", str(exc), node_id)
    if feature is None:
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_FEATURE_CREATE_RETURNED_NULL",
            "SolidWorks returned no feature object", node_id)
    try:
        feature.Name = node_id
    except Exception:
        # Naming is part of the acceptance contract, not a cosmetic best effort.
        raise NativeFeatureExecutionError(
            "SOLIDWORKS_FEATURE_RENAME_FAILED",
            "Could not assign stable feature name: " + node_id, node_id)
    _check_rebuild(doc, node_id)
    return {"node_id": node_id, "operation": operation,
            "feature_name": _feature_name(feature), "depth_mm": depth,
            "status": "SUCCEEDED"}


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def execute_feature_graph(graph_path, output_path, part_template_path, execution_context=None):
    """Build a new SLDPRT. Existing output files are never overwritten."""
    import sw_native

    if not os.path.isfile(graph_path):
        raise NativeFeatureExecutionError("FEATURE_GRAPH_FILE_NOT_FOUND", graph_path)
    if not os.path.isfile(part_template_path):
        raise NativeFeatureExecutionError("SOLIDWORKS_PART_TEMPLATE_NOT_FOUND",
                                          part_template_path)
    if os.path.splitext(part_template_path)[1].lower() != ".prtdot":
        raise NativeFeatureExecutionError("SOLIDWORKS_PART_TEMPLATE_INVALID",
                                          "Part template must be .PRTDOT")
    if os.path.splitext(output_path)[1].lower() != ".sldprt":
        raise NativeFeatureExecutionError("NATIVE_PART_OUTPUT_EXTENSION_INVALID",
                                          "Output must use .SLDPRT")
    if os.path.exists(output_path):
        raise NativeFeatureExecutionError("NATIVE_PART_OVERWRITE_REFUSED",
                                          "Refusing to overwrite an existing part")
    evidence_path = output_path + ".validation.json"
    if os.path.exists(evidence_path):
        raise NativeFeatureExecutionError("GEOMETRY_EVIDENCE_OVERWRITE_REFUSED",
                                          "Refusing to overwrite an existing validation report")
    with open(graph_path, "r", encoding="utf-8") as handle:
        graph = json.load(handle)
    validated = FeatureGraphValidator().validate(graph)
    nodes = {node["id"]: node for node in validated["graph"]["nodes"]}
    order = validated["topological_order"]
    unsupported = [(node_id, nodes[node_id]["operation"])
                   for node_id in order if nodes[node_id]["operation"] not in SUPPORTED]
    if unsupported:
        raise NativeFeatureExecutionError(
            "FEATURE_GRAPH_OPERATION_UNSUPPORTED",
            "G2 executor does not support: " + ", ".join(
                node_id + "=" + operation for node_id, operation in unsupported))
    sketch_consumers = dict((node["id"], 0) for node in validated["graph"]["nodes"]
                            if node["operation"] == "sketch_profile")
    for node_id in order:
        node = nodes[node_id]
        if node["operation"] == "sketch_profile" and not isinstance(node.get("geometry"), dict):
            raise NativeFeatureExecutionError(
                "FEATURE_GRAPH_PROFILE_GEOMETRY_REQUIRED",
                "G2 execution requires explicit sketch_profile.geometry", node_id)
        if node["operation"] in ("extrude", "cut_extrude"):
            profile_deps = [dep for dep in node.get("depends_on", [])
                            if nodes[dep]["operation"] == "sketch_profile"]
            if len(profile_deps) != 1:
                raise NativeFeatureExecutionError(
                    "FEATURE_GRAPH_PROFILE_DEPENDENCY_REQUIRED",
                    "Each native feature must depend on exactly one sketch_profile", node_id)
            sketch_consumers[profile_deps[0]] += 1
    orphan_sketches = sorted(key for key, count in sketch_consumers.items() if count != 1)
    if orphan_sketches:
        raise NativeFeatureExecutionError(
            "FEATURE_GRAPH_SKETCH_CONSUMER_INVALID",
            "Each sketch must be consumed exactly once: " + ", ".join(orphan_sketches))
    if not order:
        raise NativeFeatureExecutionError("FEATURE_GRAPH_EMPTY", "No executable feature nodes")
    for node_id in order:
        node = nodes[node_id]
        if node["operation"] in ("extrude", "cut_extrude"):
            dependencies = [nodes[dep]["operation"] for dep in node["depends_on"]]
            if "sketch_profile" not in dependencies:
                raise NativeFeatureExecutionError(
                    "FEATURE_GRAPH_PROFILE_DEPENDENCY_REQUIRED",
                    "Extrude and cut_extrude must directly depend on a sketch_profile",
                    node_id)

    sw, connection = sw_native.connect(visible=True)
    doc = None
    created_title = None
    evidence = []
    try:
        try:
            sw.INewDocument(part_template_path, 0, 0, 0)
            doc = sw.IActiveDoc2
        except Exception as exc:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_PART_DOCUMENT_CREATE_FAILED", str(exc))
        if doc is None:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_PART_DOCUMENT_MISSING", "No active part document after creation")
        try:
            if int(doc.GetType()) != 1:
                raise NativeFeatureExecutionError(
                    "SOLIDWORKS_DOCUMENT_TYPE_MISMATCH",
                    "Active document is not a native part document")
            created_title = str(doc.GetTitle())
        except NativeFeatureExecutionError:
            raise
        except Exception as exc:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_PART_DOCUMENT_IDENTITY_FAILED", str(exc))
        pending_sketch = None
        for node_id in order:
            node = nodes[node_id]
            operation = node["operation"]
            if operation == "sketch_profile":
                pending_sketch = node_id
                evidence.append(_create_sketch(doc, node))
            elif operation in ("extrude", "cut_extrude"):
                if pending_sketch not in node.get("depends_on", []):
                    raise NativeFeatureExecutionError(
                        "FEATURE_GRAPH_SKETCH_NOT_CURRENT",
                        "Feature must consume its directly preceding sketch profile", node_id)
                profile_node_id = next(
                    dep for dep in node["depends_on"]
                    if nodes[dep]["operation"] == "sketch_profile")
                evidence.append(_create_feature(doc, node, operation, profile_node_id))
                pending_sketch = None
        _check_rebuild(doc, "final")
        if not sw_native.save_as(doc, output_path):
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_PART_SAVE_FAILED", "Native part save could not be verified")
        if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_PART_FILE_MISSING", "Saved SLDPRT is missing or empty")
        try:
            metrics = inspect_native_part(doc, sw_native)
        except Exception as exc:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_GEOMETRY_INSPECTION_FAILED", str(exc))
        if metrics.get("solid_body_count") is None:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_SOLID_BODY_CLASSIFICATION_UNAVAILABLE",
                "SolidWorks did not expose a reliable IsSolid classification for every body")
        if metrics["solid_body_count"] < 1:
            raise NativeFeatureExecutionError(
                "SOLIDWORKS_PART_NO_SOLID_BODY", "Native part contains no solid body")
        criteria = validated["graph"].get("acceptance_criteria")
        validation = validate_geometry_metrics(criteria, metrics)
        report = {
            "schema_version": "swwb.geometry-evidence.v1",
            "graph_id": validated["graph"]["graph_id"],
            "graph_sha256": _sha256(graph_path),
            "artifact_sha256": _sha256(output_path),
            "artifact_path": os.path.abspath(output_path),
            "solidworks_document_title": created_title,
            "execution_context": execution_context or {},
            "criteria": validation.get("criteria"),
            "metrics": metrics,
            "validation": validation,
            "features": evidence,
            "execution_state": "SUCCEEDED",
            "machine_validation_state": (
                "GEOMETRY_VALIDATED" if validation["status"] == "PASS"
                else "GEOMETRY_VALIDATION_FAILED"
                if validation["status"] == "FAIL"
                else "GEOMETRY_VALIDATION_NOT_REQUESTED"
            ),
        }
        try:
            evidence_file = write_evidence_report(evidence_path, report)
        except Exception as exc:
            raise NativeFeatureExecutionError(
                "GEOMETRY_EVIDENCE_WRITE_FAILED", str(exc))
        return {
            "artifact": {
                "path": os.path.abspath(output_path), "document_type": "SLDPRT",
                "size_bytes": os.path.getsize(output_path),
                "sha256": _sha256(output_path),
                "solid_body_count": metrics["solid_body_count"],
                "saved_verified": True, "graph_id": validated["graph"]["graph_id"],
                "lifecycle": ("VERIFIED" if validation["status"] == "PASS"
                              else "QUARANTINED" if validation["status"] == "FAIL"
                              else "UNVERIFIED"),
            },
            "features": evidence, "connection_mode": connection,
            "geometry_metrics": metrics, "geometry_validation": validation,
            "validation_evidence": evidence_file,
            "execution_state": "SUCCEEDED",
            "machine_validation_state": report["machine_validation_state"],
        }
    except Exception:
        # Close only the document created by this worker. Never close the user's
        # other documents or quit an attached SolidWorks application.
        if doc is not None and created_title:
            try:
                sw.CloseDoc(created_title)
            except Exception:
                pass
        # output_path was verified absent before document creation, so any
        # partial file here belongs to this failed attempt.
        try:
            if os.path.isfile(output_path):
                os.remove(output_path)
        except OSError:
            pass
        raise
