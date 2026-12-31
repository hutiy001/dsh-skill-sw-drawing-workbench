"""D3-D6 worker protocol, CLI compatibility and source-baseline security tests."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.worker_protocol import (
    WorkerProtocolError, create_worker_request, validate_worker_response,
)
from swwb_core.feature_edit_pipeline import FeatureEditPlanError, FeatureEditPlanner
from swwb_core.native_step_export import NativeStepExportError, NativeStepExportService


class WorkerProtocolTests(unittest.TestCase):
    def test_request_is_versioned_and_bounded(self):
        request = create_worker_request("FEATURE_EDIT", {"feature_id": "boss-1"})
        self.assertEqual(request["protocol_version"], "1.0")
        self.assertEqual(request["message_type"], "REQUEST")

    def test_timeout_outside_policy_rejected(self):
        with self.assertRaises(WorkerProtocolError):
            create_worker_request("FEATURE_EDIT", {}, timeout_ms=900000)

    def test_response_must_match_request_id(self):
        request = create_worker_request("STEP_EXPORT", {}, request_id="req-1")
        response = {
            "protocol_version": "1.0", "message_type": "RESPONSE",
            "request_id": "wrong", "status": "SUCCEEDED", "result": {},
        }
        with self.assertRaises(WorkerProtocolError):
            validate_worker_response(response, request["request_id"])

    def test_failed_response_requires_structured_error(self):
        response = {
            "protocol_version": "1.0", "message_type": "RESPONSE",
            "request_id": "req-1", "status": "FAILED", "result": {},
        }
        with self.assertRaises(WorkerProtocolError):
            validate_worker_response(response, "req-1")

    def test_valid_response_stays_machine_pending(self):
        response = {
            "protocol_version": "1.0", "message_type": "RESPONSE",
            "request_id": "req-1", "status": "SUCCEEDED",
            "result": {"output_file": "part.sldprt"},
        }
        result = validate_worker_response(response, "req-1")
        self.assertEqual(result["execution_state"], "WORKER_RESPONSE_VALIDATED")
        self.assertEqual(result["machine_validation_state"], "MACHINE_VALIDATION_PENDING")

    def test_non_finite_json_rejected(self):
        with self.assertRaises(WorkerProtocolError):
            create_worker_request("FEATURE_EDIT", {"depth": float("nan")})


class SourceBaselineSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.source = os.path.join(self.root, "source.sldprt")
        with open(self.source, "wb") as handle:
            handle.write(b"baseline")
        self.digest = "sha256:" + hashlib.sha256(b"baseline").hexdigest()
        self.edit_request = {
            "source_revision_id": "R1", "source_file_id": "F1",
            "source_path": self.source, "source_hash": self.digest,
            "configuration": "Default", "strategy": "PARAMETER_UPDATE",
            "feature_node_id": "boss-main", "output_dir": self.root,
            "output_name": "derived.sldprt", "expected_dependencies": ["sketch-main"],
            "change": {"parameter": "depth", "expected_current": 8,
                       "target": 10, "unit": "mm", "min": 5, "max": 12},
        }
        self.step_request = {
            "source_revision_id": "R1", "source_file_id": "F1",
            "source_path": self.source, "source_hash": self.digest,
            "configuration": "Default", "output_dir": self.root,
            "output_name": "out.step", "units": "mm",
            "export_options": {"schema": "AP214"},
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_edit_plan_rejects_changed_source_hash(self):
        self.edit_request["source_hash"] = "sha256:stale"
        with self.assertRaises(FeatureEditPlanError) as caught:
            FeatureEditPlanner().plan(self.edit_request, [self.root])
        self.assertEqual(caught.exception.code, "FEATURE_EDIT_SOURCE_HASH_MISMATCH")

    def test_step_plan_rejects_changed_source_hash(self):
        self.step_request["source_hash"] = "sha256:stale"
        with self.assertRaises(NativeStepExportError) as caught:
            NativeStepExportService().plan(self.step_request, [self.root])
        self.assertEqual(caught.exception.code, "STEP_EXPORT_SOURCE_HASH_MISMATCH")

    def test_source_outside_registered_roots_rejected(self):
        with self.assertRaises(FeatureEditPlanError):
            FeatureEditPlanner().plan(self.edit_request, [])

    def test_path_traversal_output_name_rejected(self):
        self.edit_request["output_name"] = ".."
        with self.assertRaises(FeatureEditPlanError):
            FeatureEditPlanner().plan(self.edit_request, [self.root])

    def test_baseline_outside_approved_range_rejected(self):
        self.edit_request["change"]["expected_current"] = 99
        with self.assertRaises(FeatureEditPlanError):
            FeatureEditPlanner().plan(self.edit_request, [self.root])

    def test_step_path_traversal_output_name_rejected(self):
        self.step_request["output_name"] = "../escape.step"
        with self.assertRaises(NativeStepExportError):
            NativeStepExportService().plan(self.step_request, [self.root])


class CliCompatibilityTests(unittest.TestCase):
    def test_existing_catalog_command_remains_available(self):
        script = os.path.join(SCRIPTS, "part_intelligence.py")
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                [sys.executable, script, "catalog"],
                stdout=output, stderr=subprocess.PIPE, timeout=30,
            )
            output.seek(0)
            stdout_text = output.read().decode("utf-8")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIsInstance(json.loads(stdout_text), (dict, list))


if __name__ == "__main__":
    unittest.main()
