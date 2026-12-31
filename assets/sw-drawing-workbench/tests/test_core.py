"""Unit tests for the V2 foundation; standard library only."""

import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.errors import ErrorCategory, WorkbenchError
from swwb_core.error_codes import ErrorCode, is_known_error_code
from swwb_core.legacy import LegacyScriptAdapter
from swwb_core.protocol import (
    ExecutionStatus, ModuleContext, ModuleResult, WorkbenchModule, stable_fingerprint
)
from swwb_core.runtime_config import RuntimeConfig
from swwb_core.schema_registry import SchemaRegistry


class EchoModule(WorkbenchModule):
    module_id = "test.echo"

    def execute(self, context):
        return {"output_artifacts": ["artifact-1"], "evidence_ids": ["evidence-1"]}


class BrokenModule(WorkbenchModule):
    module_id = "test.broken"

    def execute(self, context):
        raise WorkbenchError("DEPENDENCY_MISSING", "test dependency missing",
                             category=ErrorCategory.DEPENDENCY, retryable=True)


class CoreTests(unittest.TestCase):
    def context(self):
        return ModuleContext(
            project_id="P1", revision_id="R1", run_id="RUN1",
            stage_id="P8", workspace_root="."
        )

    def test_context_validation(self):
        context = self.context()
        self.assertIs(context.validate(), context)
        with self.assertRaises(WorkbenchError):
            ModuleContext("", "R1", "RUN1", "P8", ".").validate()

    def test_module_success_is_not_gate_pass(self):
        result = EchoModule().run(self.context())
        self.assertEqual(result.status, ExecutionStatus.SUCCEEDED)
        self.assertEqual(result.output_artifacts, ["artifact-1"])
        self.assertEqual(result.evidence_ids, ["evidence-1"])
        self.assertNotIn("gate_status", result.to_dict())

    def test_module_error_is_structured(self):
        result = BrokenModule().run(self.context())
        self.assertEqual(result.status, ExecutionStatus.FAILED)
        self.assertEqual(result.errors[0]["code"], "DEPENDENCY_MISSING")
        self.assertTrue(result.errors[0]["retryable"])

    def test_central_error_code_catalogue(self):
        self.assertTrue(is_known_error_code(ErrorCode.INPUT_INVALID))
        self.assertTrue(is_known_error_code("LEGACY_SCRIPT_NOT_ALLOWED"))
        self.assertFalse(is_known_error_code("MADE_UP_CODE"))

    def test_stable_fingerprint_order_independent(self):
        self.assertEqual(stable_fingerprint({"a": 1, "b": 2}),
                         stable_fingerprint({"b": 2, "a": 1}))

    def test_runtime_config_env_and_version_guard(self):
        config = RuntimeConfig.from_environment(environ={"DSH_SW_PYTHON": "py"})
        self.assertEqual(config.python_executable, "py")
        with self.assertRaises(WorkbenchError):
            RuntimeConfig(solidworks_version="2023").validate()

    def test_schema_registry_validates_and_rejects_unknown(self):
        registry = SchemaRegistry()
        registry.register("simple", {
            "type": "object",
            "required": ["name"],
            "additionalProperties": False,
            "properties": {"name": {"type": "string", "minLength": 1}}
        })
        self.assertTrue(registry.validate("simple", {"name": "part"}))
        with self.assertRaises(WorkbenchError):
            registry.validate("simple", {"name": "part", "extra": True})

    def test_context_schema_file_loads(self):
        schema_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "schemas"))
        registry = SchemaRegistry(schema_root)
        schema_id = registry.load("context.v1.json")
        self.assertEqual(schema_id, "swwb.context.v1")
        self.assertTrue(registry.validate(schema_id, self.context().to_dict()))

    def test_schema_registry_rejects_path_escape(self):
        with tempfile.TemporaryDirectory() as root:
            registry = SchemaRegistry(root)
            with self.assertRaises(WorkbenchError):
                registry.load("../outside.json")

    def test_legacy_adapter_preserves_exit_code_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as root:
            scripts = os.path.join(root, "scripts")
            os.makedirs(scripts)
            script = os.path.join(scripts, "exit7.py")
            with open(script, "w", encoding="utf-8") as handle:
                handle.write("import sys\nsys.exit(7)\n")
            adapter = LegacyScriptAdapter(scripts)
            result = adapter.run("exit7.py", cwd=root)
            self.assertEqual(result.returncode, 7)
            with self.assertRaises(WorkbenchError):
                adapter.resolve_script("../outside.py")

    def test_module_result_schema(self):
        payload = ModuleResult(
            module_id="m", run_id="r", status=ExecutionStatus.SUCCEEDED
        ).to_dict()
        self.assertEqual(payload["status"], "SUCCEEDED")
        self.assertEqual(payload["duration_ms"], 0)


if __name__ == "__main__":
    unittest.main()
