"""Explicit SolidWorks drawing-template registry and plan binding."""
from __future__ import absolute_import
import hashlib
import json
import os

from .drawing_plan import verify_drawing_plan, DrawingPlanError, _fingerprint


class DrawingTemplateError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _rooted(path, roots, field, extension):
    if not isinstance(path, str) or not path.strip():
        raise DrawingTemplateError("DRAWING_TEMPLATE_PATH_INVALID", field + " path is required")
    canonical = os.path.realpath(os.path.abspath(path))
    if os.path.splitext(canonical)[1].lower() != extension:
        raise DrawingTemplateError("DRAWING_TEMPLATE_EXTENSION_INVALID",
                                   field + " must use " + extension)
    for root in roots:
        root = os.path.normcase(os.path.realpath(os.path.abspath(root)))
        target = os.path.normcase(canonical)
        try:
            if os.path.commonpath([root, target]) == root:
                if os.path.isfile(canonical):
                    return canonical
                raise DrawingTemplateError("DRAWING_TEMPLATE_FILE_MISSING",
                                           field + " file does not exist")
        except ValueError:
            pass
    raise DrawingTemplateError("DRAWING_TEMPLATE_PATH_OUTSIDE_ROOTS",
                               field + " is outside registered roots")


def load_template_catalog(path, allowed_roots):
    if not isinstance(allowed_roots, list) or not allowed_roots:
        raise DrawingTemplateError("DRAWING_TEMPLATE_ROOTS_REQUIRED",
                                   "allowed_roots must be a non-empty list")
    canonical = _rooted(path, allowed_roots, "catalog", ".json")
    with open(canonical, "r", encoding="utf-8") as stream:
        catalog = json.load(stream)
    if not isinstance(catalog, dict) or catalog.get("schema_version") != "swwb.drawing-template-catalog.v1":
        raise DrawingTemplateError("DRAWING_TEMPLATE_CATALOG_INVALID",
                                   "Unsupported template catalog schema")
    templates = catalog.get("templates")
    if not isinstance(templates, list):
        raise DrawingTemplateError("DRAWING_TEMPLATE_CATALOG_INVALID",
                                   "catalog.templates must be a list")
    return catalog


def bind_drawing_template(plan, catalog, template_id, allowed_roots):
    """Bind one explicitly selected and hash-verified template to a drawing plan."""
    try:
        verify_drawing_plan(plan)
    except DrawingPlanError as exc:
        raise DrawingTemplateError("DRAWING_PLAN_INVALID", str(exc))
    if not isinstance(catalog, dict) or catalog.get("schema_version") != "swwb.drawing-template-catalog.v1":
        raise DrawingTemplateError("DRAWING_TEMPLATE_CATALOG_INVALID",
                                   "Unsupported template catalog schema")
    if not isinstance(allowed_roots, list) or not allowed_roots:
        raise DrawingTemplateError("DRAWING_TEMPLATE_ROOTS_REQUIRED",
                                   "allowed_roots must be a non-empty list")
    templates = catalog.get("templates")
    if not isinstance(templates, list):
        raise DrawingTemplateError("DRAWING_TEMPLATE_CATALOG_INVALID",
                                   "catalog.templates must be a list")
    matches = [item for item in templates
               if isinstance(item, dict) and item.get("template_id") == template_id]
    if len(matches) != 1:
        raise DrawingTemplateError("DRAWING_TEMPLATE_SELECTION_INVALID",
                                   "template_id must match exactly one catalog entry")
    item = matches[0]
    sheet = plan["sheet"]
    for key in ("sheet_size", "orientation", "standard", "projection"):
        expected = sheet["size"] if key == "sheet_size" else sheet[key]
        if item.get(key) != expected:
            raise DrawingTemplateError("DRAWING_TEMPLATE_INCOMPATIBLE",
                                       "Template " + key + " does not match drawing plan")
    drawing_path = _rooted(item.get("drawing_template_path"), allowed_roots,
                           "drawing template", ".drwdot")
    drawing_hash = _hash(drawing_path)
    if item.get("drawing_template_sha256") != drawing_hash:
        raise DrawingTemplateError("DRAWING_TEMPLATE_HASH_MISMATCH",
                                   "Drawing template hash does not match catalog")
    sheet_format = None
    if item.get("sheet_format_path"):
        format_path = _rooted(item.get("sheet_format_path"), allowed_roots,
                              "sheet format", ".slddrt")
        format_hash = _hash(format_path)
        if item.get("sheet_format_sha256") != format_hash:
            raise DrawingTemplateError("DRAWING_SHEET_FORMAT_HASH_MISMATCH",
                                       "Sheet format hash does not match catalog")
        sheet_format = {"path": format_path, "sha256": format_hash}
    bound = dict(plan)
    bound.pop("plan_fingerprint", None)
    bound["template"] = {
        "template_id": template_id,
        "drawing_template_path": drawing_path,
        "drawing_template_sha256": drawing_hash,
        "sheet_format": sheet_format,
        "catalog_id": catalog.get("catalog_id"),
    }
    bound["plan_fingerprint"] = _fingerprint(bound)
    return bound


def verify_bound_template(plan, allowed_roots):
    try:
        verify_drawing_plan(plan)
    except DrawingPlanError as exc:
        raise DrawingTemplateError("DRAWING_PLAN_INVALID", str(exc))
    template = plan.get("template")
    if not isinstance(template, dict):
        raise DrawingTemplateError("DRAWING_TEMPLATE_NOT_BOUND", "Drawing plan has no bound template")
    path = _rooted(template.get("drawing_template_path"), allowed_roots,
                   "drawing template", ".drwdot")
    if _hash(path) != template.get("drawing_template_sha256"):
        raise DrawingTemplateError("DRAWING_TEMPLATE_HASH_MISMATCH",
                                   "Drawing template changed after plan binding")
    sheet_format = template.get("sheet_format")
    if sheet_format:
        format_path = _rooted(sheet_format.get("path"), allowed_roots,
                              "sheet format", ".slddrt")
        if _hash(format_path) != sheet_format.get("sha256"):
            raise DrawingTemplateError("DRAWING_SHEET_FORMAT_HASH_MISMATCH",
                                       "Sheet format changed after plan binding")
    return True
