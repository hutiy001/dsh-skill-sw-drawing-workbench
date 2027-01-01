"""Deterministic engineering drawing plan contracts (no CAD execution)."""
from __future__ import absolute_import
import hashlib
import json
import os

SCHEMA = "swwb.engineering-drawing-plan.v1"
SHEET_SIZES_MM = {
    "A4": (297.0, 210.0), "A3": (420.0, 297.0),
    "A2": (594.0, 420.0), "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
}
VIEWS = frozenset(("FRONT", "TOP", "RIGHT", "LEFT", "BOTTOM",
                   "BACK", "ISOMETRIC", "SECTION", "DETAIL"))
FORMATS = frozenset(("SLDDRW", "PDF", "DWG"))
STANDARDS = frozenset(("GB_T", "ISO", "ASME"))


class DrawingPlanError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _fingerprint(value):
    return "sha256:" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise DrawingPlanError("DRAWING_INPUT_INVALID", field + " must be non-empty text")
    return value.strip()


def _number(value, field, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DrawingPlanError("DRAWING_NUMBER_INVALID", field + " must be numeric")
    value = float(value)
    if value != value or value in (float("inf"), float("-inf")):
        raise DrawingPlanError("DRAWING_NUMBER_INVALID", field + " must be finite")
    if minimum is not None and value < minimum:
        raise DrawingPlanError("DRAWING_NUMBER_OUT_OF_RANGE", field + " is below its minimum")
    return value


def _inside_roots(path, roots):
    canonical = os.path.realpath(os.path.abspath(path))
    for root in roots:
        root = os.path.normcase(os.path.realpath(os.path.abspath(root)))
        target = os.path.normcase(canonical)
        try:
            if os.path.commonpath([root, target]) == root:
                return canonical
        except ValueError:
            pass
    raise DrawingPlanError("DRAWING_PATH_OUTSIDE_ROOTS", "Source assembly is outside registered roots")


def create_drawing_plan(model, request, allowed_roots):
    """Validate design inputs and produce a fingerprinted PLAN_ONLY drawing spec."""
    if not isinstance(model, dict) or not isinstance(request, dict):
        raise DrawingPlanError("DRAWING_INPUT_INVALID", "model and request must be objects")
    if not isinstance(allowed_roots, list) or not allowed_roots:
        raise DrawingPlanError("DRAWING_ROOTS_REQUIRED", "allowed_roots must be a non-empty list")
    assembly_path = _inside_roots(_text(model.get("assembly_path"), "model.assembly_path"), allowed_roots)
    if not os.path.isfile(assembly_path) or os.path.splitext(assembly_path)[1].lower() != ".sldasm":
        raise DrawingPlanError("DRAWING_MODEL_INVALID", "model must be an existing .SLDASM file")
    actual_hash = _sha256(assembly_path)
    expected_hash = _text(model.get("sha256"), "model.sha256")
    if actual_hash != expected_hash:
        raise DrawingPlanError("DRAWING_MODEL_HASH_MISMATCH", "Assembly changed since drawing inputs were prepared")

    sheet = request.get("sheet")
    if not isinstance(sheet, dict):
        raise DrawingPlanError("DRAWING_SHEET_INVALID", "sheet must be an object")
    size = _text(sheet.get("size"), "sheet.size").upper()
    if size not in SHEET_SIZES_MM:
        raise DrawingPlanError("DRAWING_SHEET_SIZE_UNSUPPORTED", "Unsupported ISO A-series sheet size")
    orientation = _text(sheet.get("orientation"), "sheet.orientation").upper()
    if orientation not in ("LANDSCAPE", "PORTRAIT"):
        raise DrawingPlanError("DRAWING_ORIENTATION_INVALID", "orientation must be LANDSCAPE or PORTRAIT")
    width, height = SHEET_SIZES_MM[size]
    if orientation == "PORTRAIT":
        width, height = height, width
    units = _text(sheet.get("units", "mm"), "sheet.units").lower()
    if units not in ("mm", "inch"):
        raise DrawingPlanError("DRAWING_UNITS_INVALID", "units must be mm or inch")
    projection = _text(sheet.get("projection"), "sheet.projection").upper()
    if projection not in ("FIRST_ANGLE", "THIRD_ANGLE"):
        raise DrawingPlanError("DRAWING_PROJECTION_INVALID", "projection must be FIRST_ANGLE or THIRD_ANGLE")
    standard = _text(sheet.get("standard"), "sheet.standard").upper()
    if standard not in STANDARDS:
        raise DrawingPlanError("DRAWING_STANDARD_UNSUPPORTED", "standard must be GB_T, ISO or ASME")

    views = request.get("views")
    if not isinstance(views, list) or not views:
        raise DrawingPlanError("DRAWING_VIEWS_REQUIRED", "At least one drawing view is required")
    seen_views = set()
    normalized_views = []
    for index, view in enumerate(views):
        if not isinstance(view, dict):
            raise DrawingPlanError("DRAWING_VIEW_INVALID", "view %d must be an object" % index)
        view_id = _text(view.get("view_id"), "views[%d].view_id" % index)
        if view_id in seen_views:
            raise DrawingPlanError("DRAWING_VIEW_DUPLICATE", "view_id values must be unique")
        seen_views.add(view_id)
        view_type = _text(view.get("view_type"), "views[%d].view_type" % index).upper()
        if view_type not in VIEWS:
            raise DrawingPlanError("DRAWING_VIEW_TYPE_UNSUPPORTED", "Unsupported view type: " + view_type)
        x = _number(view.get("x_mm"), "view.x_mm", 0.0)
        y = _number(view.get("y_mm"), "view.y_mm", 0.0)
        if x > width or y > height:
            raise DrawingPlanError("DRAWING_VIEW_OUTSIDE_SHEET", "View anchor lies outside the sheet")
        scale = view.get("scale", "AUTO")
        if scale != "AUTO":
            scale = _number(scale, "view.scale", 0.001)
            if scale > 20:
                raise DrawingPlanError("DRAWING_SCALE_UNSAFE", "View scale above 20 is not allowed")
        item = {
            "view_id": view_id, "view_type": view_type,
            "model_view": _text(view.get("model_view"), "view.model_view"),
            "x_mm": x, "y_mm": y, "scale": scale,
        }
        if view_type in ("SECTION", "DETAIL"):
            item["definition_ref"] = _text(view.get("definition_ref"),
                                            "view.definition_ref")
        normalized_views.append(item)
    required_views = set(request.get("required_view_types") or ["FRONT", "TOP", "RIGHT", "ISOMETRIC"])
    if not required_views.issubset(set(v["view_type"] for v in normalized_views)):
        raise DrawingPlanError("DRAWING_REQUIRED_VIEWS_MISSING",
                               "Missing required views: " + ", ".join(sorted(required_views - set(v["view_type"] for v in normalized_views))))

    bom = request.get("bom", [])
    if not isinstance(bom, list):
        raise DrawingPlanError("DRAWING_BOM_INVALID", "bom must be a list")
    seen_parts = set()
    normalized_bom = []
    for index, row in enumerate(bom):
        if not isinstance(row, dict):
            raise DrawingPlanError("DRAWING_BOM_ROW_INVALID", "BOM row %d must be an object" % index)
        component_id = _text(row.get("component_id"), "bom.component_id")
        if component_id in seen_parts:
            raise DrawingPlanError("DRAWING_BOM_DUPLICATE_COMPONENT", "BOM component IDs must be unique")
        seen_parts.add(component_id)
        qty = row.get("quantity")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
            raise DrawingPlanError("DRAWING_BOM_QUANTITY_INVALID", "BOM quantity must be a positive integer")
        normalized_bom.append({
            "component_id": component_id,
            "part_number": _text(row.get("part_number"), "bom.part_number"),
            "description": _text(row.get("description"), "bom.description"),
            "quantity": qty,
            "material": row.get("material"),
            "finish": row.get("finish"),
        })

    dimensions = request.get("dimensions", [])
    if not isinstance(dimensions, list):
        raise DrawingPlanError("DRAWING_DIMENSIONS_INVALID", "dimensions must be a list")
    seen_dimensions = set()
    normalized_dimensions = []
    for index, dim in enumerate(dimensions):
        if not isinstance(dim, dict):
            raise DrawingPlanError("DRAWING_DIMENSION_INVALID", "dimension %d must be an object" % index)
        dimension_id = _text(dim.get("dimension_id"), "dimension.dimension_id")
        if dimension_id in seen_dimensions:
            raise DrawingPlanError("DRAWING_DIMENSION_DUPLICATE", "dimension IDs must be unique")
        seen_dimensions.add(dimension_id)
        source_ref = _text(dim.get("source_dimension_ref"), "dimension.source_dimension_ref")
        nominal = _number(dim.get("nominal_mm"), "dimension.nominal_mm", 0.0)
        plus = _number(dim.get("tolerance_plus_mm", 0.0), "dimension.tolerance_plus_mm", 0.0)
        minus = _number(dim.get("tolerance_minus_mm", 0.0), "dimension.tolerance_minus_mm", 0.0)
        normalized_dimensions.append({
            "dimension_id": dimension_id,
            "component_id": _text(dim.get("component_id"), "dimension.component_id"),
            "source_dimension_ref": source_ref,
            "nominal_mm": nominal,
            "tolerance_plus_mm": plus,
            "tolerance_minus_mm": minus,
            "datum": dim.get("datum"),
        })

    title_block = request.get("title_block")
    if not isinstance(title_block, dict):
        raise DrawingPlanError("DRAWING_TITLE_BLOCK_INVALID", "title_block must be an object")
    title = _text(title_block.get("title", model.get("title")), "title_block.title")
    part_number = _text(title_block.get("part_number", model.get("part_number")), "title_block.part_number")
    revision = _text(title_block.get("revision", model.get("revision", "A")), "title_block.revision")
    formats = request.get("formats", ["SLDDRW", "PDF"])
    if not isinstance(formats, list) or not formats or any(x not in FORMATS for x in formats):
        raise DrawingPlanError("DRAWING_FORMAT_INVALID", "formats must be a non-empty subset of SLDDRW/PDF/DWG")

    plan = {
        "schema_version": SCHEMA,
        "model": {"assembly_path": assembly_path, "sha256": actual_hash,
                  "title": title, "part_number": part_number, "revision": revision},
        "sheet": {"size": size, "orientation": orientation, "width_mm": width,
                  "height_mm": height, "units": units, "projection": projection,
                  "standard": standard},
        "views": normalized_views,
        "bom": normalized_bom,
        "dimensions": normalized_dimensions,
        "title_block": dict(title_block, title=title, part_number=part_number, revision=revision),
        "formats": list(dict.fromkeys(formats)),
        "execution_state": "PLAN_ONLY",
        "safety_rules": [
            "All drawing dimensions must reference an existing model dimension or an independently verified engineering requirement.",
            "The drawing worker must never invent dimensions, tolerances, material grades or surface finishes.",
            "The source assembly is read-only; drawing outputs are written to a separate attempt directory.",
            "A PDF/DWG export is accepted only after the native SLDDRW is saved and reopened for verification.",
            "A drawing approval is separate from model and assembly approval."
        ],
    }
    plan["plan_fingerprint"] = _fingerprint(plan)
    return plan


def verify_drawing_plan(plan):
    if not isinstance(plan, dict) or plan.get("schema_version") != SCHEMA:
        raise DrawingPlanError("DRAWING_PLAN_SCHEMA_INVALID", "Unsupported drawing plan schema")
    body = dict(plan)
    supplied = body.pop("plan_fingerprint", None)
    if not isinstance(supplied, str) or _fingerprint(body) != supplied:
        raise DrawingPlanError("DRAWING_PLAN_FINGERPRINT_INVALID", "Drawing plan fingerprint mismatch")
    if plan.get("execution_state") != "PLAN_ONLY":
        raise DrawingPlanError("DRAWING_PLAN_STATE_INVALID", "Only PLAN_ONLY plans may enter approval")
    return True
