#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Convert a generated STEP part to native SLDPRT and collect SW geometry evidence."""
from __future__ import print_function

import json
import os
import sys


def convert(request):
    step_path = os.path.realpath(request["step_path"])
    output_path = os.path.realpath(request["output_path"])
    if not os.path.isfile(step_path) or not step_path.lower().endswith((".step", ".stp")):
        raise ValueError("Input must be a generated STEP file")
    if os.path.exists(output_path) or not output_path.lower().endswith(".sldprt"):
        raise ValueError("Output must be a new SLDPRT path")
    import sw_native as native
    from solidworks_part_edit_worker import _collect_geometry
    sw, _how = native.connect(visible=True)
    opened = sw.OpenDoc6(step_path, 1, 0, "", 0, 0)
    doc = opened[-1] if isinstance(opened, (list, tuple)) else opened
    if doc is None:
        doc = sw.IActiveDoc2
    if doc is None or int(doc.GetType()) != 1:
        raise RuntimeError("SolidWorks did not import STEP as a part")
    actual = os.path.realpath(str(doc.GetPathName()))
    if os.path.normcase(actual) != os.path.normcase(step_path):
        raise RuntimeError("Active document is not the requested STEP input")
    geometry = _collect_geometry(doc, native)
    if not native.save_as(doc, output_path):
        raise RuntimeError("SolidWorks did not save the native SLDPRT")
    if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
        raise RuntimeError("Native SLDPRT output is missing or empty")
    return {
        "status": "STEP_CONVERTED_TO_NATIVE_SLDPRT",
        "solidworks_version": str(getattr(sw, "RevisionNumber", "UNKNOWN")),
        "step_path": step_path, "sldprt_path": output_path,
        "geometry_profile": geometry["geometry_profile"],
        "interface_profile": geometry["interface_profile"],
        "geometry_metrics": {k: geometry[k] for k in (
            "bbox_mm", "volume_mm3", "surface_area_mm2", "solid_count",
            "face_count", "edge_count", "vertex_count", "feature_count",
            "feature_types", "cylindrical_surface_count")},
        "native_feature_tree": {
            "state": "IMPORTED_NEUTRAL_GEOMETRY",
            "editable_parametric_history": False,
            "note": "STEP import preserves editable B-rep geometry, not the original PartForge or source feature history.",
        },
        "engineering_verification": "NOT_PERFORMED",
    }


def main():
    if len(sys.argv) != 2:
        sys.stderr.write("usage: solidworks_step_to_part_worker.py request.json\n")
        return 2
    try:
        with open(sys.argv[1], "r", encoding="utf-8") as handle:
            request = json.load(handle)
        print(json.dumps(convert(request), ensure_ascii=False))
        return 0
    except Exception as exc:
        sys.stderr.write("%s: %s\n" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
