"""D3-B tests: indexed CAD geometry analysis and PartForge catalog discovery."""
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
SKILL_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from partforge_catalog import classify_part, load_catalog
from swwb_core import AssetLibrary, GeometryFingerprintService, WorkbenchStore
from swwb_core.errors import WorkbenchError


class FakeGeometryBackend(object):
    backend_id = "fake-geometry-v1"

    def __init__(self, result=None):
        self.calls = 0
        self.result = result or {
            "geometry_status": "GEOMETRY_VALID",
            "bbox_mm": [100.0, 50.0, 20.0],
            "volume_mm3": 50000.0,
            "surface_area_mm2": 18000.0,
            "topology": {
                "solid_count": 1, "face_count": 24,
                "edge_count": 48, "vertex_count": 26,
            },
            "interfaces": [
                {"kind": "CYLINDRICAL_SURFACE", "diameter_mm": 6.0, "count": 4}
            ],
            "feature_summary": {"native_feature_tree_available": False},
            "kernel": {"name": "fake-kernel"},
        }

    def analyze(self, path, unit="MM"):
        self.calls += 1
        return dict(self.result)


class GeometryFingerprintTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.models = os.path.join(self.root, "models")
        os.makedirs(self.models)
        self.store = WorkbenchStore(os.path.join(self.root, "state", "workbench.sqlite3"))
        self.library = AssetLibrary(self.store, [self.models])
        self.backend = FakeGeometryBackend()
        self.service = GeometryFingerprintService(
            self.library, step_backend=self.backend,
            solidworks_backend=self.backend,
        )

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _register_file(self, fmt="STEP", name="Bracket"):
        ext = ".step" if fmt == "STEP" else ".sldprt"
        path = os.path.join(self.models, name + ext)
        with open(path, "wb") as handle:
            handle.write(b"FIXTURE-CAD-" + fmt.encode("ascii"))
        asset_id = "ASSET-" + name.upper().replace(" ", "-")
        revision_id = asset_id + "-R001"
        self.library.register_asset(
            asset_id, name, category="Bracket", asset_type="PART",
            lifecycle_status="QUARANTINED",
            provenance={"source": "TEST_FIXTURE"},
        )
        self.library.create_asset_revision(asset_id, revision_id, {"fixture": True})
        self.library.register_physical_file(
            asset_id + "-FILE", revision_id, path,
            file_role="NEUTRAL" if fmt == "STEP" else "NATIVE",
            file_format=fmt,
        )
        return asset_id, revision_id, asset_id + "-FILE", path

    def test_step_analysis_records_geometry_and_interface_fingerprints(self):
        asset_id, revision_id, file_id, path = self._register_file()
        result = self.service.analyze_file(file_id)
        self.assertEqual(result["status"], "ANALYZED")
        self.assertEqual(result["asset_id"], asset_id)
        self.assertEqual(result["verification_state"],
                         "GEOMETRY_ANALYZED_NOT_ENGINEERING_VERIFIED")
        self.assertIsNotNone(result["geometry_fingerprint_id"])
        self.assertIsNotNone(result["interface_fingerprint_id"])
        rows = self.store.connection.execute(
            "SELECT fingerprint_type,status FROM asset_fingerprints "
            "WHERE asset_revision_id=? ORDER BY fingerprint_type",
            (revision_id,),
        ).fetchall()
        self.assertEqual([(x["fingerprint_type"], x["status"]) for x in rows],
                         [("GEOMETRY", "UNVERIFIED"), ("INTERFACE", "UNVERIFIED")])
        asset = self.store.get_row("assets", "asset_id", asset_id)
        self.assertEqual(asset["lifecycle_status"], "QUARANTINED")
        self.assertTrue(os.path.isfile(path))

    def test_repeat_analysis_is_idempotent_for_same_hash_and_backend(self):
        _, _, file_id, _ = self._register_file()
        first = self.service.analyze_file(file_id)
        second = self.service.analyze_file(file_id)
        self.assertEqual(first["status"], "ANALYZED")
        self.assertEqual(second["status"], "UNCHANGED")
        self.assertEqual(self.backend.calls, 1)

    def test_changed_source_file_is_rejected_until_library_rescan(self):
        _, _, file_id, path = self._register_file()
        with open(path, "ab") as handle:
            handle.write(b"CHANGED")
        with self.assertRaises(WorkbenchError) as caught:
            self.service.analyze_file(file_id)
        self.assertEqual(caught.exception.detail.code, "LIBRARY_GEOMETRY_HASH_MISMATCH")
        self.assertEqual(self.backend.calls, 0)

    def test_invalid_geometry_result_is_not_indexed(self):
        _, revision_id, file_id, _ = self._register_file()
        self.backend.result = {"geometry_status": "GEOMETRY_INVALID"}
        with self.assertRaises(WorkbenchError):
            self.service.analyze_file(file_id)
        count = self.store.connection.execute(
            "SELECT COUNT(*) FROM asset_fingerprints WHERE asset_revision_id=?",
            (revision_id,),
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_missing_topology_metrics_are_rejected(self):
        _, _, file_id, _ = self._register_file()
        self.backend.result = {
            "geometry_status": "GEOMETRY_VALID",
            "bbox_mm": [100, 50, 20],
            "volume_mm3": 1000,
            "surface_area_mm2": 500,
            "topology": {"solid_count": 1, "face_count": 0},
        }
        with self.assertRaises(WorkbenchError):
            self.service.analyze_file(file_id)

    def test_sldprt_backend_is_selected_for_native_file(self):
        asset_id, _, file_id, _ = self._register_file(fmt="SLDPRT")
        result = self.service.analyze_file(file_id)
        self.assertEqual(result["asset_id"], asset_id)
        self.assertEqual(self.backend.calls, 1)

    def test_only_current_active_revision_is_listed(self):
        self._register_file()
        self.assertEqual(len(self.service.list_pending()), 1)
        self.assertEqual(self.service.list_pending(formats=["STL"]), [])

    def test_index_pending_reports_failures_without_promoting_assets(self):
        asset_id, _, _, _ = self._register_file()
        self.backend.result = {"geometry_status": "GEOMETRY_INVALID"}
        summary = self.service.index_pending(limit=10)
        self.assertEqual(summary["scanned"], 1)
        self.assertEqual(summary["analyzed"], 0)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(summary["assets_promoted"], 0)
        asset = self.store.get_row("assets", "asset_id", asset_id)
        self.assertEqual(asset["lifecycle_status"], "QUARANTINED")


class PartForgeCatalogTests(unittest.TestCase):
    def test_catalog_reads_registry_without_importing_build123d(self):
        result = load_catalog(SKILL_ROOT)
        keys = {item["key"] for item in result["entries"]}
        self.assertIn("hex_bolt", keys)
        self.assertIn("deep_groove_bearing", keys)
        self.assertIn("tc_pipe", keys)
        self.assertGreaterEqual(result["count"], 35)
        self.assertFalse(result["build123d_imported"])

    def test_classifier_suggests_matching_archetype_but_never_forges(self):
        result = classify_part("M8 hex bolt", "Fastener", {}, SKILL_ROOT)
        self.assertGreater(result["candidate_count"], 0)
        self.assertEqual(result["candidates"][0]["key"], "hex_bolt")
        self.assertFalse(result["automatic_generation"])
        self.assertEqual(result["candidates"][0]["decision"],
                         "REVIEW_ARCHETYPE_AND_DIMENSIONS")


if __name__ == "__main__":
    unittest.main()
