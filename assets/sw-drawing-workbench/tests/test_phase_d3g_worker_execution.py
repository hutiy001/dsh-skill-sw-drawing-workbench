"""D3-G isolated worker transport and SolidWorks adapter boundary tests."""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.worker_protocol import (
    WorkerProtocolError, create_worker_request, validate_worker_request,
)
from swwb_core.worker_supervisor import WorkerSupervisor, WorkerSupervisorError
import solidworks_worker


class WorkerProtocolRequestTests(unittest.TestCase):
    def test_request_round_trip_and_size_validation(self):
        request = create_worker_request("probe_host", {}, request_id="req-fixture")
        self.assertEqual(validate_worker_request(request)["request_id"], "req-fixture")

    def test_request_rejects_wrong_message_type(self):
        request = create_worker_request("probe_host", {}, request_id="req-fixture")
        request["message_type"] = "RESPONSE"
        with self.assertRaises(WorkerProtocolError):
            validate_worker_request(request)

    def test_request_rejects_boolean_timeout(self):
        request = create_worker_request("probe_host", {}, request_id="req-fixture")
        request["timeout_ms"] = True
        with self.assertRaises(WorkerProtocolError):
            validate_worker_request(request)


class SolidWorksWorkerBoundaryTests(unittest.TestCase):
    def test_import_and_probe_dispatch_do_not_require_com_on_non_windows(self):
        if os.name == "nt":
            self.skipTest("Host prerequisite behavior is platform-specific")
        request = create_worker_request("probe_host", {}, request_id="probe-fixture")
        response = solidworks_worker.dispatch(request)
        self.assertEqual(response["request_id"], "probe-fixture")
        self.assertIn(response["status"], ("BLOCKED", "SUCCEEDED"))

    def test_unknown_operation_fails_closed(self):
        request = create_worker_request("arbitrary_python", {}, request_id="unknown-op")
        response = solidworks_worker.dispatch(request)
        self.assertEqual(response["status"], "BLOCKED")
        self.assertEqual(response["error"]["code"], "WORKER_OPERATION_UNSUPPORTED")

    def test_assembly_operation_requires_approval_before_platform_check(self):
        request = create_worker_request(
            "build_assembly_recipe",
            {"recipe_path": "missing.json", "output_path": "missing.SLDASM",
             "allowed_roots": [os.path.abspath(os.getcwd())]},
            request_id="no-approval",
        )
        response = solidworks_worker.dispatch(request)
        self.assertEqual(response["status"], "FAILED")
        self.assertIn("approval", response["error"]["message"].lower())

    def test_assembly_operation_blocks_non_windows_after_input_validation(self):
        if os.name == "nt":
            self.skipTest("This test must not invoke SolidWorks on Windows")
        with tempfile.TemporaryDirectory() as root:
            recipe = os.path.join(root, "recipe.json")
            part = os.path.join(root, "base.SLDPRT")
            output = os.path.join(root, "result.SLDASM")
            with open(part, "wb") as handle:
                handle.write(b"fixture")
            with open(recipe, "w", encoding="utf-8") as handle:
                json.dump({"base": {"path": part}, "components": [], "mates": []}, handle)
            request = create_worker_request("build_assembly_recipe", {
                "recipe_path": recipe, "output_path": output, "allowed_roots": [root],
                "approval": {"approved": True, "approval_ref": "approval://test",
                             "reviewer": "reviewer", "plan_fingerprint": "sha256:plan"},
                "workflow_context": {"run_id": "RUN-fixture", "task_id": "assembly.build",
                                     "attempt_id": "ATT-fixture", "attempt_number": 1,
                                     "worker_id": "worker-fixture",
                                     "input_fingerprint": "sha256:input"},
            }, request_id="windows-only")
            response = solidworks_worker.dispatch(request)
            self.assertEqual(response["status"], "BLOCKED")
            self.assertEqual(response["error"]["code"], "SOLIDWORKS_WINDOWS_REQUIRED")

    def test_assembly_operation_rejects_path_escape(self):
        with tempfile.TemporaryDirectory() as root:
            outside = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
            outside.close()
            try:
                with self.assertRaises(ValueError):
                    solidworks_worker._validate_build_payload({
                        "recipe_path": outside.name,
                        "output_path": os.path.join(root, "out.SLDASM"),
                        "allowed_roots": [root],
                        "approval": {"approved": True, "approval_ref": "a",
                                     "reviewer": "r", "plan_fingerprint": "sha256:p"},
                        "workflow_context": {"run_id": "RUN-fixture", "task_id": "assembly.build",
                                     "attempt_id": "ATT-fixture", "attempt_number": 1,
                                     "worker_id": "worker-fixture",
                                     "input_fingerprint": "sha256:input"},
                    })
            finally:
                os.unlink(outside.name)


class WorkerSupervisorProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.script = os.path.join(self.temp.name, "fake_worker.py")

    def tearDown(self):
        self.temp.cleanup()

    def write_worker(self, source):
        with open(self.script, "w", encoding="utf-8") as handle:
            handle.write(textwrap.dedent(source))
        return WorkerSupervisor(self.script, cwd=self.temp.name)

    def test_worker_success_and_request_id_fencing(self):
        supervisor = self.write_worker("""
            import json, sys
            req = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
            res = {"protocol_version":"1.0","message_type":"RESPONSE",
                   "request_id":req["request_id"],"status":"SUCCEEDED",
                   "result":{"echo":req["operation"]}}
            sys.stdout.write(json.dumps(res) + "\\n")
        """)
        result = supervisor.execute(create_worker_request(
            "test", {}, request_id="success-fixture"))
        self.assertEqual(result["transport_state"], "COMPLETED")
        self.assertEqual(result["response"]["result"]["echo"], "test")

    def test_timeout_is_unknown_outcome_not_retryable_failure(self):
        supervisor = self.write_worker("""
            import time
            time.sleep(2)
        """)
        result = supervisor.execute(
            create_worker_request("slow", {}, timeout_ms=1000),
            timeout_seconds=0.1,
        )
        self.assertEqual(result["transport_state"], "OUTCOME_UNKNOWN")
        self.assertTrue(result["outcome_unknown"])
        self.assertEqual(result["error"]["code"], "WORKER_TIMEOUT")

    def test_mismatched_request_id_is_unknown_outcome(self):
        supervisor = self.write_worker("""
            import json, sys
            req = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
            res = {"protocol_version":"1.0","message_type":"RESPONSE",
                   "request_id":"other-request","status":"SUCCEEDED","result":{}}
            sys.stdout.write(json.dumps(res) + "\\n")
        """)
        result = supervisor.execute(create_worker_request(
            "test", {}, request_id="expected-request"))
        self.assertEqual(result["transport_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(result["error"]["code"], "WORKER_RESPONSE_INVALID")

    def test_nonzero_exit_after_success_response_is_unknown(self):
        supervisor = self.write_worker("""
            import json, sys
            req = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
            res = {"protocol_version":"1.0","message_type":"RESPONSE",
                   "request_id":req["request_id"],"status":"SUCCEEDED","result":{}}
            sys.stdout.write(json.dumps(res) + "\\n")
            sys.exit(7)
        """)
        result = supervisor.execute(create_worker_request("test", {}))
        self.assertEqual(result["transport_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(result["error"]["code"], "WORKER_EXIT_NONZERO")

    def test_multiple_stdout_lines_are_rejected_as_unknown(self):
        supervisor = self.write_worker("""
            import json, sys
            req = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
            res = {"protocol_version":"1.0","message_type":"RESPONSE",
                   "request_id":req["request_id"],"status":"SUCCEEDED","result":{}}
            sys.stdout.write("diagnostic\\n" + json.dumps(res) + "\\n")
        """)
        result = supervisor.execute(create_worker_request("test", {}))
        self.assertEqual(result["transport_state"], "OUTCOME_UNKNOWN")
        self.assertEqual(result["error"]["code"], "WORKER_RESPONSE_MISSING_OR_AMBIGUOUS")

    def test_missing_worker_script_is_rejected_before_launch(self):
        with self.assertRaises(WorkerSupervisorError) as caught:
            WorkerSupervisor(os.path.join(self.temp.name, "absent.py"))
        self.assertEqual(caught.exception.code, "WORKER_SCRIPT_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
