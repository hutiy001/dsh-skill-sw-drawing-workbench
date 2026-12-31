"""D3-G4 assembly recipe and workflow planning tests; never invokes SolidWorks."""
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.assembly_validation import AssemblyRecipeError, validate_assembly_recipe
from swwb_core.design_workflow import DesignWorkflowError, DesignWorkflowPlanner
import build_assembly
import solidworks_worker


def recipe(root):
    base = os.path.join(root, "base.SLDPRT")
    shaft = os.path.join(root, "shaft.SLDPRT")
    for path in (base, shaft):
        with open(path, "wb") as handle:
            handle.write(b"fixture")
    return {
        "base": {"path": base},
        "components": [{"name": "shaft-1", "path": shaft,
                        "origin": [0, 0, 0], "rotation": [0, 0, 0]}],
        "mates": [{
            "label": "shaft-to-base", "type": "concentric", "align": "closest",
            "entities": [
                {"component": "base", "entity": "CYLZ:5@0,0,10"},
                {"component": "shaft-1", "entity": "CYLZ:5@0,0,0"},
            ],
        }],
    }


def design_request(root):
    return {
        "design_id": "assembly-g4",
        "design_input": {
            "approval_status": "APPROVED",
            "requirements": [{"id": "REQ-1", "text": "Assemble the approved components"}],
        },
        "components": [
            {"component_id": "base", "name": "Base", "depends_on": []},
            {"component_id": "shaft", "name": "Shaft", "depends_on": ["base"]},
        ],
        "assembly_execution": {
            "recipe_path": os.path.join(root, "recipe.json"),
            "output_path": os.path.join(root, "run-001", "assembly.SLDASM"),
            "allowed_roots": [root],
        },
    }


class AssemblyRecipeValidationTests(unittest.TestCase):
    def test_valid_recipe_normalizes_component_and_mate_contract(self):
        with tempfile.TemporaryDirectory() as root:
            result = validate_assembly_recipe(recipe(root), [root], require_files=True)
            self.assertEqual(result["component_count"], 2)
            self.assertEqual(result["mates_count"], 1)
            self.assertIn("exactly_one_fixed_base", result["native_validation_scope"])

    def test_unsupported_native_mate_type_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["mates"][0]["type"] = "tangent"
            with self.assertRaises(AssemblyRecipeError) as caught:
                validate_assembly_recipe(value, [root], require_files=True)
            self.assertEqual(caught.exception.code, "ASSEMBLY_MATE_TYPE_UNSUPPORTED")

    def test_unknown_component_reference_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["mates"][0]["entities"][1]["component"] = "missing"
            with self.assertRaises(AssemblyRecipeError) as caught:
                validate_assembly_recipe(value, [root], require_files=True)
            self.assertEqual(caught.exception.code, "ASSEMBLY_MATE_COMPONENT_UNKNOWN")

    def test_mate_cannot_reference_same_component_twice(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["mates"][0]["entities"][1]["component"] = "base"
            with self.assertRaises(AssemblyRecipeError) as caught:
                validate_assembly_recipe(value, [root], require_files=True)
            self.assertEqual(caught.exception.code, "ASSEMBLY_MATE_SELF_REFERENCE")

    def test_duplicate_component_labels_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["components"][0]["name"] = "base"
            with self.assertRaises(AssemblyRecipeError) as caught:
                validate_assembly_recipe(value, [root], require_files=True)
            self.assertEqual(caught.exception.code, "ASSEMBLY_COMPONENT_LABEL_DUPLICATE")

    def test_malformed_entity_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["mates"][0]["entities"][0]["entity"] = "CYLZ:bad@0,0,0"
            with self.assertRaises(AssemblyRecipeError):
                validate_assembly_recipe(value, [root], require_files=True)

    def test_part_path_escape_rejected(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            value = recipe(root)
            outside_part = os.path.join(outside, "outside.SLDPRT")
            with open(outside_part, "wb") as handle:
                handle.write(b"fixture")
            value["components"][0]["path"] = outside_part
            with self.assertRaises(AssemblyRecipeError) as caught:
                validate_assembly_recipe(value, [root], require_files=True)
            self.assertEqual(caught.exception.code, "ASSEMBLY_PATH_OUTSIDE_ALLOWED_ROOTS")

    def test_recipe_cannot_disable_fixed_base(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["freeze_during_mates"] = False
            with self.assertRaises(AssemblyRecipeError) as caught:
                validate_assembly_recipe(value, [root], require_files=True)
            self.assertEqual(caught.exception.code, "ASSEMBLY_BASE_MUST_BE_FIXED")

    def test_distance_mate_accepts_nonnegative_value_only(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["mates"][0]["type"] = "distance"
            value["mates"][0]["value"] = 12.5
            self.assertEqual(validate_assembly_recipe(value, [root], True)["mates_count"], 1)
            value["mates"][0]["value"] = -1
            with self.assertRaises(AssemblyRecipeError):
                validate_assembly_recipe(value, [root], True)


class AssemblyWorkerPreflightTests(unittest.TestCase):
    def _payload(self, root, recipe_path, output_path):
        return {
            "recipe_path": recipe_path, "output_path": output_path,
            "allowed_roots": [root],
            "approval": {"approved": True, "approval_ref": "approval://g4",
                         "reviewer": "engineer", "plan_fingerprint": "sha256:plan"},
            "workflow_context": {
                "run_id": "RUN-g4", "task_id": "assembly.02.build",
                "attempt_id": "ATT-g4", "attempt_number": 1,
                "worker_id": "worker-g4", "input_fingerprint": "sha256:input",
            },
        }

    def test_unsupported_mate_is_rejected_before_com_start(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            value["mates"][0]["type"] = "tangent"
            recipe_path = os.path.join(root, "recipe.json")
            with open(recipe_path, "w", encoding="utf-8") as handle:
                json.dump(value, handle)
            output = os.path.join(root, "run-001", "assembly.SLDASM")
            os.makedirs(os.path.dirname(output))
            with self.assertRaises(AssemblyRecipeError) as caught:
                solidworks_worker._validate_build_payload(
                    self._payload(root, recipe_path, output)
                )
            self.assertEqual(caught.exception.code, "ASSEMBLY_MATE_TYPE_UNSUPPORTED")

    def test_reserved_evidence_collision_rejected_before_com_start(self):
        with tempfile.TemporaryDirectory() as root:
            value = recipe(root)
            recipe_path = os.path.join(root, "recipe.json")
            with open(recipe_path, "w", encoding="utf-8") as handle:
                json.dump(value, handle)
            run_dir = os.path.join(root, "run-001")
            os.makedirs(os.path.join(run_dir, "review"))
            with open(os.path.join(run_dir, "review", "native_build.json"), "w") as handle:
                handle.write("{}")
            output = os.path.join(run_dir, "assembly.SLDASM")
            with self.assertRaises(ValueError) as caught:
                solidworks_worker._validate_build_payload(
                    self._payload(root, recipe_path, output)
                )
            self.assertIn("reserved prior artifacts", str(caught.exception))


class SavedAssemblyVerificationTests(unittest.TestCase):
    def _verify(self, fixed_name):
        class Component:
            def __init__(self, name, fixed):
                self.Name2 = name
                self.IsFixed = fixed

        class Document:
            def GetType(self):
                return 2
            def QueryInterface(self, interface):
                return self

        class SolidWorks:
            def __init__(self):
                self.doc = Document()
                self.opened = []
            def OpenDoc6(self, path, doc_type, options, config, errors, warnings):
                self.opened.append(path)
            @property
            def IActiveDoc2(self):
                return self.doc
            def CloseDoc(self, title):
                pass

        components = [
            Component("base-1", fixed_name == "base"),
            Component("shaft-1", fixed_name == "shaft"),
        ]
        sw = SolidWorks()
        with tempfile.TemporaryDirectory() as root:
            target = os.path.join(root, "assembly.SLDASM")
            with open(target, "wb") as handle:
                handle.write(b"fake assembly bytes")
            with mock.patch.object(build_assembly.N, "load_typelib",
                                   return_value=SimpleNamespace(IAssemblyDoc=object())), \
                 mock.patch.object(build_assembly.N, "components", return_value=components), \
                 mock.patch.object(build_assembly.N, "doc_title", return_value="verify-copy"), \
                 mock.patch.object(build_assembly, "count_mates", return_value=1):
                return build_assembly.verify_saved(
                    sw, target, 2, 1, lambda _message: None, "base"
                )

    def test_saved_reopen_requires_base_not_merely_any_component_fixed(self):
        self.assertTrue(self._verify("base"))
        self.assertFalse(self._verify("shaft"))
        self.assertFalse(self._verify("none"))


class AssemblyWorkflowPlanningTests(unittest.TestCase):
    def test_assembly_tasks_depend_on_every_component_final_task(self):
        with tempfile.TemporaryDirectory() as root:
            plan = DesignWorkflowPlanner().plan(design_request(root))
            tasks = {task["task_id"]: task for task in plan["tasks"]}
            assembly = plan["assembly"]
            build = tasks[assembly["build_task_id"]]
            review = tasks[assembly["review_task_id"]]
            final_ids = {item["final_task_id"] for item in plan["components"]}
            self.assertEqual(set(review["depends_on"]), final_ids)
            self.assertEqual(build["depends_on"], [review["task_id"]])
            self.assertEqual(build["worker_request"]["operation"], "build_assembly_recipe")
            self.assertEqual(plan["execution_state"], "PLAN_ONLY")
            self.assertEqual(build["state"], "BLOCKED_PENDING_APPROVAL")

    def test_invalid_recipe_or_output_extension_rejected_at_planning(self):
        with tempfile.TemporaryDirectory() as root:
            request = design_request(root)
            request["assembly_execution"]["output_path"] = os.path.join(root, "bad.step")
            with self.assertRaises(DesignWorkflowError) as caught:
                DesignWorkflowPlanner().plan(request)
            self.assertEqual(caught.exception.code, "DESIGN_ASSEMBLY_OUTPUT_EXTENSION_INVALID")

    def test_assembly_plan_is_deterministic(self):
        with tempfile.TemporaryDirectory() as root:
            request = design_request(root)
            planner = DesignWorkflowPlanner()
            self.assertEqual(planner.plan(request), planner.plan(request))


if __name__ == "__main__":
    unittest.main()
