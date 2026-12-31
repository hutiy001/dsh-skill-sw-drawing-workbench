"""Isolated worker process for STEP parsing. Emits one JSON object to stdout."""
import contextlib
import json
import sys
import traceback


def main(path, unit):
    with contextlib.redirect_stdout(sys.stderr):
        import cadquery as cq
        workplane = cq.importers.importStep(path, unit=unit)
        values = workplane.vals()
        if not values:
            raise ValueError("STEP reader returned no top-level shapes")
        shape = values[0] if len(values) == 1 else cq.Compound.makeCompound(values)
        bbox = shape.BoundingBox()
        center = shape.Center()
        solids = shape.Solids()
        faces = shape.Faces()
        edges = shape.Edges()
        vertices = shape.Vertices()
        valid = bool(shape.isValid())
        cylinder_groups = {}
        for face in faces:
            try:
                if str(face.geomType()).upper() != "CYLINDER":
                    continue
                diameter = round(float(face.radius()) * 2.0, 3)
                if diameter > 0:
                    cylinder_groups[diameter] = cylinder_groups.get(diameter, 0) + 1
            except Exception:
                continue
        interfaces = [
            {"kind": "CYLINDRICAL_SURFACE", "diameter_mm": diameter, "count": count}
            for diameter, count in sorted(cylinder_groups.items())
        ]
        return {
            "geometry_status": "GEOMETRY_VALID" if valid else "GEOMETRY_INVALID",
            "shape_type": str(shape.ShapeType()),
            "is_valid": valid,
            "unit": unit,
            "bbox_mm": {
                "x": float(bbox.xlen), "y": float(bbox.ylen), "z": float(bbox.zlen),
                "xmin": float(bbox.xmin), "ymin": float(bbox.ymin), "zmin": float(bbox.zmin),
                "xmax": float(bbox.xmax), "ymax": float(bbox.ymax), "zmax": float(bbox.zmax),
            },
            "volume_mm3": float(shape.Volume()),
            "surface_area_mm2": float(shape.Area()),
            "center_of_mass_mm": {
                "x": float(center.x), "y": float(center.y), "z": float(center.z),
            },
            "topology": {
                "solid_count": len(solids), "face_count": len(faces),
                "edge_count": len(edges), "vertex_count": len(vertices),
            },
            "interfaces": interfaces,
            "feature_summary": {
                "cylindrical_surface_count": sum(cylinder_groups.values()),
                "native_feature_tree_available": False,
            },
            "kernel": {
                "name": "OpenCascade via CadQuery",
                "cadquery_version": str(getattr(cq, "__version__", "unknown")),
            },
            "warnings": [] if valid else ["OpenCascade reports an invalid shape."],
        }


if __name__ == "__main__":
    try:
        if len(sys.argv) != 3 or sys.argv[2] != "MM":
            raise ValueError("Usage: step_geometry_worker.py <absolute-step-path> MM")
        result = main(sys.argv[1], sys.argv[2])
        sys.stdout.write(json.dumps({"ok": True, "metrics": result}, separators=(",", ":")))
    except Exception as exc:
        sys.stdout.write(json.dumps({
            "ok": False, "error_type": type(exc).__name__, "message": str(exc),
            "traceback": traceback.format_exc(limit=8),
        }, separators=(",", ":")))
        sys.exit(2)
