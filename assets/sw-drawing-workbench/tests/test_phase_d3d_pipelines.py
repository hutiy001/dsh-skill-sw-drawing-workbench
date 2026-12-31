"""Offline tests for D3-D feature edit and STEP export planning."""
import hashlib
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.feature_edit_pipeline import FeatureEditPlanError, FeatureEditPlanner
from swwb_core.native_step_export import NativeStepExportError, NativeStepExportService


class FeatureEditPlanningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.source = os.path.join(self.root, "source.sldprt")
        with open(self.source, "wb") as handle:
            handle.write(b"fixture")
        self.request = {
            "source_revision_id": "R1", "source_file_id": "F1",
            "source_path": self.source, "source_hash": "sha256:" + hashlib.sha256(b"fixture").hexdigest(),
            "configuration": "Default", "strategy": "PARAMETER_UPDATE",
            "feature_node_id": "boss-main", "output_dir": self.root,
            "output_name": "derived.sldprt", "expected_dependencies": ["sketch-main"],
            "change": {"parameter": "depth", "expected_current": 8,
                       "target": 10, "unit": "mm", "min": 5, "max": 12},
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_plan_is_offline_and_machine_validation_pending(self):
        result = FeatureEditPlanner().plan(self.request, [self.root])
        self.assertEqual(result["execution_state"], "PLAN_ONLY")
        self.assertEqual(result["machine_validation_state"], "MACHINE_VALIDATION_PENDING")
        self.assertFalse(result["overwrite"])

    def test_out_of_range_target_rejected(self):
        self.request["change"]["target"] = 99
        with self.assertRaises(FeatureEditPlanError):
            FeatureEditPlanner().plan(self.request, [self.root])

    def test_unregistered_output_root_rejected(self):
        with self.assertRaises(FeatureEditPlanError):
            FeatureEditPlanner().plan(self.request, [])

    def test_existing_output_never_overwritten(self):
        with open(os.path.join(self.root, "derived.sldprt"), "wb") as handle:
            handle.write(b"existing")
        with self.assertRaises(FeatureEditPlanError):
            FeatureEditPlanner().plan(self.request, [self.root])


class StepExportPlanningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.source = os.path.join(self.root, "source.sldprt")
        with open(self.source, "wb") as handle:
            handle.write(b"fixture")
        self.request = {
            "source_revision_id": "R1", "source_file_id": "F1",
            "source_path": self.source, "source_hash": "sha256:" + hashlib.sha256(b"fixture").hexdigest(),
            "configuration": "Default", "output_dir": self.root,
            "output_name": "part.step", "units": "mm",
            "export_options": {"schema": "AP214"},
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_plan_is_machine_pending(self):
        result = NativeStepExportService().plan(self.request, [self.root])
        self.assertEqual(result["execution_state"], "PLAN_ONLY")
        self.assertEqual(result["machine_validation_state"], "MACHINE_VALIDATION_PENDING")

    def test_non_mm_units_rejected(self):
        self.request["units"] = "inch"
        with self.assertRaises(NativeStepExportError):
            NativeStepExportService().plan(self.request, [self.root])

    def test_step_signature_and_hash_are_checked(self):
        output = os.path.join(self.root, "generated.step")
        with open(output, "wb") as handle:
            handle.write(b"ISO-10303-21;\nDATA;\nENDSEC;\n")
        result = NativeStepExportService().validate_worker_output(
            output, "sha256:source", {"status": "STEP_EXPORTED"})
        self.assertTrue(result["output_hash"].startswith("sha256:"))
        self.assertEqual(result["verification_state"],
                         "EXPORT_INTEGRITY_CHECKED_NOT_ENGINEERING_VERIFIED")

    def test_missing_signature_rejected(self):
        output = os.path.join(self.root, "bad.step")
        with open(output, "wb") as handle:
            handle.write(b"not a step file")
        with self.assertRaises(NativeStepExportError):
            NativeStepExportService().validate_worker_output(
                output, "sha256:source", {"status": "STEP_EXPORTED"})


if __name__ == "__main__":
    unittest.main()
