"""D3-G5 assembly quality engine tests; COM calls are mocked/offline."""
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

from swwb_core.assembly_quality import (
    AssemblyQualityError, classify_component_status, evaluate_quality_snapshot,
)
from swwb_core.design_workflow import DesignWorkflowPlanner
import assembly_quality_executor
import solidworks_worker


def snapshot(interferences=None, components=None, mate_errors=None):
    return {
        "interference_detection": "COMPLETED",
        "interferences": interferences or [],
        "components": components if components is not None else [
            {"name": "base-1", "fixed": True, "constraint_status_code": 3},
            {"name": "shaft-1", "fixed": False, "constraint_status_code": 3},
        ],
        "mate_errors": mate_errors or [],
    }


class AssemblyQualityClassificationTests(unittest.TestCase):
    def test_clean_fully_constrained_snapshot_passes(self):
        result = evaluate_quality_snapshot(snapshot())
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["summary"]["error_count"], 0)
        self.assertEqual(result["summary"]["warning_count"], 0)

    def test_geometric_interference_fails(self):
        result = evaluate_quality_snapshot(snapshot(interferences=[{
            "components": ["base-1", "shaft-1"], "volume_mm3": 12.5,
            "possible": False, "ignored": False,
        }]))
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["issues"][0]["code"], "GEOMETRIC_INTERFERENCE")
        self.assertEqual(result["issues"][0]["volume_mm3"], 12.5)

    def test_possible_interference_is_warning_not_confirmed_failure(self):
        result = evaluate_quality_snapshot(snapshot(interferences=[{
            "components": ["a", "b"], "volume_mm3": 0,
            "possible": True, "ignored": False,
        }]))
        self.assertEqual(result["status"], "WARN")
        self.assertEqual(result["issues"][0]["code"], "POSSIBLE_INTERFERENCE")

    def test_ignored_interference_is_excluded_from_gate(self):
        result = evaluate_quality_snapshot(snapshot(interferences=[{
            "components": ["a", "b"], "volume_mm3": 1,
            "possible": False, "ignored": True,
        }]))
        self.assertEqual(result["status"], "PASS")

    def test_underconstrained_component_is_warning_not_false_dof_count(self):
        result = evaluate_quality_snapshot(snapshot(components=[
            {"name": "slider", "constraint_status_code": 2},
        ]))
        self.assertEqual(result["status"], "WARN")
        self.assertEqual(result["components"][0]["constraint_status"], "UNDER_CONSTRAINED")
        self.assertTrue(any("exact numeric degree-of-freedom" in item
                            for item in result["limitations"]))

    def test_overconstrained_and_no_solution_are_failures(self):
        for code in (4, 5, 6):
            result = evaluate_quality_snapshot(snapshot(components=[
                {"name": "bad-component", "constraint_status_code": code},
            ]))
            self.assertEqual(result["status"], "FAIL")

    def test_mate_feature_error_is_failure(self):
        result = evaluate_quality_snapshot(snapshot(mate_errors=[{
            "name": "Concentric2", "type": "MateConcentric",
            "error_code": 5, "is_warning": False,
        }]))
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["issues"][0]["code"], "MATE_FEATURE_ERROR")

    def test_unknown_constraint_status_is_warning(self):
        self.assertEqual(classify_component_status(999), "UNRECOGNIZED_STATUS_999")
        result = evaluate_quality_snapshot(snapshot(components=[
            {"name": "unknown", "constraint_status_code": 999},
        ]))
        self.assertEqual(result["status"], "WARN")

    def test_incomplete_interference_run_fails_closed(self):
        value = snapshot()
        value["interference_detection"] = "FAILED"
        with self.assertRaises(AssemblyQualityError):
            evaluate_quality_snapshot(value)

    def test_nan_interference_volume_rejected(self):
        value = snapshot(interferences=[{
            "components": ["a", "b"], "volume_mm3": float("nan"),
            "possible": False, "ignored": False,
        }])
        with self.assertRaises(AssemblyQualityError):
            evaluate_quality_snapshot(value)


class NativeQualityCollectorTests(unittest.TestCase):
    def test_collector_sets_contact_policy_and_captures_native_data(self):
        class Component:
            Name2 = "base-1"
            IsFixed = True
            IsSuppressed = False
            def GetConstrainedStatus(self):
                return 3

        class Interference:
            Components = [SimpleNamespace(Name2="base-1"), SimpleNamespace(Name2="shaft-1")]
            Volume = 1e-9
            IsPossibleInterference = False
            Ignore = False
            IsFastener = False

        class Manager:
            TreatCoincidenceAsInterference = True
            TreatSubAssembliesAsComponents = True
            IncludeMultibodyPartInterferences = False
            IgnoreHiddenBodies = True
            ShowIgnoredInterferences = True
            UseTransform = True
            def GetInterferenceCount(self):
                return 1
            def GetInterferences(self):
                return [Interference()]

        class Assembly:
            InterferenceDetectionManager = Manager()

        class Document:
            FirstFeature = None

        with mock.patch.object(assembly_quality_executor.N, "components", return_value=[Component()]):
            result = assembly_quality_executor.collect_assembly_quality(
                SimpleNamespace(RevisionNumber=lambda: "32.0"),
                Document(), Assembly(),
            )
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["summary"]["interference_count"], 1)
        self.assertEqual(result["interferences"] if "interferences" in result else result["snapshot"]["interferences"][0]["volume_mm3"], 1.0)
        self.assertFalse(Assembly.InterferenceDetectionManager.TreatCoincidenceAsInterference)
        self.assertEqual(result["native"]["contact_policy"], "COINCIDENT_CONTACT_EXCLUDED")


class AssemblyQualityWorkerPreflightTests(unittest.TestCase):
    def _payload(self, root, assembly, report):
        return {
            "assembly_path": assembly, "report_path": report, "allowed_roots": [root],
            "approval": {"approved": True, "approval_ref": "approval://g5",
                         "reviewer": "engineer", "plan_fingerprint": "sha256:plan"},
            "workflow_context": {
                "run_id": "RUN-g5", "task_id": "assembly.03.quality",
                "attempt_id": "ATT-g5", "attempt_number": 1,
                "worker_id": "worker-g5", "input_fingerprint": "sha256:input",
            },
        }

    def test_missing_approval_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            assembly = os.path.join(root, "assembly.SLDASM")
            with open(assembly, "wb") as handle:
                handle.write(b"assembly")
            payload = self._payload(root, assembly, os.path.join(root, "review", "quality.json"))
            payload.pop("approval")
            with self.assertRaises(ValueError):
                solidworks_worker._validate_assembly_quality_payload(payload)

    def test_quality_report_cannot_overwrite_existing_report(self):
        with tempfile.TemporaryDirectory() as root:
            assembly = os.path.join(root, "assembly.SLDASM")
            with open(assembly, "wb") as handle:
                handle.write(b"assembly")
            report_dir = os.path.join(root, "review")
            os.makedirs(report_dir)
            report = os.path.join(report_dir, "quality.json")
            with open(report, "w") as handle:
                handle.write("{}")
            with self.assertRaises(ValueError):
                solidworks_worker._validate_assembly_quality_payload(
                    self._payload(root, assembly, report)
                )


class G5WorkflowPlanningTests(unittest.TestCase):
    def test_quality_task_follows_build_and_uses_deterministic_report_path(self):
        with tempfile.TemporaryDirectory() as root:
            recipe_path = os.path.join(root, "assembly_recipe.json")
            output_path = os.path.join(root, "run-01", "assembly.SLDASM")
            request = {
                "design_id": "g5-assembly",
                "design_input": {
                    "approval_status": "APPROVED",
                    "requirements": [{"id": "R1", "text": "Build and inspect assembly"}],
                },
                "components": [
                    {"component_id": "base", "name": "Base", "depends_on": []},
                ],
                "assembly_execution": {
                    "recipe_path": recipe_path, "output_path": output_path,
                    "allowed_roots": [root],
                },
            }
            plan = DesignWorkflowPlanner().plan(request)
            tasks = {item["task_id"]: item for item in plan["tasks"]}
            assembly = plan["assembly"]
            build = tasks[assembly["build_task_id"]]
            quality = tasks[assembly["quality_task_id"]]
            self.assertEqual(quality["kind"], "VALIDATE_ASSEMBLY_QUALITY")
            self.assertEqual(quality["depends_on"], [build["task_id"]])
            self.assertTrue(quality["approval_required"])
            self.assertEqual(quality["worker_request"]["operation"], "validate_assembly_quality")
            self.assertEqual(
                quality["worker_request"]["payload"]["report_path"],
                os.path.join(root, "run-01", "review", "assembly_quality.json"),
            )
            self.assertEqual(plan["execution_state"], "PLAN_ONLY")


if __name__ == "__main__":
    unittest.main()
