"""Read-only SolidWorks COM snapshot collector for assembly quality.

This adapter reads a saved assembly; it never modifies, rebuilds, or saves it.
All native calls are isolated here so pure classification tests run off Windows.
"""
from __future__ import absolute_import

import json
import math
import os
import time

import sw_native as N
from swwb_core.assembly_quality import evaluate_quality_snapshot


def _read(obj, name, default=None):
    try:
        value = getattr(obj, name)
        return value() if callable(value) else value
    except Exception:
        return default


def _text(value):
    try:
        return str(value) if value is not None else ""
    except Exception:
        return ""


def _components_from_interference(interference):
    raw = _read(interference, "Components", [])
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        try:
            raw = list(raw)
        except Exception:
            raw = [raw]
    names = []
    for comp in raw:
        name = _text(_read(comp, "Name2", ""))
        if name:
            names.append(name)
    return sorted(names)


def _collect_mate_errors(doc):
    records = []
    feature = N._prop(doc, "FirstFeature")
    guard = 0

    def collect(item):
        feature_type = _text(N._prop(item, "GetTypeName2"))
        if not feature_type.startswith("Mate"):
            return
        name = _text(N._prop(item, "Name"))
        try:
            native_result = item.GetErrorCode2()
            if isinstance(native_result, tuple):
                error_code = native_result[0]
                warning = native_result[1] if len(native_result) > 1 else False
            else:
                error_code = native_result
                warning = False
        except Exception:
            # Missing API support is evidence-unavailable, not "no errors".
            error_code = -1
            warning = False
        records.append({
            "name": name, "type": feature_type,
            "error_code": int(error_code) if isinstance(error_code, (int, float)) else -1,
            "is_warning": bool(warning),
        })

    while feature is not None and guard < 1000:
        guard += 1
        if _text(N._prop(feature, "GetTypeName2")) == "MateGroup":
            child = N._prop(feature, "GetFirstSubFeature")
            child_guard = 0
            while child is not None and child_guard < 1000:
                child_guard += 1
                collect(child)
                child = N._prop(child, "GetNextSubFeature")
        else:
            collect(feature)
        feature = N._prop(feature, "GetNextFeature")
    return records


def collect_assembly_quality(sw, doc, asm):
    started = time.time()
    components = N.components(asm, doc=doc)
    component_rows = []
    for comp in components:
        name = _text(_read(comp, "Name2", ""))
        try:
            code = int(comp.GetConstrainedStatus())
        except Exception:
            code = None
        try:
            fixed = bool(_read(comp, "IsFixed", False))
        except Exception:
            fixed = False
        try:
            suppressed = bool(_read(comp, "IsSuppressed", False))
        except Exception:
            suppressed = None
        component_rows.append({
            "name": name, "fixed": fixed, "suppressed": suppressed,
            "constraint_status_code": code,
        })

    manager = _read(asm, "InterferenceDetectionManager")
    if manager is None:
        raise RuntimeError("SolidWorks InterferenceDetectionManager is unavailable")
    # Do not classify intentional touching/contact as penetration.
    for key, value in (
        ("TreatCoincidenceAsInterference", False),
        ("TreatSubAssembliesAsComponents", False),
        ("IncludeMultibodyPartInterferences", True),
        ("IgnoreHiddenBodies", False),
        ("ShowIgnoredInterferences", False),
        ("UseTransform", False),
    ):
        try:
            setattr(manager, key, value)
        except Exception:
            # Required settings are checked explicitly below.
            if key in ("TreatCoincidenceAsInterference", "TreatSubAssembliesAsComponents",
                       "IncludeMultibodyPartInterferences"):
                raise RuntimeError("Cannot set required interference option: " + key)
    if _read(manager, "TreatCoincidenceAsInterference") is not False:
        raise RuntimeError("Cannot verify contact-exclusion setting")
    native_interference_count = manager.GetInterferenceCount()
    if (isinstance(native_interference_count, bool)
            or not isinstance(native_interference_count, (int, float))
            or int(native_interference_count) < 0):
        raise RuntimeError("SolidWorks returned an invalid interference count")
    raw_interferences = manager.GetInterferences()
    if raw_interferences is None:
        raw_interferences = []
    elif not isinstance(raw_interferences, (list, tuple)):
        try:
            raw_interferences = list(raw_interferences)
        except Exception:
            raw_interferences = [raw_interferences]
    if len(raw_interferences) != int(native_interference_count):
        raise RuntimeError("Interference count and returned result array do not match")
    interferences = []
    for item in raw_interferences:
        volume_m3 = _read(item, "Volume", None)
        if isinstance(volume_m3, bool) or not isinstance(volume_m3, (int, float)):
            raise RuntimeError("SolidWorks did not return a numeric interference volume")
        volume_mm3 = float(volume_m3) * 1e9
        if not math.isfinite(volume_mm3) or volume_mm3 < 0:
            raise RuntimeError("SolidWorks returned an invalid interference volume")
        interferences.append({
            "components": _components_from_interference(item),
            "volume_mm3": volume_mm3,
            "possible": bool(_read(item, "IsPossibleInterference", False)),
            "ignored": bool(_read(item, "Ignore", False)),
            "is_fastener": bool(_read(item, "IsFastener", False)),
        })
    mate_errors = _collect_mate_errors(doc)
    snapshot = {
        "interference_detection": "COMPLETED",
        "interferences": interferences,
        "components": component_rows,
        "mate_errors": mate_errors,
    }
    try:
        manager.Done()
    except Exception:
        pass
    result = evaluate_quality_snapshot(snapshot)
    result["native"] = {
        "solidworks_revision": _text(_read(sw, "RevisionNumber", "")),
        "component_count": len(component_rows),
        "interference_count": len(interferences),
        "mate_feature_count": len(mate_errors),
        "elapsed_seconds": round(time.time() - started, 3),
        "contact_policy": "COINCIDENT_CONTACT_EXCLUDED",
    }
    result["snapshot"] = snapshot
    return result


def validate_saved_assembly(assembly_path, report_path):
    if not os.path.isfile(assembly_path) or os.path.getsize(assembly_path) <= 0:
        raise ValueError("Saved assembly is missing or empty")
    sw, _mode = N.connect(visible=True)
    doc = None
    try:
        errors = 0
        warnings = 0
        sw.OpenDoc6(assembly_path, N.SW_DOC_ASSEMBLY, 1, "", errors, warnings)
        active = _read(sw, "IActiveDoc2")
        if active is None or _read(active, "GetType") != N.SW_DOC_ASSEMBLY:
            raise RuntimeError("Target saved document did not open as an assembly")
        active_path = _read(active, "GetPathName", "")
        if (not active_path or os.path.normcase(os.path.realpath(active_path))
                != os.path.normcase(os.path.realpath(assembly_path))):
            raise RuntimeError("Active SolidWorks document path does not match requested assembly")
        doc = active
        asm = active.QueryInterface(N.load_typelib().IAssemblyDoc)
        result = collect_assembly_quality(sw, active, asm)
        result["artifact"] = {
            "assembly_path": os.path.abspath(assembly_path),
            "assembly_size_bytes": os.path.getsize(assembly_path),
        }
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True)
        return result
    finally:
        if doc is not None:
            try:
                sw.CloseDoc(N.doc_title(doc))
            except Exception:
                pass
