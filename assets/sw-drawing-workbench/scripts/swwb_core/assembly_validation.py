"""Strict offline validation for the native assembly recipe contract.

This module validates intent and references before SolidWorks is launched. It
does not claim that mates solve, parts do not interfere, or an assembly is
manufacturable; those require native inspection and engineering review.
"""
from __future__ import absolute_import

import math
import os
import re

SUPPORTED_MATES = frozenset(("concentric", "distance", "perpendicular", "parallel"))
ALIGNMENTS = frozenset(("closest", "aligned", "anti_aligned"))
CYLINDER = re.compile(r"^(CYL|CYLX|CYLY|CYLZ):([^@]+)@([^,]+),([^,]+),([^,]+)$", re.I)
PLANE = re.compile(r"^(PLANEX|PLANEY|PLANEZ):(.+)$", re.I)


class AssemblyRecipeError(ValueError):
    def __init__(self, code, message, path=None):
        ValueError.__init__(self, message)
        self.code = code
        self.path = path


def _fail(code, message, path=None):
    raise AssemblyRecipeError(code, message, path)


def _number(value, path, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail("ASSEMBLY_NUMBER_INVALID", "Expected a finite numeric value", path)
    value = float(value)
    if not math.isfinite(value) or (minimum is not None and value < minimum):
        _fail("ASSEMBLY_NUMBER_INVALID", "Numeric value is non-finite or below minimum", path)
    return value


def _part_path(value, path, roots, must_exist):
    if not isinstance(value, str) or not value.strip():
        _fail("ASSEMBLY_PART_PATH_REQUIRED", "Part path is required", path)
    absolute = os.path.abspath(value)
    if os.path.splitext(absolute)[1].lower() != ".sldprt":
        _fail("ASSEMBLY_PART_EXTENSION_INVALID", "Assembly source must be .SLDPRT", path)
    if roots:
        real = os.path.realpath(absolute)
        allowed = False
        for root in roots:
            base = os.path.realpath(os.path.abspath(root))
            try:
                if os.path.commonpath([os.path.normcase(base), os.path.normcase(real)]) == os.path.normcase(base):
                    allowed = True
                    break
            except ValueError:
                continue
        if not allowed:
            _fail("ASSEMBLY_PATH_OUTSIDE_ALLOWED_ROOTS", "Part path is outside allowed roots", path)
    if must_exist and not os.path.isfile(absolute):
        _fail("ASSEMBLY_PART_FILE_MISSING", "Part file does not exist", path)
    return absolute


def _entity(value, path):
    if not isinstance(value, str):
        _fail("ASSEMBLY_ENTITY_INVALID", "Entity declaration must be a string", path)
    match = CYLINDER.match(value.strip())
    if match:
        kind = match.group(1).upper()
        try:
            radius_raw = float(match.group(2))
            xyz_raw = [float(match.group(i)) for i in (3, 4, 5)]
        except (TypeError, ValueError):
            _fail("ASSEMBLY_ENTITY_INVALID", "Cylinder entity contains a non-numeric value", path)
        radius = _number(radius_raw, path + ".radius", 0.000001)
        xyz = [_number(item, path + ".coordinate") for item in xyz_raw]
        return {"kind": kind, "radius_mm": radius, "world_mm": xyz}
    match = PLANE.match(value.strip())
    if match:
        try:
            offset = float(match.group(2))
        except (TypeError, ValueError):
            _fail("ASSEMBLY_ENTITY_INVALID", "Plane entity contains a non-numeric offset", path)
        return {"kind": match.group(1).upper(),
                "offset_mm": _number(offset, path + ".offset")}
    _fail("ASSEMBLY_ENTITY_INVALID",
          "Entity must be CYL[XYZ]:radius@x,y,z or PLANEX/Y/Z:offset", path)


def validate_assembly_recipe(recipe, allowed_roots=None, require_files=False):
    """Normalize and validate a recipe; no SolidWorks imports or COM calls."""
    if not isinstance(recipe, dict):
        _fail("ASSEMBLY_RECIPE_INVALID", "Recipe must be an object")
    allowed_keys = {"base", "components", "mates", "output_path", "freeze_during_mates"}
    unknown = set(recipe) - allowed_keys
    if unknown:
        _fail("ASSEMBLY_RECIPE_UNKNOWN_KEY", "Unknown recipe keys: " + ", ".join(sorted(unknown)))
    roots = allowed_roots or []
    base = recipe.get("base")
    if not isinstance(base, dict) or set(base) - {"path", "config"}:
        _fail("ASSEMBLY_BASE_INVALID", "base must contain path and optional config")
    base_path = _part_path(base.get("path"), "base.path", roots, require_files)
    components = recipe.get("components")
    mates = recipe.get("mates")
    if not isinstance(components, list) or not isinstance(mates, list):
        _fail("ASSEMBLY_LISTS_REQUIRED", "components and mates must be lists")
    labels = {os.path.splitext(os.path.basename(base_path))[0]}
    if not labels or not next(iter(labels)):
        _fail("ASSEMBLY_BASE_LABEL_INVALID", "Base part filename must provide a label")
    normalized_components = []
    for i, item in enumerate(components):
        path = "components[%d]" % i
        if not isinstance(item, dict) or set(item) - {"path", "config", "name", "origin", "rotation"}:
            _fail("ASSEMBLY_COMPONENT_INVALID", "Component has invalid shape or keys", path)
        part_path = _part_path(item.get("path"), path + ".path", roots, require_files)
        label = item.get("name") or os.path.splitext(os.path.basename(part_path))[0]
        if not isinstance(label, str) or not label.strip():
            _fail("ASSEMBLY_COMPONENT_LABEL_INVALID", "Component label is required", path)
        label = label.strip()
        if label.casefold() in {x.casefold() for x in labels}:
            _fail("ASSEMBLY_COMPONENT_LABEL_DUPLICATE", "Component labels must be unique", path)
        labels.add(label)
        for field, default in (("origin", [0, 0, 0]), ("rotation", [0, 0, 0])):
            vec = item.get(field, default)
            if not isinstance(vec, (list, tuple)) or len(vec) != 3:
                _fail("ASSEMBLY_TRANSFORM_INVALID", field + " must contain three values", path + "." + field)
            for j, v in enumerate(vec):
                _number(v, path + "." + field + "[%d]" % j)
        normalized_components.append({"label": label, "path": part_path})
    mate_labels = set()
    for i, mate in enumerate(mates):
        path = "mates[%d]" % i
        if not isinstance(mate, dict) or set(mate) - {"label", "type", "align", "value", "lock_rotation", "entities"}:
            _fail("ASSEMBLY_MATE_INVALID", "Mate has invalid shape or keys", path)
        label = mate.get("label") or "mate-%d" % (i + 1)
        if not isinstance(label, str) or not label.strip() or label.casefold() in mate_labels:
            _fail("ASSEMBLY_MATE_LABEL_INVALID", "Mate labels must be non-empty and unique", path)
        mate_labels.add(label.casefold())
        mate_type = mate.get("type")
        if not isinstance(mate_type, str) or mate_type.lower() not in SUPPORTED_MATES:
            _fail("ASSEMBLY_MATE_TYPE_UNSUPPORTED",
                  "Supported native mate types: " + ", ".join(sorted(SUPPORTED_MATES)), path + ".type")
        align = str(mate.get("align") or "closest").lower()
        if align not in ALIGNMENTS:
            _fail("ASSEMBLY_MATE_ALIGNMENT_INVALID", "Unsupported mate alignment", path + ".align")
        value = _number(mate.get("value", 0), path + ".value", 0)
        if mate_type.lower() != "distance" and value != 0:
            _fail("ASSEMBLY_MATE_VALUE_UNSUPPORTED", "Only distance mates accept a non-zero value", path + ".value")
        if "lock_rotation" in mate and not isinstance(mate["lock_rotation"], bool):
            _fail("ASSEMBLY_MATE_LOCK_ROTATION_INVALID", "lock_rotation must be boolean", path)
        entities = mate.get("entities")
        if not isinstance(entities, list) or len(entities) != 2:
            _fail("ASSEMBLY_MATE_ENTITIES_INVALID", "Each mate requires exactly two entities", path + ".entities")
        refs = []
        for j, entity in enumerate(entities):
            ep = path + ".entities[%d]" % j
            if not isinstance(entity, dict) or set(entity) - {"component", "entity"}:
                _fail("ASSEMBLY_MATE_ENTITY_INVALID", "Mate entity has invalid shape", ep)
            component = entity.get("component")
            if not isinstance(component, str) or component not in labels:
                _fail("ASSEMBLY_MATE_COMPONENT_UNKNOWN", "Mate references an unknown component label", ep)
            _entity(entity.get("entity"), ep + ".entity")
            refs.append(component)
        if refs[0] == refs[1]:
            _fail("ASSEMBLY_MATE_SELF_REFERENCE", "A mate must connect two different components", path)
    freeze = recipe.get("freeze_during_mates")
    if freeze is not None and not isinstance(freeze, bool):
        _fail("ASSEMBLY_FREEZE_FLAG_INVALID", "freeze_during_mates must be boolean")
    if freeze is False:
        _fail("ASSEMBLY_BASE_MUST_BE_FIXED",
              "Governed assembly execution requires a fixed base component")
    return {
        "schema_version": "swwb.assembly-recipe.v1",
        "base_path": base_path,
        "components": normalized_components,
        "component_count": len(normalized_components) + 1,
        "mates_count": len(mates),
        "component_labels": sorted(labels),
        "mate_labels": sorted(mate_labels),
        "supported_mate_types": sorted(SUPPORTED_MATES),
        "native_validation_scope": ["component_presence", "mate_creation", "fixed_base", "saved_reopen"],
        "deferred_validation": ["interference", "remaining_degrees_of_freedom", "interface_fit", "manufacturability"],
    }
