"""D3-C tests for dimension safety, source gating and output isolation."""
import hashlib
import importlib.util
import os
import sys
import tempfile
import types
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.native_part_pipeline import (
    NativePartDerivationService, validate_dimension_changes,
)
from swwb_core.errors import WorkbenchError


class _Connection(object):
    def __init__(self, row):
        self.row = row

    def execute(self, sql, params):
        class Cursor(object):
            def __init__(self, row):
                self.row = row

            def fetchone(self):
                return self.row
        return Cursor(self.row)


class _Store(object):
    def __init__(self, root, file_row, lifecycle="VERIFIED"):
        self.file_row = file_row
        self.lifecycle = lifecycle
        self.connection = _Connection(file_row)

    def get_row(self, table, key, value):
        if table == "asset_revisions":
            return {"asset_revision_id": value, "asset_id": "ASSET-001", "status": "ACTIVE"}
        if table == "assets":
            return {"asset_id": "ASSET-001", "name": "Bracket",
                    "category": "Bracket", "current_revision_id": "ASSET-001-R001",
                    "lifecycle_status": self.lifecycle}
        return None


class _Library(object):
    def __init__(self, root, store):
        self.allowed_roots = [os.path.realpath(root)]
        self.store = store

    def _resolve_allowed_file(self, path):
        path = os.path.realpath(path)
        if os.path.commonpath(self.allowed_roots + [path]) != self.allowed_roots[0]:
            raise WorkbenchError("ASSET_PATH_FORBIDDEN", "outside root")
        if not os.path.isfile(path):
            raise WorkbenchError("ASSET_FILE_MISSING", "missing")
        return path


class DimensionValidationTests(unittest.TestCase):
    def valid(self):
        return [{
            "name": "D1@Sketch1", "expected_current_mm": 10.0,
            "value_mm": 12.0, "min_mm": 8.0, "max_mm": 15.0,
            "baseline_tolerance_mm": 0.01,
        }]

    def test_valid_named_dimension_is_normalized(self):
        result = validate_dimension_changes(self.valid())
        self.assertEqual(result[0]["name"], "D1@Sketch1")
        self.assertEqual(result[0]["unit"], "mm")

    def test_duplicate_dimension_ids_are_rejected(self):
        values = self.valid() * 2
        with self.assertRaises(WorkbenchError):
            validate_dimension_changes(values)

    def test_missing_engineering_bounds_are_rejected(self):
        item = self.valid()[0]
        del item["min_mm"]
        with self.assertRaises(WorkbenchError):
            validate_dimension_changes([item])

    def test_target_outside_bounds_is_rejected(self):
        item = self.valid()[0]
        item["value_mm"] = 20
        with self.assertRaises(WorkbenchError):
            validate_dimension_changes([item])

    def test_non_finite_and_boolean_values_are_rejected(self):
        for value in (float("nan"), float("inf"), True):
            item = self.valid()[0]
            item["value_mm"] = value
            with self.assertRaises(WorkbenchError):
                validate_dimension_changes([item])

    def test_dimension_name_rejects_path_and_expression_characters(self):
        item = self.valid()[0]
        item["name"] = "../D1@Sketch1"
        with self.assertRaises(WorkbenchError):
            validate_dimension_changes([item])


def _fake_partforge_generator(p):
    p.get("d")
    p.get("L")
    p.get("s")
    return None


def _load_forge_worker():
    path = os.path.join(SCRIPTS, "partforge_generation_worker.py")
    spec = importlib.util.spec_from_file_location("d3c_partforge_worker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PartForgeWorkerContractTests(unittest.TestCase):
    def setUp(self):
        self.fake = types.ModuleType("partforge")
        self.fake.REGISTRY = {"hex_bolt": (_fake_partforge_generator, "外六角螺栓", "M8x40")}
        self.fake.resolve_type = lambda value: value if value in self.fake.REGISTRY else None
        self.fake.parse_spec = lambda key, spec: {"d": 8.0, "L": 40.0}
        def forge(key, params, out_path, name=None):
            with open(out_path, "wb") as handle:
                handle.write(b"ISO-10303-21;")
            return {"type": key, "params": params, "standard_verified": True}
        self.fake.forge = forge
        self.old = sys.modules.get("partforge")
        sys.modules["partforge"] = self.fake
        self.worker = _load_forge_worker()
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        if self.old is None:
            sys.modules.pop("partforge", None)
        else:
            sys.modules["partforge"] = self.old
        self.temp.cleanup()

    def test_worker_generates_step_with_explicit_parameter_dict(self):
        output = os.path.join(self.temp.name, "part.step")
        result = self.worker.generate({
            "archetype": "hex_bolt", "spec": "M8x40",
            "parameters": {"s": 13.0}, "name": "M8 bolt",
            "step_path": output,
        })
        self.assertEqual(result["status"], "PARTFORGE_STEP_GENERATED")
        self.assertTrue(os.path.isfile(output))
        self.assertEqual(result["parameters"]["s"], 13.0)

    def test_worker_rejects_unknown_parameter_keys(self):
        output = os.path.join(self.temp.name, "bad.step")
        with self.assertRaises(ValueError):
            self.worker.generate({
                "archetype": "hex_bolt", "spec": "M8x40",
                "parameters": {"invented_parameter": 1},
                "step_path": output,
            })
        self.assertFalse(os.path.exists(output))


class NativeDerivationPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.models = os.path.join(self.root, "models")
        os.makedirs(self.models)
        self.source = os.path.join(self.models, "verified-bracket.sldprt")
        with open(self.source, "wb") as handle:
            handle.write(b"READ-ONLY-SOLIDWORKS-FIXTURE")
        digest = hashlib.sha256(open(self.source, "rb").read()).hexdigest()
        self.file_row = {
            "file_id": "FILE-001", "asset_revision_id": "ASSET-001-R001",
            "format": "SLDPRT", "status": "ACTIVE", "path": self.source,
            "content_hash": "sha256:" + digest,
        }
        self.store = _Store(self.root, self.file_row)
        self.library = _Library(self.models, self.store)
        self.service = NativePartDerivationService(self.library, object())

    def tearDown(self):
        self.temp.cleanup()

    def plan(self, output_dir=None):
        return self.service.plan(
            "ASSET-001-R001", "FILE-001", output_dir or self.models,
            "Bracket-RevB", [{
                "name": "D1@Sketch1", "expected_current_mm": 10,
                "value_mm": 12, "min_mm": 8, "max_mm": 15,
            }],
        )

    def test_current_verified_source_creates_copy_on_write_plan(self):
        plan = self.plan()
        self.assertEqual(plan["status"], "PLANNED")
        self.assertEqual(plan["operation"], "COPY_ON_WRITE_NAMED_DRIVING_DIMENSION_EDIT")
        self.assertFalse(plan["source_modified"])
        self.assertEqual(plan["source_content_hash"], self.file_row["content_hash"])
        self.assertTrue(plan["output_path"].endswith("Bracket-RevB.SLDPRT"))

    def test_unverified_source_is_blocked(self):
        self.store.lifecycle = "UNVERIFIED"
        with self.assertRaises(WorkbenchError):
            self.plan()

    def test_non_current_revision_is_blocked(self):
        original = self.store.get_row
        def stale(table, key, value):
            row = original(table, key, value)
            if table == "assets":
                row["current_revision_id"] = "ASSET-001-R002"
            return row
        self.store.get_row = stale
        with self.assertRaises(WorkbenchError):
            self.plan()

    def test_hash_drift_is_blocked(self):
        with open(self.source, "ab") as handle:
            handle.write(b"CHANGED")
        with self.assertRaises(WorkbenchError):
            self.plan()

    def test_output_outside_registered_root_is_blocked(self):
        other = os.path.join(self.root, "outside")
        os.makedirs(other)
        with self.assertRaises(WorkbenchError):
            self.plan(other)

    def test_existing_output_is_never_overwritten(self):
        with open(os.path.join(self.models, "Bracket-RevB.SLDPRT"), "wb") as handle:
            handle.write(b"DO-NOT-OVERWRITE")
        with self.assertRaises(WorkbenchError):
            self.plan()


if __name__ == "__main__":
    unittest.main()
