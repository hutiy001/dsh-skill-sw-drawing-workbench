"""SolidWorks 2024 copy-only repair backend.

The adapter currently executes only an explicitly reviewed distance-mate edit.
Mate suppression remains disabled until a reliable redundancy proof is available.
"""
from __future__ import absolute_import

import hashlib
import math
import os
import re

import sw_native as N
from swwb_core.assembly_repair import NativeRepairBackend, RepairPlanError

SW_SET_VALUE_IN_THIS_CONFIGURATION = 1
SW_IN_THIS_CONFIGURATION = 1
SW_MATE_DISTANCE = 5


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _scalar(value, field):
    if isinstance(value, (list, tuple)):
        if len(value) != 1:
            raise RepairPlanError("SW_REPAIR_NATIVE_VALUE_INVALID",
                                  field + " did not return exactly one value")
        value = value[0]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RepairPlanError("SW_REPAIR_NATIVE_VALUE_INVALID",
                              field + " did not return a numeric value")
    value = float(value)
    if not math.isfinite(value):
        raise RepairPlanError("SW_REPAIR_NATIVE_VALUE_INVALID",
                              field + " returned a non-finite value")
    return value


def _mm(value, field):
    if isinstance(value, bool):
        raise RepairPlanError("SW_REPAIR_INPUT_INVALID", field + " must be numeric mm")
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        match = re.match(r"^\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*(?:mm)?\s*$", value)
        if not match:
            raise RepairPlanError("SW_REPAIR_INPUT_INVALID", field + " must be a numeric mm value")
        result = float(match.group(1))
    else:
        raise RepairPlanError("SW_REPAIR_INPUT_INVALID", field + " must be numeric mm")
    if not math.isfinite(result):
        raise RepairPlanError("SW_REPAIR_INPUT_INVALID", field + " must be finite")
    return result


def _feature_name(feature):
    return str(N._prop(feature, "Name") or "")


def _iter_mate_features(doc, limit=1200):
    """Walk top-level features and MateGroup subfeatures, with a hard bound."""
    root = N._prop(doc, "FirstFeature")
    visited = 0
    while root is not None and visited < limit:
        visited += 1
        kind = str(N._prop(root, "GetTypeName2") or "")
        if kind == "MateGroup":
            child = N._prop(root, "GetFirstSubFeature")
            child_count = 0
            while child is not None and child_count < limit:
                child_count += 1
                yield child
                child = N._prop(child, "GetNextSubFeature")
            if child is not None:
                raise RepairPlanError("SW_REPAIR_FEATURE_TREE_LIMIT",
                                      "Mate subfeature traversal exceeded safety limit")
        elif kind.startswith("Mate"):
            yield root
        root = N._prop(root, "GetNextFeature")
    if root is not None:
        raise RepairPlanError("SW_REPAIR_FEATURE_TREE_LIMIT",
                              "Feature tree traversal exceeded safety limit")


def _active_configuration(doc):
    manager = N._prop(doc, "ConfigurationManager")
    active = N._prop(manager, "ActiveConfiguration") if manager is not None else None
    name = N._prop(active, "Name") if active is not None else None
    if not isinstance(name, str) or not name.strip():
        raise RepairPlanError("SW_REPAIR_CONFIGURATION_UNAVAILABLE",
                              "Cannot identify active assembly configuration")
    return name


def _read_distance_dimension(feature, expected_type=True):
    specific = N._prop(feature, "GetSpecificFeature2")
    if specific is None:
        raise RepairPlanError("SW_REPAIR_MATE_INTERFACE_UNAVAILABLE",
                              "Mate feature did not expose IMate2")
    mate_type = N._prop(specific, "Type")
    if expected_type and mate_type != SW_MATE_DISTANCE:
        raise RepairPlanError("SW_REPAIR_MATE_TYPE_MISMATCH",
                              "Target feature is not a distance mate")
    try:
        display_dimension = specific.DisplayDimension2(0)
    except Exception as exc:
        raise RepairPlanError("SW_REPAIR_MATE_DIMENSION_UNAVAILABLE",
                              "Cannot read distance mate display dimension: " + str(exc))
    if display_dimension is None:
        raise RepairPlanError("SW_REPAIR_MATE_DIMENSION_UNAVAILABLE",
                              "Distance mate has no first display dimension")
    dimension = N._prop(display_dimension, "GetDimension")
    if dimension is None:
        raise RepairPlanError("SW_REPAIR_DIMENSION_INTERFACE_UNAVAILABLE",
                              "Mate display dimension did not return IDimension")
    return specific, dimension


class SolidWorks2024RepairBackend(NativeRepairBackend):
    """Execute only bounded distance-mate changes on an already copied assembly.

    The backend does not create the copy. execute_repair_transaction owns that
    boundary and removes the derived file if apply or post-validation fails.
    """
    def __init__(self, allowed_roots, post_report_path, source_assembly_path,
                 source_sha256, visible=True, native_module=None,
                 quality_module=None, windows_check=None):
        self.allowed_roots = list(allowed_roots or [])
        if not self.allowed_roots:
            raise RepairPlanError("SW_REPAIR_ROOTS_REQUIRED", "Registered model-library roots are required")
        self.source_assembly_path = self._path_allowed(source_assembly_path)
        self.source_sha256 = str(source_sha256 or "")
        if not self.source_sha256.startswith("sha256:"):
            raise RepairPlanError("SW_REPAIR_SOURCE_HASH_REQUIRED", "Source assembly SHA-256 is required")
        self.post_report_path = self._path_allowed(post_report_path)
        self.visible = bool(visible)
        self.native = native_module or N
        self.quality = quality_module
        self.windows_check = windows_check or (lambda: os.name == "nt")
        self._applied_sha256 = None
        self._assembly_path = None

    def _path_allowed(self, path):
        canonical = os.path.normcase(os.path.realpath(os.path.abspath(path)))
        for root in self.allowed_roots:
            root = os.path.normcase(os.path.realpath(os.path.abspath(root)))
            try:
                if os.path.commonpath([canonical, root]) == root:
                    return canonical
            except ValueError:
                continue
        raise RepairPlanError("SW_REPAIR_PATH_OUTSIDE_ROOTS",
                              "Repair path is outside registered model-library roots")

    def _open_assembly(self, path):
        if not self.windows_check():
            raise RepairPlanError("SOLIDWORKS_WINDOWS_REQUIRED",
                                  "SolidWorks COM repair requires Windows")
        sw, _mode = self.native.connect(visible=self.visible)
        errors = 0
        warnings = 0
        sw.OpenDoc6(path, self.native.SW_DOC_ASSEMBLY, 1, "", errors, warnings)
        doc = self.native._prop(sw, "IActiveDoc2")
        if doc is None or self.native._prop(doc, "GetType") != self.native.SW_DOC_ASSEMBLY:
            raise RepairPlanError("SW_REPAIR_ASSEMBLY_OPEN_FAILED",
                                  "Target copy did not open as a SolidWorks assembly")
        active_path = self.native._prop(doc, "GetPathName")
        if (not active_path or os.path.normcase(os.path.realpath(active_path))
                != os.path.normcase(os.path.realpath(path))):
            raise RepairPlanError("SW_REPAIR_ACTIVE_DOCUMENT_MISMATCH",
                                  "Active document is not the requested derived assembly")
        if not self.native.activate_doc(sw, self.native.doc_title(doc)):
            raise RepairPlanError("SW_REPAIR_ACTIVATION_FAILED",
                                  "Could not activate the derived assembly")
        return sw, doc, doc.QueryInterface(self.native.load_typelib().IAssemblyDoc)

    def _verify_component_references(self, asm, doc):
        components = self.native.components(asm, doc=doc)
        if not components:
            raise RepairPlanError("SW_REPAIR_COMPONENTS_UNAVAILABLE",
                                  "Cannot enumerate assembly component references")
        stack = list(components)
        seen = set()
        count = 0
        while stack:
            component = stack.pop()
            name = str(self.native._prop(component, "Name2") or "")
            if name in seen:
                continue
            seen.add(name)
            count += 1
            if count > 10000:
                raise RepairPlanError("SW_REPAIR_COMPONENT_LIMIT",
                                      "Component reference traversal exceeded safety limit")
            path = self.native._prop(component, "GetPathName")
            if not path or not os.path.isfile(str(path)):
                raise RepairPlanError("SW_REPAIR_COMPONENT_REFERENCE_MISSING",
                                      "Component reference is unresolved: " + name)
            self._path_allowed(str(path))
            children = self.native._prop(component, "GetChildren")
            if children is not None:
                if not isinstance(children, (list, tuple)):
                    try:
                        children = list(children)
                    except Exception:
                        children = []
                stack.extend(children)

    def apply(self, assembly_copy, proposals):
        assembly_copy = self._path_allowed(assembly_copy)
        if assembly_copy == self.source_assembly_path:
            raise RepairPlanError("SW_REPAIR_SOURCE_OVERWRITE", "Native adapter refuses to edit the source assembly")
        if not os.path.isfile(self.source_assembly_path) or _sha256(self.source_assembly_path) != self.source_sha256:
            raise RepairPlanError("SW_REPAIR_SOURCE_BASELINE_MISMATCH", "Original source assembly changed before repair")
        if not os.path.isfile(assembly_copy) or os.path.getsize(assembly_copy) <= 0:
            raise RepairPlanError("SW_REPAIR_COPY_MISSING", "Derived assembly copy is missing")
        if not isinstance(proposals, list) or not proposals:
            raise RepairPlanError("SW_REPAIR_PROPOSALS_EMPTY",
                                  "No explicit repair proposals were approved")
        if os.path.exists(self.post_report_path):
            raise RepairPlanError("SW_REPAIR_REPORT_EXISTS",
                                  "Refusing to overwrite post-repair quality evidence")
        sw = doc = None
        before = _sha256(assembly_copy)
        if before != self.source_sha256:
            raise RepairPlanError("SW_REPAIR_COPY_BASELINE_MISMATCH",
                                  "Derived copy does not match the approved source assembly hash")
        try:
            sw, doc, asm = self._open_assembly(assembly_copy)
            self._verify_component_references(asm, doc)
            active_config = _active_configuration(doc)
            resolved = []
            for proposal in proposals:
                if not isinstance(proposal, dict):
                    raise RepairPlanError("SW_REPAIR_PROPOSAL_INVALID",
                                          "Repair proposal must be an object")
                if proposal.get("action") != "ADJUST_MATE_DISTANCE":
                    raise RepairPlanError("SW_REPAIR_ACTION_NOT_ENABLED_NATIVE",
                                          "Only ADJUST_MATE_DISTANCE is enabled; mate suppression is disabled")
                if proposal.get("issue_code") != "MATE_FEATURE_ERROR":
                    raise RepairPlanError("SW_REPAIR_ISSUE_EVIDENCE_MISMATCH",
                                          "Distance-mate repair must be bound to a G5 mate-feature error")
                target = proposal.get("target_feature")
                if not isinstance(target, str) or not target.strip():
                    raise RepairPlanError("SW_REPAIR_TARGET_INVALID",
                                          "target_feature must be an exact feature name")
                config = proposal.get("configuration_name")
                if config != active_config:
                    raise RepairPlanError("SW_REPAIR_CONFIGURATION_MISMATCH",
                                          "Approved configuration does not match active configuration")
                matches = [feature for feature in _iter_mate_features(doc)
                           if _feature_name(feature) == target]
                if len(matches) != 1:
                    raise RepairPlanError("SW_REPAIR_TARGET_NOT_UNIQUE",
                                          "Exact Mate feature name did not resolve uniquely: " + target)
                feature = matches[0]
                specific, dimension = _read_distance_dimension(feature)
                expected_mm = _mm(proposal.get("expected_current"), "expected_current")
                proposed_mm = _mm(proposal.get("proposed_value"), "proposed_value")
                bounds = proposal.get("bounds")
                if not isinstance(bounds, dict):
                    raise RepairPlanError("SW_REPAIR_BOUNDS_REQUIRED",
                                          "Explicit engineering min/max bounds are required")
                lower = _mm(bounds.get("min"), "bounds.min")
                upper = _mm(bounds.get("max"), "bounds.max")
                if lower > upper or not lower <= proposed_mm <= upper:
                    raise RepairPlanError("SW_REPAIR_VALUE_OUT_OF_BOUNDS",
                                          "Proposed distance is outside approved engineering bounds")
                if self.native._prop(dimension, "ReadOnly") is True:
                    raise RepairPlanError("SW_REPAIR_DIMENSION_READ_ONLY",
                                          "Mate dimension is read-only: " + target)
                if self.native._prop(dimension, "IsReference") is True:
                    raise RepairPlanError("SW_REPAIR_DIMENSION_DRIVEN",
                                          "Mate dimension is a reference dimension: " + target)
                current_m = _scalar(dimension.GetSystemValue3(
                    SW_IN_THIS_CONFIGURATION, None), "IDimension.GetSystemValue3")
                current_mm = current_m * 1000.0
                if abs(current_mm - expected_mm) > 0.001:
                    raise RepairPlanError("SW_REPAIR_DIMENSION_BASELINE_MISMATCH",
                                          "Current mate dimension differs from approved expected_current")
                resolved.append((target, dimension, expected_mm, proposed_mm))
            if len({item[0] for item in resolved}) != len(resolved):
                raise RepairPlanError("SW_REPAIR_DUPLICATE_TARGET",
                                      "A Mate feature may be modified only once per transaction")
            for target, dimension, expected_mm, proposed_mm in resolved:
                result = dimension.SetSystemValue3(
                    proposed_mm / 1000.0, SW_SET_VALUE_IN_THIS_CONFIGURATION, None)
                if result is None or int(result) != 0:
                    raise RepairPlanError("SW_REPAIR_DIMENSION_SET_FAILED",
                                          "SetSystemValue3 did not report success for " + target)
            rebuild = doc.EditRebuild3()
            if rebuild is not True:
                raise RepairPlanError("SW_REPAIR_REBUILD_FAILED",
                                      "EditRebuild3 did not report success")
            force = doc.ForceRebuild3(False)
            if force is not True:
                raise RepairPlanError("SW_REPAIR_FORCE_REBUILD_FAILED",
                                      "ForceRebuild3 did not report success")
            for target, dimension, _expected_mm, proposed_mm in resolved:
                actual_m = _scalar(dimension.GetSystemValue3(
                    SW_IN_THIS_CONFIGURATION, None), "IDimension.GetSystemValue3")
                if abs(actual_m * 1000.0 - proposed_mm) > 0.001:
                    raise RepairPlanError("SW_REPAIR_DIMENSION_READBACK_FAILED",
                                          "Mate dimension read-back differs from approved value: " + target)
            save = doc.Save3(1, 0, 0)
            if isinstance(save, tuple):
                success = bool(save[0]) if save else False
                errors = save[1] if len(save) > 1 else 0
                if not success or errors not in (0, None):
                    raise RepairPlanError("SW_REPAIR_SAVE_FAILED",
                                          "SolidWorks Save3 returned failure/errors")
            elif save is not True:
                raise RepairPlanError("SW_REPAIR_SAVE_FAILED",
                                      "SolidWorks Save3 did not report success")
            if not os.path.isfile(assembly_copy) or os.path.getsize(assembly_copy) <= 0:
                raise RepairPlanError("SW_REPAIR_SAVED_COPY_MISSING",
                                      "Saved derived assembly is missing or empty")
            after = _sha256(assembly_copy)
            if _sha256(self.source_assembly_path) != self.source_sha256:
                raise RepairPlanError("SW_REPAIR_SOURCE_MUTATED",
                                      "Original source assembly changed during native repair")
            if after == before:
                raise RepairPlanError("SW_REPAIR_SAVED_COPY_UNCHANGED",
                                      "Derived assembly hash did not change after the approved edit")
            self._applied_sha256 = after
            self._assembly_path = assembly_copy
            return {
                "assembly_path": assembly_copy,
                "sha256_before_edit": before,
                "sha256_after_edit": after,
                "modified_mates": [item[0] for item in resolved],
                "configuration": active_config,
                "rebuild_verified": True,
                "save_verified": True,
            }
        finally:
            if sw is not None and doc is not None:
                try:
                    sw.CloseDoc(self.native.doc_title(doc))
                except Exception:
                    pass

    def validate(self, assembly_copy):
        assembly_copy = self._path_allowed(assembly_copy)
        if assembly_copy != self._assembly_path or not self._applied_sha256:
            raise RepairPlanError("SW_REPAIR_VALIDATION_NOT_BOUND",
                                  "Post-check is not bound to this backend's applied assembly")
        if _sha256(self.source_assembly_path) != self.source_sha256:
            raise RepairPlanError("SW_REPAIR_SOURCE_MUTATED",
                                  "Original source assembly changed before G5 post-validation")
        if _sha256(assembly_copy) != self._applied_sha256:
            raise RepairPlanError("SW_REPAIR_POSTCHECK_HASH_MISMATCH",
                                  "Assembly changed after repair and before G5 verification")
        if os.path.exists(self.post_report_path):
            raise RepairPlanError("SW_REPAIR_REPORT_EXISTS",
                                  "Refusing to overwrite post-repair quality evidence")
        quality = self.quality
        if quality is None:
            import assembly_quality_executor as quality
        result = quality.validate_saved_assembly(assembly_copy, self.post_report_path)
        if not isinstance(result, dict) or result.get("status") != "PASS":
            raise RepairPlanError("REPAIR_POST_VALIDATION_FAILED",
                                  "Full G5 quality verification did not PASS")
        if _sha256(self.source_assembly_path) != self.source_sha256:
            raise RepairPlanError("SW_REPAIR_SOURCE_MUTATED",
                                  "Original source assembly changed during G5 post-validation")
        if _sha256(assembly_copy) != self._applied_sha256:
            raise RepairPlanError("SW_REPAIR_POSTCHECK_MUTATED_ASSEMBLY",
                                  "G5 validation unexpectedly changed the repaired assembly")
        result["artifact"] = {
            "report_path": self.post_report_path,
            "report_sha256": _sha256(self.post_report_path),
            "assembly_sha256": self._applied_sha256,
        }
        return result
