"""D3-E offline tests for design-input baselines, route selection and task DAGs."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.design_workflow import DesignWorkflowError, DesignWorkflowPlanner


def base_request():
    return {
        "design_id": "assembly-alpha",
        "design_input": {
            "approval_status": "APPROVED",
            "requirements": [
                {"id": "REQ-1", "text": "Support a 100 N static load"},
                {"id": "REQ-2", "text": "Maintain 40 mm mounting pitch"},
            ],
        },
        "components": [
            {"component_id": "base", "name": "Base plate",
             "depends_on": [], "partforge_supported": False},
            {"component_id": "bracket", "name": "Mounting bracket",
             "depends_on": ["base"], "partforge_supported": True,
             "partforge_archetype": "hex_bolt"},
        ],
    }


class DesignInputGateTests(unittest.TestCase):
    def test_unapproved_design_input_is_rejected(self):
        request = base_request()
        request["design_input"]["approval_status"] = "DRAFT"
        with self.assertRaises(DesignWorkflowError) as caught:
            DesignWorkflowPlanner().plan(request)
        self.assertEqual(caught.exception.code, "DESIGN_INPUT_NOT_APPROVED")

    def test_empty_requirements_are_rejected(self):
        request = base_request()
        request["design_input"]["requirements"] = []
        with self.assertRaises(DesignWorkflowError):
            DesignWorkflowPlanner().plan(request)

    def test_requirement_without_stable_id_and_text_is_rejected(self):
        request = base_request()
        request["design_input"]["requirements"] = [{"text": "load"}]
        with self.assertRaises(DesignWorkflowError):
            DesignWorkflowPlanner().plan(request)

    def test_duplicate_requirement_ids_are_rejected(self):
        request = base_request()
        request["design_input"]["requirements"].append(
            {"id": "REQ-1", "text": "duplicate ID"}
        )
        with self.assertRaises(DesignWorkflowError):
            DesignWorkflowPlanner().plan(request)

    def test_duplicate_component_ids_are_rejected(self):
        request = base_request()
        request["components"].append(dict(request["components"][0]))
        with self.assertRaises(DesignWorkflowError):
            DesignWorkflowPlanner().plan(request)


class ComponentDependencyTests(unittest.TestCase):
    def test_component_cycle_is_rejected(self):
        request = base_request()
        request["components"][0]["depends_on"] = ["bracket"]
        with self.assertRaises(DesignWorkflowError) as caught:
            DesignWorkflowPlanner().plan(request)
        self.assertEqual(caught.exception.code, "DESIGN_DEPENDENCY_CYCLE")

    def test_missing_component_dependency_is_rejected(self):
        request = base_request()
        request["components"][0]["depends_on"] = ["missing"]
        with self.assertRaises(DesignWorkflowError) as caught:
            DesignWorkflowPlanner().plan(request)
        self.assertEqual(caught.exception.code, "DESIGN_DEPENDENCY_MISSING")

    def test_component_dependency_is_translated_to_task_dependency(self):
        result = DesignWorkflowPlanner().plan(base_request())
        tasks = {item["task_id"]: item for item in result["tasks"]}
        base_final = next(item["final_task_id"] for item in result["components"]
                          if item["component_id"] == "base")
        bracket_first = next(item for item in result["tasks"]
                             if item["component_id"] == "bracket" and item["sequence"] == 1)
        self.assertIn(base_final, bracket_first["depends_on"])


class DesignPlanCliTests(unittest.TestCase):
    def test_cli_generates_plan_without_solidworks_or_library_roots(self):
        request = base_request()
        with tempfile.TemporaryDirectory() as root:
            request_path = os.path.join(root, "design.json")
            database_path = os.path.join(root, "workbench.sqlite3")
            with open(request_path, "w", encoding="utf-8") as handle:
                json.dump(request, handle)
            script = os.path.join(SCRIPTS, "part_intelligence.py")
            result = subprocess.run(
                [sys.executable, script, "--db", database_path,
                 "design-plan", "--request-json", request_path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["plan_schema"], "swwb.design-workflow-plan.v1")
            self.assertEqual(payload["execution_state"], "PLAN_ONLY")


class RouteSelectionTests(unittest.TestCase):
    def test_partforge_route_requires_explicit_support_and_archetype(self):
        result = DesignWorkflowPlanner().plan(base_request())
        routes = {item["component_id"]: item["route"] for item in result["components"]}
        self.assertEqual(routes["base"], "FEATURE_GRAPH_AUTHORING_REQUIRED")
        self.assertEqual(routes["bracket"], "PARTFORGE_CANDIDATE")
        request = base_request()
        del request["components"][1]["partforge_archetype"]
        result = DesignWorkflowPlanner().plan(request)
        route = next(item["route"] for item in result["components"]
                     if item["component_id"] == "bracket")
        self.assertEqual(route, "FEATURE_GRAPH_AUTHORING_REQUIRED")

    def test_feature_graph_route_validates_graph_before_planning(self):
        request = base_request()
        request["components"][0]["feature_graph"] = {
            "schema_version": "1.0", "graph_id": "base-v1",
            "units": {"length": "mm", "angle": "rad"},
            "provenance": {"source": "approved design input"},
            "nodes": [{
                "id": "sketch", "operation": "sketch_profile",
                "parameters": {"width": {"value": 40, "unit": "mm"}},
                "depends_on": [], "references": [],
                "provenance": {"source": "REQ-2"},
            }],
        }
        result = DesignWorkflowPlanner().plan(request)
        route = next(item["route"] for item in result["components"]
                     if item["component_id"] == "base")
        self.assertEqual(route, "FEATURE_GRAPH_BUILD")
        component = next(item for item in result["components"]
                         if item["component_id"] == "base")
        self.assertEqual(component["feature_graph_plan"]["execution_state"], "PLAN_ONLY")
        self.assertEqual(component["feature_graph_plan"]["steps"][0]["node_id"], "sketch")

    def test_invalid_feature_graph_fails_closed(self):
        request = base_request()
        request["components"][0]["feature_graph"] = {"schema_version": "99"}
        with self.assertRaises(DesignWorkflowError) as caught:
            DesignWorkflowPlanner().plan(request)
        self.assertEqual(caught.exception.code, "DESIGN_FEATURE_GRAPH_INVALID")

    def test_verified_reuse_candidate_selects_copy_reuse_with_validation(self):
        request = base_request()
        reuse = {"base": {"candidates": [{
            "asset_id": "A-1", "asset_revision_id": "A-1-R2",
            "action": "COPY_AND_REUSE_AFTER_VALIDATION", "score": 0.95,
        }]}}
        result = DesignWorkflowPlanner().plan(request, reuse)
        component = next(item for item in result["components"]
                         if item["component_id"] == "base")
        self.assertEqual(component["route"], "COPY_REUSE")
        self.assertEqual(component["source_asset_revision_id"], "A-1-R2")
        kinds = [item["kind"] for item in result["tasks"]
                 if item["component_id"] == "base"]
        self.assertEqual(kinds, [
            "COPY_SOURCE_TO_PROJECT", "VALIDATE_INTERFACES_AND_GEOMETRY",
            "REGISTER_PROJECT_REFERENCE",
        ])

    def test_unverified_candidate_requires_review_before_adaptation(self):
        request = base_request()
        reuse = {"base": {"candidates": [{
            "asset_id": "A-2", "asset_revision_id": "A-2-R1",
            "action": "REVIEW_SOURCE_THEN_ADAPT", "score": 0.8,
        }]}}
        result = DesignWorkflowPlanner().plan(request, reuse)
        kinds = [item["kind"] for item in result["tasks"]
                 if item["component_id"] == "base"]
        self.assertEqual(kinds[0], "REVIEW_SOURCE_LICENSE_AND_ENGINEERING")
        self.assertEqual(kinds[1], "COPY_SOURCE_TO_PROJECT")
        self.assertIn("ENGINEERING_ACCEPTANCE_REVIEW", kinds)
        self.assertEqual(kinds[-1], "REGISTER_ASSET_UNVERIFIED")

    def test_plan_is_deterministic_and_never_auto_executes(self):
        planner = DesignWorkflowPlanner()
        first = planner.plan(base_request())
        second = planner.plan(base_request())
        self.assertEqual(first, second)
        self.assertEqual(first["execution_state"], "PLAN_ONLY")
        self.assertEqual(first["machine_validation_state"], "MACHINE_VALIDATION_PENDING")
        self.assertTrue(all(task["execution_state"] == "PLAN_ONLY"
                            for task in first["tasks"]))
        self.assertTrue(all(task["approval_required"] for task in first["tasks"]
                            if task["kind"] in ("EXECUTE_FEATURE_GRAPH",
                                                "ADAPT_FEATURES",
                                                "GENERATE_PARTFORGE_STEP")))

    def test_task_dependencies_only_reference_known_prior_tasks(self):
        result = DesignWorkflowPlanner().plan(base_request())
        task_ids = {item["task_id"] for item in result["tasks"]}
        for task in result["tasks"]:
            self.assertTrue(set(task["depends_on"]).issubset(task_ids))


if __name__ == "__main__":
    unittest.main()
