"""Offline design-intent to reviewable part workflow planning.

This planner selects routes and orders tasks; it does not generate geometry or
execute SolidWorks. Every CAD-affecting step remains approval-gated and pending
machine validation until an installation acceptance record exists.
"""
from __future__ import absolute_import

import copy
import os
import re

from .feature_graph import FeatureGraphError, FeatureGraphPlanner, FeatureGraphValidator
from .protocol import stable_fingerprint

PLAN_SCHEMA = "swwb.design-workflow-plan.v1"
_COMPONENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_REUSE_ACTIONS = {
    "COPY_AND_REUSE_AFTER_VALIDATION",
    "COPY_AND_ADAPT_AFTER_INTERFACE_REVIEW",
    "REVIEW_SOURCE_THEN_REUSE",
    "REVIEW_SOURCE_THEN_ADAPT",
}


class DesignWorkflowError(ValueError):
    def __init__(self, code, message, path=None):
        ValueError.__init__(self, message)
        self.code = code
        self.path = path


def _fail(code, message, path=None):
    raise DesignWorkflowError(code, message, path)


def _validate_component_dependencies(components):
    by_id = {item["component_id"]: item for item in components}
    incoming = {}
    for item in components:
        deps = item.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(x, str) for x in deps):
            _fail("DESIGN_DEPENDENCIES_INVALID",
                  "depends_on must be a list of component IDs",
                  "components." + item["component_id"])
        if len(deps) != len(set(deps)) or item["component_id"] in deps:
            _fail("DESIGN_DEPENDENCIES_INVALID",
                  "Component dependencies must be unique and cannot include self",
                  "components." + item["component_id"])
        missing = set(deps) - set(by_id)
        if missing:
            _fail("DESIGN_DEPENDENCY_MISSING",
                  "Unknown component dependencies: " + ", ".join(sorted(missing)),
                  "components." + item["component_id"])
        incoming[item["component_id"]] = set(deps)
    ready = sorted(key for key, deps in incoming.items() if not deps)
    order = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for key in sorted(incoming):
            if current in incoming[key]:
                incoming[key].remove(current)
                if not incoming[key] and key not in order and key not in ready:
                    ready.append(key)
                    ready.sort()
    if len(order) != len(components):
        _fail("DESIGN_DEPENDENCY_CYCLE", "Component dependency graph contains a cycle")
    return order


class DesignWorkflowPlanner(object):
    """Create deterministic, reviewable work packages from an approved design brief."""

    def __init__(self, graph_validator=None, graph_planner=None):
        self.graph_validator = graph_validator or FeatureGraphValidator()
        self.graph_planner = graph_planner or FeatureGraphPlanner(self.graph_validator)

    def _route(self, component, reuse):
        candidates = (reuse or {}).get("candidates", [])
        if not isinstance(candidates, list):
            _fail("DESIGN_REUSE_RESULT_INVALID", "Reuse candidates must be a list",
                  "reuse_results." + component["component_id"])
        reusable = [item for item in candidates
                    if isinstance(item, dict) and item.get("action") in _REUSE_ACTIONS]
        reusable.sort(key=lambda item: (
            -float(item.get("score", 0) or 0),
            str(item.get("asset_revision_id", "")),
        ))
        selected = reusable[0] if reusable else None
        if selected:
            action = selected["action"]
            if action == "COPY_AND_REUSE_AFTER_VALIDATION":
                return "COPY_REUSE", selected, [
                    ("COPY_SOURCE_TO_PROJECT", "Copy verified source to project workspace", True),
                    ("VALIDATE_INTERFACES_AND_GEOMETRY", "Validate interfaces, geometry and tolerances", True),
                ]
            if action == "COPY_AND_ADAPT_AFTER_INTERFACE_REVIEW":
                return "COPY_ADAPT", selected, [
                    ("REVIEW_SOURCE_AND_INTERFACES", "Review source asset, license and interface compatibility", True),
                    ("COPY_SOURCE_TO_PROJECT", "Create a copy-on-write project derivative", True),
                    ("ADAPT_FEATURES", "Adapt dimensions/features against approved bounds", True),
                    ("VALIDATE_INTERFACES_AND_GEOMETRY", "Validate all changed and dependent interfaces", True),
                ]
            if action in ("REVIEW_SOURCE_THEN_REUSE", "REVIEW_SOURCE_THEN_ADAPT"):
                tasks = [
                    ("REVIEW_SOURCE_LICENSE_AND_ENGINEERING", "Resolve source lifecycle, license and engineering review", True),
                ]
                if action == "REVIEW_SOURCE_THEN_ADAPT":
                    tasks.extend([
                        ("COPY_SOURCE_TO_PROJECT", "Create a copy-on-write project derivative", True),
                        ("ADAPT_FEATURES", "Adapt dimensions/features against approved bounds", True),
                        ("VALIDATE_INTERFACES_AND_GEOMETRY", "Validate all changed and dependent interfaces", True),
                    ])
                    return "REVIEW_THEN_ADAPT", selected, tasks
                tasks.extend([
                    ("COPY_SOURCE_TO_PROJECT", "Copy reviewed source to project workspace", True),
                    ("VALIDATE_INTERFACES_AND_GEOMETRY", "Validate interfaces, geometry and tolerances", True),
                ])
                return "REVIEW_THEN_REUSE", selected, tasks
        graph = component.get("feature_graph")
        if graph is not None:
            try:
                validated_graph = self.graph_validator.validate(graph)
            except FeatureGraphError as exc:
                _fail("DESIGN_FEATURE_GRAPH_INVALID",
                      "Component Feature Graph is invalid: " + str(exc),
                      "components." + component["component_id"] + ".feature_graph")
            if component.get("native_execution"):
                if not validated_graph["graph"].get("acceptance_criteria"):
                    _fail("DESIGN_GEOMETRY_ACCEPTANCE_REQUIRED",
                          "Native Feature Graph execution requires explicit acceptance_criteria",
                          "components." + component["component_id"] + ".feature_graph.acceptance_criteria")
                return "FEATURE_GRAPH_BUILD", None, [
                    ("VALIDATE_FEATURE_GRAPH", "Validate the approved Feature Graph", False),
                    ("REVIEW_MODELING_PLAN", "Review ordered features, dimensions and dependencies", True),
                    ("BUILD_FEATURE_GRAPH_PART", "Build an editable native SLDPRT from the approved Feature Graph", True),
                    ("VALIDATE_INTERMEDIATE_GEOMETRY", "Validate solids, dimensions and geometric assertions", True),
                ]
            return "FEATURE_GRAPH_BUILD", None, [
                ("VALIDATE_FEATURE_GRAPH", "Validate the approved Feature Graph", False),
                ("REVIEW_MODELING_PLAN", "Review ordered features, dimensions and dependencies", True),
                ("EXECUTE_FEATURE_GRAPH", "Execute approved modeling operations through CAD adapter", True),
                ("VALIDATE_INTERMEDIATE_GEOMETRY", "Validate solids, dimensions and geometric assertions", True),
            ]
        archetype = component.get("partforge_archetype")
        if component.get("partforge_supported") is True and isinstance(archetype, str) and archetype.strip():
            return "PARTFORGE_CANDIDATE", None, [
                ("REVIEW_PARTFORGE_PARAMETERS", "Review archetype, standard and parameter mapping", True),
                ("GENERATE_PARTFORGE_STEP", "Generate neutral geometry in isolated worker", True),
                ("CONVERT_TO_NATIVE_PART", "Convert to native SLDPRT through SolidWorks adapter", True),
                ("VALIDATE_INTERMEDIATE_GEOMETRY", "Validate solids, dimensions and geometric assertions", True),
            ]
        return "FEATURE_GRAPH_AUTHORING_REQUIRED", None, [
            ("AUTHOR_FEATURE_GRAPH", "Author Feature Graph from approved design input", True),
            ("VALIDATE_FEATURE_GRAPH", "Validate schema, operations, ranges and DAG", False),
            ("REVIEW_MODELING_PLAN", "Review ordered features, dimensions and dependencies", True),
            ("EXECUTE_FEATURE_GRAPH", "Execute approved modeling operations through CAD adapter", True),
            ("VALIDATE_INTERMEDIATE_GEOMETRY", "Validate solids, dimensions and geometric assertions", True),
        ]

    def plan(self, request, reuse_results=None):
        if not isinstance(request, dict):
            _fail("DESIGN_REQUEST_INVALID", "Design request must be an object")
        for key in ("design_id", "design_input", "components"):
            if key not in request:
                _fail("DESIGN_FIELDS_REQUIRED", "Missing field: " + key)
        design_id = request["design_id"]
        if not isinstance(design_id, str) or not _COMPONENT_ID.match(design_id):
            _fail("DESIGN_ID_INVALID", "design_id must be a stable identifier")
        brief = request["design_input"]
        if not isinstance(brief, dict) or not brief:
            _fail("DESIGN_INPUT_REQUIRED", "design_input must be a non-empty approved input object")
        if brief.get("approval_status") not in ("APPROVED", "BASELINED"):
            _fail("DESIGN_INPUT_NOT_APPROVED",
                  "Design input must be explicitly APPROVED or BASELINED before planning")
        if not isinstance(brief.get("requirements"), list) or not brief["requirements"]:
            _fail("DESIGN_REQUIREMENTS_REQUIRED",
                  "At least one explicit design requirement is required")
        requirement_ids = set()
        for index, requirement in enumerate(brief["requirements"]):
            if (not isinstance(requirement, dict)
                    or not isinstance(requirement.get("id"), str)
                    or not requirement["id"].strip()
                    or not isinstance(requirement.get("text"), str)
                    or not requirement["text"].strip()):
                _fail("DESIGN_REQUIREMENT_INVALID",
                      "Each requirement needs a stable id and explicit text",
                      "design_input.requirements[%d]" % index)
            if requirement["id"] in requirement_ids:
                _fail("DESIGN_REQUIREMENT_ID_DUPLICATE",
                      "Requirement IDs must be unique",
                      "design_input.requirements[%d]" % index)
            requirement_ids.add(requirement["id"])
        components = request["components"]
        if not isinstance(components, list) or not components:
            _fail("DESIGN_COMPONENTS_REQUIRED", "At least one component is required")
        normalized = []
        seen = set()
        for index, raw in enumerate(components):
            path = "components[%d]" % index
            if not isinstance(raw, dict):
                _fail("DESIGN_COMPONENT_INVALID", "Component must be an object", path)
            component_id = raw.get("component_id")
            if not isinstance(component_id, str) or not _COMPONENT_ID.match(component_id):
                _fail("DESIGN_COMPONENT_ID_INVALID", "Invalid component_id", path)
            if component_id in seen:
                _fail("DESIGN_COMPONENT_ID_DUPLICATE", "component_id must be unique", path)
            seen.add(component_id)
            name = raw.get("name")
            if not isinstance(name, str) or not name.strip():
                _fail("DESIGN_COMPONENT_NAME_REQUIRED", "Component name is required", path)
            deps = raw.get("depends_on", [])
            if raw.get("feature_graph") is not None:
                try:
                    self.graph_validator.validate(raw["feature_graph"])
                except FeatureGraphError as exc:
                    _fail("DESIGN_FEATURE_GRAPH_INVALID",
                          "Component Feature Graph is invalid: " + str(exc),
                          path + ".feature_graph")
            native_execution = raw.get("native_execution")
            if native_execution is not None:
                if not isinstance(native_execution, dict):
                    _fail("DESIGN_NATIVE_EXECUTION_INVALID",
                          "native_execution must be an object", path + ".native_execution")
                required_native = ("graph_path", "part_template_path", "output_path", "allowed_roots")
                missing_native = [key for key in required_native if key not in native_execution]
                if missing_native:
                    _fail("DESIGN_NATIVE_EXECUTION_FIELDS_REQUIRED",
                          "native_execution is missing: " + ", ".join(missing_native),
                          path + ".native_execution")
                for key in required_native[:3]:
                    if not isinstance(native_execution[key], str) or not native_execution[key].strip():
                        _fail("DESIGN_NATIVE_EXECUTION_PATH_INVALID",
                              key + " must be a non-empty path", path + ".native_execution." + key)
                if (not isinstance(native_execution["allowed_roots"], list)
                        or not native_execution["allowed_roots"]
                        or any(not isinstance(root, str) or not root.strip()
                               for root in native_execution["allowed_roots"])):
                    _fail("DESIGN_NATIVE_EXECUTION_ROOTS_INVALID",
                          "allowed_roots must be a non-empty list of paths",
                          path + ".native_execution.allowed_roots")
                if set(native_execution) - set(required_native):
                    _fail("DESIGN_NATIVE_EXECUTION_KEY_UNSUPPORTED",
                          "Unknown native_execution keys", path + ".native_execution")
            normalized.append({
                "component_id": component_id,
                "name": name.strip(),
                "category": str(raw.get("category") or ""),
                "depends_on": copy.deepcopy(deps),
                "target_geometry": copy.deepcopy(raw.get("target_geometry")),
                "target_interfaces": copy.deepcopy(raw.get("target_interfaces")),
                "feature_graph": copy.deepcopy(raw.get("feature_graph")),
                "native_execution": copy.deepcopy(native_execution),
                "partforge_supported": raw.get("partforge_supported") is True,
                "partforge_archetype": raw.get("partforge_archetype"),
                "criticality": str(raw.get("criticality") or "NORMAL").upper(),
            })
            if normalized[-1]["criticality"] not in ("LOW", "NORMAL", "HIGH", "SAFETY_CRITICAL"):
                _fail("DESIGN_CRITICALITY_INVALID", "Unsupported criticality", path)
        component_order = _validate_component_dependencies(normalized)
        assembly_execution = request.get("assembly_execution")
        if assembly_execution is not None:
            if not isinstance(assembly_execution, dict):
                _fail("DESIGN_ASSEMBLY_EXECUTION_INVALID",
                      "assembly_execution must be an object")
            required_assembly = ("recipe_path", "output_path", "allowed_roots")
            if set(assembly_execution) != set(required_assembly):
                _fail("DESIGN_ASSEMBLY_EXECUTION_FIELDS_REQUIRED",
                      "assembly_execution requires exactly recipe_path, output_path and allowed_roots")
            for key in ("recipe_path", "output_path"):
                value = assembly_execution[key]
                if not isinstance(value, str) or not value.strip():
                    _fail("DESIGN_ASSEMBLY_PATH_INVALID",
                          key + " must be a non-empty path", "assembly_execution." + key)
            if os.path.splitext(assembly_execution["recipe_path"])[1].lower() != ".json":
                _fail("DESIGN_ASSEMBLY_RECIPE_EXTENSION_INVALID",
                      "recipe_path must end in .json")
            if os.path.splitext(assembly_execution["output_path"])[1].lower() != ".sldasm":
                _fail("DESIGN_ASSEMBLY_OUTPUT_EXTENSION_INVALID",
                      "output_path must end in .SLDASM")
            roots = assembly_execution["allowed_roots"]
            if (not isinstance(roots, list) or not roots
                    or any(not isinstance(root, str) or not root.strip() for root in roots)):
                _fail("DESIGN_ASSEMBLY_ROOTS_INVALID",
                      "allowed_roots must be a non-empty list of paths")
        reuse_results = reuse_results or {}
        if not isinstance(reuse_results, dict):
            _fail("DESIGN_REUSE_RESULT_INVALID", "reuse_results must be an object")
        tasks = []
        component_plans = []
        final_task_by_component = {}
        for component_id in component_order:
            component = next(item for item in normalized if item["component_id"] == component_id)
            route, source, route_tasks = self._route(component, reuse_results.get(component_id))
            route_tasks = list(route_tasks)
            if route in ("COPY_REUSE", "REVIEW_THEN_REUSE"):
                route_tasks.append((
                    "REGISTER_PROJECT_REFERENCE",
                    "Register the reviewed source revision in the project manifest",
                    True,
                ))
            else:
                route_tasks.extend([
                    ("ENGINEERING_ACCEPTANCE_REVIEW",
                     "Complete independent engineering, tolerance, material and license review", True),
                    ("REGISTER_ASSET_UNVERIFIED",
                     "Register generated derivative as UNVERIFIED with source and evidence links", True),
                ])
            previous = []
            upstream = [final_task_by_component[x] for x in component["depends_on"]]
            for sequence, (kind, title, approval) in enumerate(route_tasks, 1):
                task_id = component_id + "." + str(sequence).zfill(2) + "." + kind.lower()
                deps = list(previous[-1:]) + (upstream if sequence == 1 else [])
                task = {
                    "task_id": task_id, "component_id": component_id,
                    "sequence": sequence, "kind": kind, "title": title,
                    "depends_on": sorted(set(deps)),
                    "approval_required": bool(approval),
                    "state": "BLOCKED_PENDING_APPROVAL" if approval else "READY_FOR_REVIEW",
                    "execution_state": "PLAN_ONLY",
                    "machine_validation_state": "MACHINE_VALIDATION_PENDING",
                }
                if kind == "BUILD_FEATURE_GRAPH_PART":
                    native = component["native_execution"]
                    task["worker_request"] = {
                        "operation": "build_feature_graph_part",
                        "payload": dict(copy.deepcopy(native),
                                        require_geometry_validation=True),
                    }
                tasks.append(task)
                previous.append(task_id)
            final_task_by_component[component_id] = previous[-1]
            component_plans.append({
                "component_id": component_id, "name": component["name"],
                "route": route,
                "source_asset_revision_id": (source or {}).get("asset_revision_id"),
                "source_asset_id": (source or {}).get("asset_id"),
                "depends_on": list(component["depends_on"]),
                "criticality": component["criticality"],
                "final_task_id": previous[-1],
                "lifecycle_after_generation": (
                    "UNCHANGED_SOURCE_LIFECYCLE" if route in ("COPY_REUSE", "REVIEW_THEN_REUSE")
                    else "UNVERIFIED"
                ),
                "planning_warnings": (
                    ["TARGET_GEOMETRY_PROFILE_INCOMPLETE_LOCAL_REUSE_SEARCH_SKIPPED"]
                    if not isinstance(component.get("target_geometry"), dict)
                    or not all(key in component["target_geometry"] for key in (
                        "bbox_mm", "volume_mm3", "surface_area_mm2", "solid_count", "face_count"
                    )) else []
                ),
                "feature_graph_plan": (
                    self.graph_planner.plan(component["feature_graph"])
                    if component.get("feature_graph") is not None else None
                ),
            })
        assembly_plan = None
        if assembly_execution is not None:
            upstream = sorted(final_task_by_component.values())
            review_id = "assembly.01.review_assembly_plan"
            build_id = "assembly.02.build_assembly_recipe"
            tasks.append({
                "task_id": review_id, "component_id": "ASSEMBLY",
                "sequence": 1, "kind": "REVIEW_ASSEMBLY_PLAN",
                "title": "Review component instances, interface references, mate types and assembly order",
                "depends_on": upstream,
                "approval_required": True,
                "state": "BLOCKED_PENDING_APPROVAL",
                "execution_state": "PLAN_ONLY",
                "machine_validation_state": "MACHINE_VALIDATION_PENDING",
            })
            tasks.append({
                "task_id": build_id, "component_id": "ASSEMBLY",
                "sequence": 2, "kind": "BUILD_ASSEMBLY_RECIPE",
                "title": "Build and verify native SolidWorks assembly from approved recipe",
                "depends_on": [review_id],
                "approval_required": True,
                "state": "BLOCKED_PENDING_APPROVAL",
                "execution_state": "PLAN_ONLY",
                "machine_validation_state": "MACHINE_VALIDATION_PENDING",
                "worker_request": {
                    "operation": "build_assembly_recipe",
                    "payload": copy.deepcopy(assembly_execution),
                },
            })
            quality_id = "assembly.03.validate_assembly_quality"
            report_path = os.path.join(
                os.path.dirname(os.path.abspath(assembly_execution["output_path"])),
                "review", "assembly_quality.json",
            )
            tasks.append({
                "task_id": quality_id, "component_id": "ASSEMBLY",
                "sequence": 3, "kind": "VALIDATE_ASSEMBLY_QUALITY",
                "title": "Run read-only SolidWorks interference, component constraint and mate feature diagnostics",
                "depends_on": [build_id],
                "approval_required": True,
                "state": "BLOCKED_PENDING_APPROVAL",
                "execution_state": "PLAN_ONLY",
                "machine_validation_state": "MACHINE_VALIDATION_PENDING",
                "worker_request": {
                    "operation": "validate_assembly_quality",
                    "payload": {
                        "assembly_path": os.path.abspath(assembly_execution["output_path"]),
                        "report_path": report_path,
                        "allowed_roots": copy.deepcopy(assembly_execution["allowed_roots"]),
                    },
                },
            })
            repair_plan_id = "assembly.04.plan_repairs"
            repair_plan_path = os.path.join(
                os.path.dirname(os.path.abspath(assembly_execution["output_path"])),
                "review", "assembly_repair_plan.json",
            )
            tasks.append({
                "task_id": repair_plan_id, "component_id": "ASSEMBLY",
                "sequence": 4, "kind": "PLAN_ASSEMBLY_REPAIRS",
                "title": "Analyze G5 evidence and create conservative, non-mutating repair proposals",
                "depends_on": [quality_id],
                "approval_required": False,
                "state": "READY_AFTER_DEPENDENCIES",
                "execution_state": "PLAN_ONLY",
                "machine_validation_state": "MACHINE_VALIDATION_PENDING",
                "worker_request": {
                    "operation": "plan_assembly_repairs",
                    "payload": {
                        "assembly_path": os.path.abspath(assembly_execution["output_path"]),
                        "quality_report_path": report_path,
                        "output_path": repair_plan_path,
                        "allowed_roots": copy.deepcopy(assembly_execution["allowed_roots"]),
                        "policy": copy.deepcopy(assembly_execution.get("repair_policy") or {}),
                    },
                },
            })
            repair_execute_id = "assembly.05.execute_approved_repairs"
            repair_output_dir = os.path.join(os.path.dirname(os.path.abspath(assembly_execution["output_path"])), "repair")
            repaired_assembly_path = os.path.join(repair_output_dir, "assembly_repaired.SLDASM")
            post_repair_report_path = os.path.join(repair_output_dir, "review", "assembly_quality_post_repair.json")
            tasks.append({
                "task_id": repair_execute_id, "component_id": "ASSEMBLY",
                "sequence": 5, "kind": "EXECUTE_ASSEMBLY_REPAIR",
                "title": "Execute only the independently approved runtime G6 repair plan on a derived copy and rerun G5",
                "depends_on": [repair_plan_id],
                "approval_required": False,
                "state": "READY_AFTER_DEPENDENCIES",
                "execution_state": "DYNAMIC_PLAN_APPROVAL_REQUIRED",
                "machine_validation_state": "MACHINE_VALIDATION_PENDING",
                "worker_request": {
                    "operation": "execute_assembly_repair",
                    "payload": {
                        "assembly_path": os.path.abspath(assembly_execution["output_path"]),
                        "quality_report_path": report_path,
                        "repair_plan_path": repair_plan_path,
                        "output_path": repaired_assembly_path,
                        "post_quality_report_path": post_repair_report_path,
                        "allowed_roots": copy.deepcopy(assembly_execution["allowed_roots"]),
                    },
                },
            })
            assembly_plan = {
                "assembly_id": design_id + ".assembly",
                "review_task_id": review_id,
                "build_task_id": build_id,
                "quality_task_id": quality_id,
                "quality_report_path": report_path,
                "repair_plan_task_id": repair_plan_id,
                "repair_plan_path": repair_plan_path,
                "repair_execute_task_id": repair_execute_id,
                "repaired_assembly_path": repaired_assembly_path,
                "post_repair_quality_report_path": post_repair_report_path,
                "repair_execution_state": "DYNAMIC_PLAN_APPROVAL_REQUIRED",
                "depends_on_component_tasks": upstream,
                "execution_state": "PLAN_ONLY",
                "machine_validation_state": "MACHINE_VALIDATION_PENDING",
                "native_acceptance": [
                    "all_source_parts_present",
                    "all_component_instances_inserted",
                    "all_declared_mates_created",
                    "exactly_one_fixed_base",
                    "saved_assembly_reopened_from_disk",
                    "native_interference_detection_completed",
                    "component_constraint_status_captured",
                    "mate_feature_errors_captured",
                    "quality_report_persisted_with_provenance",
                    "evidence_bound_repair_plan_persisted",
                    "repair_proposals_require_independent_approval",
                    "copy_on_write_and_full_g5_post_repair_gate_required",
                ],
                "deferred_acceptance": [
                    "exact_motion_study_degrees_of_freedom",
                    "motion_analysis_redundant_mate_solver",
                    "interface_fit_and_tolerance",
                    "manufacturability",
                ],
            }
        for component in component_plans:
            component["dependent_components"] = sorted(
                item["component_id"] for item in component_plans
                if component["component_id"] in item["depends_on"]
            )
        plan_body = {
            "plan_schema": PLAN_SCHEMA,
            "design_id": design_id,
            "design_input_fingerprint": stable_fingerprint(brief),
            "component_order": component_order,
            "components": component_plans,
            "assembly": assembly_plan,
            "tasks": tasks,
            "approval_policy": {
                "require_approval_before_cad_mutation": True,
                "require_independent_engineering_review": True,
                "require_license_review_for_reused_sources": True,
                "never_auto_promote_generated_assets": True,
            },
            "execution_state": "PLAN_ONLY",
            "machine_validation_state": "MACHINE_VALIDATION_PENDING",
        }
        plan_body["plan_fingerprint"] = stable_fingerprint(plan_body)
        return plan_body
