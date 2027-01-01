from __future__ import absolute_import
import hashlib
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.drawing_plan import create_drawing_plan
from swwb_core.drawing_delivery import DrawingDeliveryError, verify_drawing_delivery
import solidworks_worker


class DrawingDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.assembly = os.path.join(self.root, "source.SLDASM")
        with open(self.assembly, "wb") as stream:
            stream.write(b"source assembly")
        self.model = {"assembly_path": self.assembly,
                      "sha256": "sha256:" + hashlib.sha256(b"source assembly").hexdigest(),
                      "title": "Fixture", "part_number": "ASM-01", "revision": "A"}
        request = {
            "sheet": {"size": "A3", "orientation": "LANDSCAPE", "units": "mm",
                      "projection": "THIRD_ANGLE", "standard": "ISO"},
            "views": [
                {"view_id": "front", "view_type": "FRONT", "model_view": "*Front", "x_mm": 100, "y_mm": 100},
                {"view_id": "top", "view_type": "TOP", "model_view": "*Top", "x_mm": 100, "y_mm": 200},
                {"view_id": "right", "view_type": "RIGHT", "model_view": "*Right", "x_mm": 200, "y_mm": 100},
                {"view_id": "iso", "view_type": "ISOMETRIC", "model_view": "*Isometric", "x_mm": 320, "y_mm": 180},
            ],
            "title_block": {"drawn_by": "Engineering"},
            "bom": [{"component_id": "C1", "part_number": "P-1", "description": "Part", "quantity": 1}],
            "dimensions": [{"dimension_id": "D1", "component_id": "C1",
                            "source_dimension_ref": "D1@Sketch1", "nominal_mm": 10}],
            "formats": ["SLDDRW", "PDF"],
        }
        self.plan = create_drawing_plan(self.model, request, [self.root])
        os.makedirs(os.path.join(self.root, "deliver"))
        self.native_path = os.path.join(self.root, "deliver", "Fixture.SLDDRW")
        self.pdf_path = os.path.join(self.root, "deliver", "Fixture.PDF")
        for path, data in ((self.native_path, b"native drawing"), (self.pdf_path, b"pdf export")):
            with open(path, "wb") as stream:
                stream.write(data)
        self.manifest = {
            "drawing_plan_fingerprint": self.plan["plan_fingerprint"],
            "source_assembly_sha256_after": self.plan["model"]["sha256"],
            "native_document": {
                "path": self.native_path,
                "sha256": "sha256:" + hashlib.sha256(b"native drawing").hexdigest(),
                "saved": True, "reopened": True, "sheet_count": 1,
                "view_ids": ["front", "top", "right", "iso"],
                "bom_component_ids": ["C1"], "dimension_ids": ["D1"],
                "unresolved_dimension_ids": [],
            },
            "exports": {"PDF": {
                "path": self.pdf_path,
                "sha256": "sha256:" + hashlib.sha256(b"pdf export").hexdigest(),
                "page_count": 1,
            }},
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_valid_delivery_passes(self):
        report = verify_drawing_delivery(self.plan, self.manifest, [self.root])
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["view_count"], 4)

    def test_source_mutation_is_rejected(self):
        self.manifest["source_assembly_sha256_after"] = "sha256:changed"
        with self.assertRaises(DrawingDeliveryError):
            verify_drawing_delivery(self.plan, self.manifest, [self.root])

    def test_native_drawing_must_be_reopened(self):
        self.manifest["native_document"]["reopened"] = False
        with self.assertRaises(DrawingDeliveryError):
            verify_drawing_delivery(self.plan, self.manifest, [self.root])

    def test_missing_view_is_rejected(self):
        self.manifest["native_document"]["view_ids"].remove("right")
        with self.assertRaises(DrawingDeliveryError):
            verify_drawing_delivery(self.plan, self.manifest, [self.root])

    def test_bom_mismatch_is_rejected(self):
        self.manifest["native_document"]["bom_component_ids"] = []
        with self.assertRaises(DrawingDeliveryError):
            verify_drawing_delivery(self.plan, self.manifest, [self.root])

    def test_unresolved_dimension_is_rejected(self):
        self.manifest["native_document"]["unresolved_dimension_ids"] = ["D1"]
        with self.assertRaises(DrawingDeliveryError):
            verify_drawing_delivery(self.plan, self.manifest, [self.root])

    def test_artifact_hash_mismatch_is_rejected(self):
        self.manifest["native_document"]["sha256"] = "sha256:wrong"
        with self.assertRaises(DrawingDeliveryError):
            verify_drawing_delivery(self.plan, self.manifest, [self.root])

    def test_output_path_escape_is_rejected(self):
        self.manifest["native_document"]["path"] = os.path.join(os.path.dirname(self.root), "outside.SLDDRW")
        with self.assertRaises(DrawingDeliveryError):
            verify_drawing_delivery(self.plan, self.manifest, [self.root])



    def test_worker_persists_delivery_report_without_cad_host(self):
        plan_path = os.path.join(self.root, "plan.json")
        manifest_path = os.path.join(self.root, "manifest.json")
        output_path = os.path.join(self.root, "review", "delivery-report.json")
        for path, value in ((plan_path, self.plan), (manifest_path, self.manifest)):
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(value, stream)
        status, result, error = solidworks_worker._run_drawing_delivery_verification({
            "allowed_roots": [self.root], "plan_path": plan_path,
            "manifest_path": manifest_path, "output_path": output_path,
        })
        self.assertEqual(status, "SUCCEEDED")
        self.assertIsNone(error)
        self.assertFalse(result["cad_host_invoked"])
        self.assertTrue(os.path.isfile(output_path))
        self.assertEqual(result["report"]["status"], "PASS")

if __name__ == "__main__":
    unittest.main()
