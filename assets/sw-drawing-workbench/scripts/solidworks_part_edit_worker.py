#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only-source SolidWorks dimension editor.

The input is a staged copy, never the indexed source. Dimensions must match an
explicit expected-current baseline and approved min/max bounds before changes.
"""
from __future__ import print_function

import json
import math
import hashlib
import os
import re
import sys


def _finite(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prop(obj, name):
    try:
        value = getattr(obj, name)
        return value() if callable(value) else value
    except Exception:
        return None


def _bbox_union(boxes):
    if not boxes:
        return None
    return [
        min(x[0] for x in boxes), min(x[1] for x in boxes),
        min(x[2] for x in boxes), max(x[3] for x in boxes),
        max(x[4] for x in boxes), max(x[5] for x in boxes),
    ]


def _body_box(body, native):
    for name in ("GetBodyBox", "GetBox"):
        try:
            values = [float(x) for x in getattr(body, name)()]
            if len(values) >= 6 and all(_finite(x) for x in values[:6]):
                return values[:6]
        except Exception:
            pass
    boxes = []
    try:
        for face in native._faces(body):
            box = native._face_box(face)
            if box and len(box) >= 6 and all(_finite(x) for x in box[:6]):
                boxes.append(box[:6])
    except Exception:
        pass
    return _bbox_union(boxes)


def _mass_properties(doc):
    for owner in (getattr(doc, "Extension", None), doc):
        if owner is None:
            continue
        try:
            values = [float(x) for x in owner.GetMassProperties(1)]
            if len(values) >= 3 and all(_finite(x) for x in values[:3]):
                return values
        except Exception:
            continue
    return None


def _collect_geometry(doc, native):
    part = doc.QueryInterface(native.load_typelib().IPartDoc)
    bodies = native._bodies(part)
    if not bodies:
        raise RuntimeError("No solid or surface bodies found after rebuild")
    boxes = []
    faces = edges = vertices = 0
    cylinders = {}
    for body in bodies:
        box = _body_box(body, native)
        if box:
            boxes.append(box)
        try:
            faces += int(body.GetFaceCount())
        except Exception:
            faces += sum(1 for _ in native._faces(body))
        try:
            edges += int(body.GetEdgeCount())
        except Exception:
            pass
        try:
            vertices += int(body.GetVertexCount())
        except Exception:
            pass
        for face in native._faces(body):
            try:
                surface = native._surface(face)
                if not surface or not native.is_cylinder(surface):
                    continue
                radius = native.cyl_radius_mm(surface)
                axis = native.cyl_axis(surface)
                if radius is None or not axis:
                    continue
                diameter = round(radius * 2.0, 3)
                key = (diameter, axis)
                cylinders[key] = cylinders.get(key, 0) + 1
            except Exception:
                continue
    box = _bbox_union(boxes)
    if not box:
        raise RuntimeError("Could not obtain a finite body bounding box")
    bbox = [(box[3] - box[0]) * 1000.0,
            (box[4] - box[1]) * 1000.0,
            (box[5] - box[2]) * 1000.0]
    if not all(_finite(x) and float(x) > 0 for x in bbox):
        raise RuntimeError("Invalid bounding-box dimensions")
    props = _mass_properties(doc)
    if not props or props[1] <= 0 or props[2] <= 0:
        raise RuntimeError("SolidWorks mass properties are unavailable or invalid")
    feature_types = {}
    feature_count = 0
    for type_name, feature, specific in native._walk_features(doc):
        kind = str(type_name or "UNKNOWN")
        feature_types[kind] = feature_types.get(kind, 0) + 1
        feature_count += 1
    interfaces = [
        {"kind": "CYLINDRICAL_SURFACE", "diameter_mm": diameter,
         "axis": axis, "count": count}
        for (diameter, axis), count in sorted(cylinders.items())
    ]
    return {
        "bbox_mm": bbox, "volume_mm3": props[1] * 1e9,
        "surface_area_mm2": props[2] * 1e6,
        "solid_count": len(bodies), "face_count": faces,
        "edge_count": edges, "vertex_count": vertices,
        "feature_count": feature_count, "feature_types": feature_types,
        "cylindrical_surface_count": sum(cylinders.values()),
        "geometry_profile": {
            "bbox_mm": bbox, "volume_mm3": props[1] * 1e9,
            "surface_area_mm2": props[2] * 1e6,
            "solid_count": len(bodies), "face_count": faces,
            "edge_count": edges, "vertex_count": vertices,
            "source": "SOLIDWORKS_2024_NATIVE_POST_REBUILD",
            "verification_state": "GEOMETRY_ANALYZED_NOT_ENGINEERING_VERIFIED",
        },
        "interface_profile": {
            "interfaces": interfaces,
            "source": "SOLIDWORKS_2024_CYLINDRICAL_SURFACE_EXTRACTION",
            "confidence": 0.45,
            "verification_state": "INFERRED_GEOMETRY_ONLY",
        },
    }


def execute(request):
    input_path = os.path.realpath(request["input_path"])
    output_path = os.path.realpath(request["output_path"])
    if not os.path.isfile(input_path) or not input_path.lower().endswith(".sldprt"):
        raise ValueError("Input must be an existing staged SLDPRT copy")
    if (os.path.exists(output_path) or not output_path.lower().endswith(".sldprt")
            or os.path.normcase(input_path) == os.path.normcase(output_path)):
        raise ValueError("Output must be a distinct new SLDPRT path")
    dimensions = request.get("dimensions")
    if not isinstance(dimensions, list) or not dimensions:
        raise ValueError("At least one dimension change is required")
    seen = set()
    for item in dimensions:
        if not isinstance(item, dict):
            raise ValueError("Every dimension change must be an object")
        name = str(item.get("name") or "")
        if (not name or len(name) > 128 or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@.-" for ch in name) or name in seen):
            raise ValueError("Invalid or duplicate SolidWorks dimension ID")
        seen.add(name)
        values = [item.get(key) for key in (
            "expected_current_mm", "value_mm", "min_mm", "max_mm",
            "baseline_tolerance_mm")]
        if not all(_finite(value) and float(value) > 0 for value in values):
            raise ValueError("Dimension values, bounds and baseline tolerance must be finite and positive")
        if float(item["min_mm"]) > float(item["max_mm"]):
            raise ValueError("Dimension minimum exceeds maximum")
        if not float(item["min_mm"]) <= float(item["value_mm"]) <= float(item["max_mm"]):
            raise ValueError("Dimension target is outside approved bounds")
    configuration_name = str(request.get("configuration_name") or "").strip()
    if not configuration_name:
        raise ValueError("Target SolidWorks configuration must be explicit")
    staged_hash_before = _sha256(input_path)

    import sw_native as native
    sw, _how = native.connect(visible=True)
    opened = sw.OpenDoc6(input_path, 1, 0, "", 0, 0)
    doc = opened[-1] if isinstance(opened, (list, tuple)) else opened
    if doc is None:
        doc = sw.IActiveDoc2
    if doc is None or int(doc.GetType()) != 1:
        raise RuntimeError("SolidWorks did not open the staged file as a part")
    actual_open_path = os.path.realpath(str(doc.GetPathName()))
    if os.path.normcase(actual_open_path) != os.path.normcase(input_path):
        raise RuntimeError("Active document path does not match staged input copy")
    manager = _prop(doc, "ConfigurationManager")
    active_configuration = _prop(manager, "ActiveConfiguration") if manager is not None else None
    active_name = str(_prop(active_configuration, "Name") or "")
    if active_name != configuration_name:
        raise RuntimeError(
            "Active configuration mismatch: requested %r, active %r"
            % (configuration_name, active_name)
        )

    changed = []
    for item in dimensions:
        name = str(item["name"])
        parameter = doc.Parameter(name)
        if parameter is None:
            raise RuntimeError("Named driving dimension not found: " + name)
        dimension_type = _prop(parameter, "GetType")
        if dimension_type is None:
            dimension_type = _prop(parameter, "Type")
        if dimension_type is None or int(dimension_type) != 0:
            raise RuntimeError("Only SolidWorks linear dimensions (mm) are supported: " + name)
        current_mm = float(parameter.SystemValue) * 1000.0
        expected = float(item["expected_current_mm"])
        tolerance = float(item["baseline_tolerance_mm"])
        if abs(current_mm - expected) > tolerance:
            raise RuntimeError(
                "Dimension baseline drift for %s: expected %.6f mm, found %.6f mm"
                % (name, expected, current_mm)
            )
        target = float(item["value_mm"])
        if target < float(item["min_mm"]) or target > float(item["max_mm"]):
            raise RuntimeError("Dimension target is outside approved bounds: " + name)
        parameter.SystemValue = target / 1000.0
        changed.append({"name": name, "before_mm": current_mm,
                        "requested_mm": target, "unit": "mm"})

    rebuild_result = native.rebuild(doc)
    if rebuild_result is False:
        try:
            rebuild_result = doc.EditRebuild3()
        except Exception:
            raise RuntimeError("SolidWorks rebuild failed")
        if rebuild_result is False:
            raise RuntimeError("SolidWorks rebuild returned failure")
    readback = []
    for item in dimensions:
        parameter = doc.Parameter(str(item["name"]))
        if parameter is None:
            raise RuntimeError("Dimension disappeared after rebuild: " + str(item["name"]))
        dimension_type = _prop(parameter, "GetType")
        if dimension_type is None:
            dimension_type = _prop(parameter, "Type")
        if dimension_type is None or int(dimension_type) != 0:
            raise RuntimeError("Dimension type changed or is not linear: " + str(item["name"]))
        actual_mm = float(parameter.SystemValue) * 1000.0
        if not _finite(actual_mm) or abs(actual_mm - float(item["value_mm"])) > 0.001:
            raise RuntimeError("Dimension read-back mismatch: " + str(item["name"]))
        readback.append({"name": item["name"], "value_mm": actual_mm})

    geometry = _collect_geometry(doc, native)
    if not native.save_as(doc, output_path):
        raise RuntimeError("SolidWorks SaveAs did not create a new output file")
    if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
        raise RuntimeError("Derived SLDPRT output is missing or empty")
    if _sha256(input_path) != staged_hash_before:
        raise RuntimeError("SolidWorks modified the staged source copy; refusing to confirm derivation")
    return {
        "status": "EDITED_AND_REBUILT",
        "solidworks_version": str(_prop(sw, "RevisionNumber") or "UNKNOWN"),
        "input_path": input_path, "output_path": output_path,
        "configuration_name": configuration_name,
        "changed_dimensions": changed, "dimension_readback": readback,
        "geometry_profile": geometry["geometry_profile"],
        "interface_profile": geometry["interface_profile"],
        "geometry_metrics": {k: geometry[k] for k in (
            "bbox_mm", "volume_mm3", "surface_area_mm2", "solid_count",
            "face_count", "edge_count", "vertex_count", "feature_count",
            "feature_types", "cylindrical_surface_count")},
        "source_file_modified": False,
        "engineering_verification": "NOT_PERFORMED",
    }


def main():
    if len(sys.argv) != 2:
        sys.stderr.write("usage: solidworks_part_edit_worker.py request.json\n")
        return 2
    try:
        with open(sys.argv[1], "r", encoding="utf-8") as handle:
            request = json.load(handle)
        result = execute(request)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        sys.stderr.write("%s: %s\n" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
