#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only SolidWorks 2024 part geometry and feature-tree evidence worker.

The worker opens one explicitly indexed SLDPRT, reads its native feature tree and
solid geometry, writes one JSON document to stdout, and never saves the model.
"""
from __future__ import print_function

import json
import math
import os
import sys


def _finite(value):
    try:
        value = float(value)
        return math.isfinite(value)
    except (TypeError, ValueError):
        return False


def _first(value):
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _bbox_union(boxes):
    if not boxes:
        return None
    return [
        min(item[0] for item in boxes), min(item[1] for item in boxes),
        min(item[2] for item in boxes), max(item[3] for item in boxes),
        max(item[4] for item in boxes), max(item[5] for item in boxes),
    ]


def _body_box(body, native):
    for name in ("GetBodyBox", "GetBox"):
        try:
            value = getattr(body, name)()
            values = [float(x) for x in value]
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
    extension = getattr(doc, "Extension", None)
    for owner in (extension, doc):
        if owner is None:
            continue
        try:
            value = owner.GetMassProperties(1)
            values = [float(x) for x in value]
            if len(values) >= 3 and all(_finite(x) for x in values[:3]):
                # SolidWorks returns mass (kg), volume (m^3), area (m^2) first.
                return values
        except Exception:
            continue
    return None


def analyze(path):
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() != ".sldprt":
        raise ValueError("Input must be an existing SLDPRT file")
    import sw_native as native
    sw, _how = native.connect(visible=False)
    # swDocumentTypes_e.swDocPART=1; swOpenDocOptions_Silent=1.
    sw.OpenDoc6(os.path.realpath(path), 1, 1, "", 0, 0)
    doc = sw.IActiveDoc2
    if doc is None:
        raise RuntimeError("SolidWorks did not expose an active part document")
    title = str(native._prop(doc, "GetTitle") or os.path.basename(path))
    try:
        part = doc.QueryInterface(native.load_typelib().IPartDoc)
    except Exception:
        part = doc
    bodies = native._bodies(part)
    if not bodies:
        raise RuntimeError("SolidWorks returned no solid or surface bodies")
    boxes = []
    face_count = edge_count = vertex_count = cylinder_count = 0
    cylinder_groups = {}
    for body in bodies:
        box = _body_box(body, native)
        if box:
            boxes.append(box)
        try:
            face_count += int(body.GetFaceCount())
        except Exception:
            try:
                face_count += sum(1 for _ in native._faces(body))
            except Exception:
                pass
        try:
            edge_count += int(body.GetEdgeCount())
        except Exception:
            pass
        try:
            vertex_count += int(body.GetVertexCount())
        except Exception:
            pass
        for face in native._faces(body):
            try:
                surface = native._surface(face)
                if not surface or not native.is_cylinder(surface):
                    continue
                diameter = round(native.cyl_radius_mm(surface) * 2.0, 3)
                if not _finite(diameter) or diameter <= 0:
                    continue
                axis = native.cyl_axis(surface) or "UNKNOWN"
                key = (diameter, axis)
                cylinder_groups[key] = cylinder_groups.get(key, 0) + 1
                cylinder_count += 1
            except Exception:
                continue
    world_box = _bbox_union(boxes)
    if not world_box:
        raise RuntimeError("SolidWorks could not return a valid body bounding box")
    # SW API coordinates are meters; convert the six extents to millimeters.
    bbox_mm = [
        world_box[3] * 1000.0 - world_box[0] * 1000.0,
        world_box[4] * 1000.0 - world_box[1] * 1000.0,
        world_box[5] * 1000.0 - world_box[2] * 1000.0,
    ]
    props = _mass_properties(doc)
    if not props:
        raise RuntimeError("SolidWorks mass-properties API did not return volume and area")
    volume_mm3 = props[1] * 1e9
    area_mm2 = props[2] * 1e6
    if not all(_finite(x) and x > 0 for x in (volume_mm3, area_mm2)):
        raise RuntimeError("SolidWorks returned invalid volume or surface area")
    features = []
    feature_types = {}
    for type_name, feature, specific in native._walk_features(doc):
        kind = str(type_name or "UNKNOWN")
        feature_types[kind] = feature_types.get(kind, 0) + 1
        if len(features) < 600:
            try:
                name = str(native._prop(feature, "Name") or "")
            except Exception:
                name = ""
            features.append({"type": kind, "name": name})
    interfaces = [
        {"kind": "CYLINDRICAL_SURFACE", "diameter_mm": diameter,
         "axis": axis, "count": count}
        for (diameter, axis), count in sorted(cylinder_groups.items())
    ]
    return {
        "geometry_status": "GEOMETRY_VALID",
        "source_format": "SLDPRT",
        "source_title": title,
        "bbox_mm": bbox_mm,
        "volume_mm3": volume_mm3,
        "surface_area_mm2": area_mm2,
        "topology": {
            "solid_count": len(bodies), "face_count": face_count,
            "edge_count": edge_count, "vertex_count": vertex_count,
        },
        "interfaces": interfaces,
        "feature_summary": {
            "feature_count": len(features),
            "feature_types": feature_types,
            "features": features,
            "cylindrical_surface_count": cylinder_count,
            "native_feature_tree_available": bool(features),
        },
        "kernel": {"name": "SolidWorks 2024 native COM", "version": "2024"},
        "verification_state": "GEOMETRY_ANALYZED_NOT_ENGINEERING_VERIFIED",
        "source_modified": False,
    }


def main():
    try:
        print(json.dumps(analyze(sys.argv[1]), ensure_ascii=False))
        return 0
    except Exception as exc:
        sys.stderr.write("%s: %s\n" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
