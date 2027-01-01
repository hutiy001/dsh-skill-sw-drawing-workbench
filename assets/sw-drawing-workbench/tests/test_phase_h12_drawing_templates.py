from __future__ import absolute_import
import hashlib
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.drawing_plan import create_drawing_plan
from swwb_core.drawing_templates import (
    DrawingTemplateError, bind_drawing_template, verify_bound_template,
)


class DrawingTemplateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.assembly = os.path.join(self.root, "source.SLDASM")
        self.template = os.path.join(self.root, "A3-landscape.drwdot")
        self.sheet_format = os.path.join(self.root, "ISO-A3.slddrt")
        for path, data in ((self.assembly, b"assembly"), (self.template, b"template-v1"),
                           (self.sheet_format, b"sheet-format-v1")):
            with open(path, "wb") as stream:
                stream.write(data)
        self.plan = create_drawing_plan(
            {"assembly_path": self.assembly,
             "sha256": "sha256:" + hashlib.sha256(b"assembly").hexdigest(),
             "title": "Fixture", "part_number": "ASM-1", "revision": "A"},
            {"sheet": {"size": "A3", "orientation": "LANDSCAPE", "units": "mm",
                       "projection": "THIRD_ANGLE", "standard": "ISO"},
             "views": [
                 {"view_id": "f", "view_type": "FRONT", "model_view": "*Front", "x_mm": 100, "y_mm": 100},
                 {"view_id": "t", "view_type": "TOP", "model_view": "*Top", "x_mm": 100, "y_mm": 200},
                 {"view_id": "r", "view_type": "RIGHT", "model_view": "*Right", "x_mm": 200, "y_mm": 100},
                 {"view_id": "i", "view_type": "ISOMETRIC", "model_view": "*Isometric", "x_mm": 320, "y_mm": 180}],
             "title_block": {"drawn_by": "Engineering"}},
            [self.root],
        )
        self.catalog = {"schema_version": "swwb.drawing-template-catalog.v1",
                        "catalog_id": "fixture-catalog", "templates": [{
            "template_id": "A3-ISO-THIRD",
            "drawing_template_path": self.template,
            "drawing_template_sha256": "sha256:" + hashlib.sha256(b"template-v1").hexdigest(),
            "sheet_format_path": self.sheet_format,
            "sheet_format_sha256": "sha256:" + hashlib.sha256(b"sheet-format-v1").hexdigest(),
            "sheet_size": "A3", "orientation": "LANDSCAPE",
            "standard": "ISO", "projection": "THIRD_ANGLE",
        }]}

    def tearDown(self):
        self.temp.cleanup()

    def test_bind_and_verify_template(self):
        bound = bind_drawing_template(self.plan, self.catalog, "A3-ISO-THIRD", [self.root])
        self.assertTrue(verify_bound_template(bound, [self.root]))
        self.assertEqual(bound["template"]["catalog_id"], "fixture-catalog")

    def test_reject_template_standard_mismatch(self):
        self.catalog["templates"][0]["standard"] = "ASME"
        with self.assertRaises(DrawingTemplateError):
            bind_drawing_template(self.plan, self.catalog, "A3-ISO-THIRD", [self.root])

    def test_reject_template_hash_drift(self):
        with open(self.template, "wb") as stream:
            stream.write(b"template-v2")
        with self.assertRaises(DrawingTemplateError):
            bind_drawing_template(self.plan, self.catalog, "A3-ISO-THIRD", [self.root])

    def test_reject_sheet_format_hash_drift_after_binding(self):
        bound = bind_drawing_template(self.plan, self.catalog, "A3-ISO-THIRD", [self.root])
        with open(self.sheet_format, "wb") as stream:
            stream.write(b"changed")
        with self.assertRaises(DrawingTemplateError):
            verify_bound_template(bound, [self.root])

    def test_reject_path_escape(self):
        self.catalog["templates"][0]["drawing_template_path"] = os.path.join(
            os.path.dirname(self.root), "external.drwdot")
        with self.assertRaises(DrawingTemplateError):
            bind_drawing_template(self.plan, self.catalog, "A3-ISO-THIRD", [self.root])

    def test_reject_ambiguous_template_id(self):
        self.catalog["templates"].append(dict(self.catalog["templates"][0]))
        with self.assertRaises(DrawingTemplateError):
            bind_drawing_template(self.plan, self.catalog, "A3-ISO-THIRD", [self.root])


if __name__ == "__main__":
    unittest.main()
