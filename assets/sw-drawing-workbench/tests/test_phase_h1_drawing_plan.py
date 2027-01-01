from __future__ import absolute_import
import hashlib
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.drawing_plan import (
    DrawingPlanError, create_drawing_plan, verify_drawing_plan,
)
import solidworks_worker


class DrawingPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.assembly = os.path.join(self.temp.name, "fixture.SLDASM")
        with open(self.assembly, "wb") as stream:
            stream.write(b"fixture assembly bytes")
        digest = hashlib.sha256(b"fixture assembly bytes").hexdigest()
        self.model = {"assembly_path": self.assembly, "sha256": "sha256:" + digest,
                      "title": "Fixture Assembly", "part_number": "ASM-001", "revision": "A"}
        self.request = {
            "sheet": {"size": "A3", "orientation": "LANDSCAPE", "units": "mm",
                      "projection": "THIRD_ANGLE", "standard": "ISO"},
            "views": [
                {"view_id": "front", "view_type": "FRONT", "model_view": "*Front", "x_mm": 100, "y_mm": 150},
                {"view_id": "top", "view_type": "TOP", "model_view": "*Top", "x_mm": 100, "y_mm": 230},
                {"view_id": "right", "view_type": "RIGHT", "model_view": "*Right", "x_mm": 220, "y_mm": 150},
                {"view_id": "iso", "view_type": "ISOMETRIC", "model_view": "*Isometric", "x_mm": 330, "y_mm": 200},
            ],
            "title_block": {"drawn_by": "Engineering"},
            "bom": [{"component_id": "C1", "part_number": "P-001", "description": "Bracket", "quantity": 2}],
            "dimensions": [{"dimension_id": "D1", "component_id": "C1",
                            "source_dimension_ref": "C1@Sketch1/D1@Feature",
                            "nominal_mm": 25.0, "tolerance_plus_mm": 0.1, "tolerance_minus_mm": 0.1}],
            "formats": ["SLDDRW", "PDF"],
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_plan_fingerprint_and_read_only_state(self):
        plan = create_drawing_plan(self.model, self.request, [self.temp.name])
        self.assertEqual(plan["execution_state"], "PLAN_ONLY")
        self.assertTrue(verify_drawing_plan(plan))
        self.assertEqual(plan["sheet"]["width_mm"], 420.0)

    def test_rejects_source_hash_drift(self):
        self.model["sha256"] = "sha256:stale"
        with self.assertRaises(DrawingPlanError):
            create_drawing_plan(self.model, self.request, [self.temp.name])

    def test_rejects_path_escape(self):
        with tempfile.TemporaryDirectory() as unrelated_root:
            with self.assertRaises(DrawingPlanError):
                create_drawing_plan(self.model, self.request, [unrelated_root])

    def test_rejects_missing_required_views(self):
        self.request["views"] = self.request["views"][:2]
        with self.assertRaises(DrawingPlanError):
            create_drawing_plan(self.model, self.request, [self.temp.name])

    def test_rejects_duplicate_view_ids(self):
        self.request["views"][1]["view_id"] = "front"
        with self.assertRaises(DrawingPlanError):
            create_drawing_plan(self.model, self.request, [self.temp.name])

    def test_rejects_unreferenced_dimension(self):
        self.request["dimensions"][0].pop("source_dimension_ref")
        with self.assertRaises(DrawingPlanError):
            create_drawing_plan(self.model, self.request, [self.temp.name])

    def test_rejects_invalid_bom_quantity(self):
        self.request["bom"][0]["quantity"] = 0
        with self.assertRaises(DrawingPlanError):
            create_drawing_plan(self.model, self.request, [self.temp.name])

    def test_rejects_outside_sheet_view_anchor(self):
        self.request["views"][0]["x_mm"] = 999
        with self.assertRaises(DrawingPlanError):
            create_drawing_plan(self.model, self.request, [self.temp.name])

    def test_rejects_dimension_plan_tampering(self):
        plan = create_drawing_plan(self.model, self.request, [self.temp.name])
        plan["dimensions"][0]["nominal_mm"] = 100
        with self.assertRaises(DrawingPlanError):
            verify_drawing_plan(plan)



    def test_worker_persists_plan_without_invoking_cad_host(self):
        output = os.path.join(self.temp.name, "review", "drawing-plan.json")
        status, result, error = solidworks_worker._run_drawing_plan({
            "allowed_roots": [self.temp.name],
            "output_path": output,
            "model": self.model,
            "request": self.request,
        })
        self.assertEqual(status, "SUCCEEDED")
        self.assertIsNone(error)
        self.assertFalse(result["cad_host_invoked"])
        self.assertTrue(os.path.isfile(output))
        self.assertEqual(result["artifact"]["execution_state"], "PLAN_ONLY")

    def test_worker_refuses_to_overwrite_plan_artifact(self):
        output = os.path.join(self.temp.name, "drawing-plan.json")
        with open(output, "w", encoding="utf-8") as stream:
            stream.write("original")
        with self.assertRaises(ValueError):
            solidworks_worker._run_drawing_plan({
                "allowed_roots": [self.temp.name], "output_path": output,
                "model": self.model, "request": self.request,
            })
        with open(output, "r", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "original")

if __name__ == "__main__":
    unittest.main()
