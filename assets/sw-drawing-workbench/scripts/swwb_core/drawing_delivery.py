"""Evidence-based gate for native SolidWorks drawing delivery artifacts."""
from __future__ import absolute_import
import hashlib
import os

from .drawing_plan import verify_drawing_plan, DrawingPlanError


class DrawingDeliveryError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _path_in_roots(path, roots, field):
    if not isinstance(path, str) or not path.strip():
        raise DrawingDeliveryError("DRAWING_ARTIFACT_PATH_INVALID", field + " path is required")
    canonical = os.path.realpath(os.path.abspath(path))
    for root in roots:
        root = os.path.normcase(os.path.realpath(os.path.abspath(root)))
        target = os.path.normcase(canonical)
        try:
            if os.path.commonpath([root, target]) == root:
                return canonical
        except ValueError:
            pass
    raise DrawingDeliveryError("DRAWING_ARTIFACT_PATH_OUTSIDE_ROOTS",
                               field + " is outside registered output roots")


def _artifact(value, roots, field, extension):
    if not isinstance(value, dict):
        raise DrawingDeliveryError("DRAWING_ARTIFACT_MISSING", field + " artifact is missing")
    path = _path_in_roots(value.get("path"), roots, field)
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() != extension:
        raise DrawingDeliveryError("DRAWING_ARTIFACT_INVALID",
                                   field + " must be an existing " + extension + " file")
    actual = _sha256(path)
    if value.get("sha256") != actual:
        raise DrawingDeliveryError("DRAWING_ARTIFACT_HASH_MISMATCH",
                                   field + " content hash does not match its manifest")
    return {"path": path, "sha256": actual, "size_bytes": os.path.getsize(path)}


def verify_drawing_delivery(plan, manifest, allowed_roots):
    """Verify worker-reported drawing contents and all persisted file hashes.

    This gate checks file integrity and adapter assertions. It cannot independently
    inspect the visual correctness of a drawing or replace a human drawing review.
    """
    try:
        verify_drawing_plan(plan)
    except DrawingPlanError as exc:
        raise DrawingDeliveryError("DRAWING_PLAN_INVALID", str(exc))
    if not isinstance(manifest, dict):
        raise DrawingDeliveryError("DRAWING_MANIFEST_INVALID", "manifest must be an object")
    if not isinstance(allowed_roots, list) or not allowed_roots:
        raise DrawingDeliveryError("DRAWING_ROOTS_REQUIRED", "allowed_roots is required")
    if manifest.get("drawing_plan_fingerprint") != plan.get("plan_fingerprint"):
        raise DrawingDeliveryError("DRAWING_PLAN_MANIFEST_MISMATCH",
                                   "Manifest does not belong to this drawing plan")
    source_after = manifest.get("source_assembly_sha256_after")
    if source_after != plan["model"]["sha256"]:
        raise DrawingDeliveryError("DRAWING_SOURCE_MUTATED",
                                   "Source assembly changed during drawing generation")
    native = manifest.get("native_document")
    if not isinstance(native, dict):
        raise DrawingDeliveryError("DRAWING_NATIVE_DOCUMENT_MISSING",
                                   "Native SLDDRW evidence is required")
    if native.get("saved") is not True or native.get("reopened") is not True:
        raise DrawingDeliveryError("DRAWING_NATIVE_REOPEN_FAILED",
                                   "Native drawing must be saved and reopened successfully")
    if native.get("sheet_count") != 1:
        raise DrawingDeliveryError("DRAWING_SHEET_COUNT_MISMATCH",
                                   "Current drawing plan expects exactly one sheet")
    native_artifact = _artifact(native, allowed_roots, "native_document", ".slddrw")

    expected_views = sorted(item["view_id"] for item in plan["views"])
    actual_views = native.get("view_ids")
    if not isinstance(actual_views, list) or sorted(actual_views) != expected_views:
        raise DrawingDeliveryError("DRAWING_VIEW_SET_MISMATCH",
                                   "Native drawing view IDs do not match the plan")
    expected_bom = sorted(item["component_id"] for item in plan["bom"])
    actual_bom = native.get("bom_component_ids", [])
    if not isinstance(actual_bom, list) or sorted(actual_bom) != expected_bom:
        raise DrawingDeliveryError("DRAWING_BOM_MISMATCH",
                                   "Native drawing BOM rows do not match the plan")
    expected_dims = sorted(item["dimension_id"] for item in plan["dimensions"])
    actual_dims = native.get("dimension_ids", [])
    if not isinstance(actual_dims, list) or sorted(actual_dims) != expected_dims:
        raise DrawingDeliveryError("DRAWING_DIMENSION_SET_MISMATCH",
                                   "Native drawing dimensions do not match the plan")
    if native.get("unresolved_dimension_ids"):
        raise DrawingDeliveryError("DRAWING_DIMENSIONS_UNRESOLVED",
                                   "Native drawing contains unresolved model dimensions")

    exports = manifest.get("exports", {})
    if not isinstance(exports, dict):
        raise DrawingDeliveryError("DRAWING_EXPORTS_INVALID", "exports must be an object")
    verified_exports = {}
    for fmt in plan["formats"]:
        if fmt == "SLDDRW":
            continue
        extension = "." + fmt.lower()
        verified_exports[fmt] = _artifact(exports.get(fmt), allowed_roots,
                                           "export_" + fmt, extension)
        if fmt == "PDF" and exports[fmt].get("page_count") != 1:
            raise DrawingDeliveryError("DRAWING_PDF_PAGE_COUNT_MISMATCH",
                                       "PDF page count must match the single-sheet plan")

    return {
        "schema_version": "swwb.engineering-drawing-delivery.v1",
        "status": "PASS",
        "drawing_plan_fingerprint": plan["plan_fingerprint"],
        "source_assembly_sha256": plan["model"]["sha256"],
        "native_document": native_artifact,
        "exports": verified_exports,
        "view_count": len(expected_views),
        "bom_row_count": len(expected_bom),
        "dimension_count": len(expected_dims),
        "verification_scope": "FILE_HASHES_AND_NATIVE_ADAPTER_ASSERTIONS",
        "limitations": [
            "This gate does not independently inspect drawing graphics or dimension placement.",
            "Human engineering review remains required for readability, datum strategy and manufacturing suitability."
        ],
    }
