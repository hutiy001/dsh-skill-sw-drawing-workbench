"""Phase D2 tests: manufacturer feed and quarantined STEP geometry analysis."""
import hashlib
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core import WorkbenchStore
from swwb_core.download_manager import CADDownloadManager
from swwb_core.errors import WorkbenchError
from swwb_core.manufacturer_catalog import ManufacturerFeedProvider
from swwb_core.online_catalog import CatalogSearchService
from swwb_core.step_geometry import CadQuerySTEPBackend, STEPGeometryAnalyzer


class FakeGeometryBackend:
    backend_id = "test-fake-backend"

    def analyze(self, path, unit="MM"):
        return {
            "geometry_status": "GEOMETRY_VALID",
            "bbox_mm": {"x": 100.0, "y": 20.0, "z": 10.0},
            "volume_mm3": 12000.0,
            "surface_area_mm2": 6800.0,
            "topology": {"solid_count": 1, "face_count": 12, "edge_count": 24,
                         "vertex_count": 16},
            "kernel": {"name": "fixture", "version": "1"},
            "is_valid": True,
        }


class PhaseD2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.feed_root = os.path.join(self.root, "feeds")
        os.makedirs(self.feed_root)
        self.quarantine = os.path.join(self.root, "quarantine")
        self.store = WorkbenchStore(os.path.join(self.root, "state", "workbench.sqlite3"))

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _feed_provider(self):
        feed_path = os.path.join(self.feed_root, "manufacturer.json")
        with open(feed_path, "w", encoding="utf-8") as handle:
            json.dump({"items": [{
                "title": "Compact Linear Guide",
                "manufacturer": "Example Motion",
                "part_number": "EG-15-400",
                "product_url": "https://www.example-motion.test/products/eg-15-400",
                "cad_download_url": "https://cdn.example-motion.test/models/eg-15-400.step",
                "cad_format": "STEP",
                "dimensions_mm": {"length": 400, "width": 15, "height": 15},
                "description": "Miniature linear guide rail",
            }]}, handle)
        return ManufacturerFeedProvider(
            "example-motion-official", "Example Motion", feed_path, self.feed_root,
            ["www.example-motion.test"], "MANUFACTURER-FEED-EVIDENCE-1",
            ["cdn.example-motion.test"],
        )

    def _stage_step_download(self):
        from swwb_core.online_catalog import CatalogProvider
        class Provider(CatalogProvider):
            provider_id = "fixture-vendor"
            source_tier = "MANUFACTURER"
            def search(self, query, filters=None):
                return [{
                    "title": "STEP fixture", "manufacturer": "Fixture",
                    "part_number": "STP-001",
                    "product_url": "https://fixture.example/products/stp-001",
                    "cad_download_url": "https://fixture.example/files/stp-001.step",
                    "cad_format": "STEP", "metadata": {},
                }]
        service = CatalogSearchService(self.store, [Provider()])
        candidate = service.search("STP-001")["candidates"][0]
        service.review_license(candidate["candidate_id"], "ALLOWED_FOR_LOCAL_CAD",
                               "LICENSE-EVIDENCE-1", "human:reviewer",
                               "Local CAD use permitted")
        content = b"ISO-10303-21;\\nHEADER;\\nENDSEC;\\nDATA;\\nENDSEC;\\nEND-ISO-10303-21;"
        manager = CADDownloadManager(
            self.store, self.quarantine,
            transport=lambda url, limit: {"content": content, "final_url": url},
        )
        return manager.download_candidate(candidate["candidate_id"])

    def test_official_feed_search_normalizes_metadata_and_keeps_license_unknown(self):
        provider = self._feed_provider()
        result = CatalogSearchService(self.store, [provider]).search("EG-15-400")
        self.assertEqual(result["candidate_count"], 1)
        item = result["candidates"][0]
        self.assertEqual(item["source_tier"], "MANUFACTURER")
        self.assertEqual(item["manufacturer"], "Example Motion")
        self.assertEqual(item["license_state"], "UNKNOWN")
        self.assertEqual(item["metadata"]["feed_evidence_ref"], "MANUFACTURER-FEED-EVIDENCE-1")

    def test_feed_rejects_product_url_outside_official_host_allowlist(self):
        provider = self._feed_provider()
        provider._records[0]["product_url"] = "https://spoof.example/products/part"
        with self.assertRaises(WorkbenchError) as caught:
            provider.search("EG-15-400")
        self.assertEqual(caught.exception.detail.code, "MANUFACTURER_PRODUCT_HOST_FORBIDDEN")

    def test_feed_path_must_remain_under_registered_root(self):
        outside = os.path.join(self.root, "outside.json")
        with open(outside, "w", encoding="utf-8") as handle:
            json.dump([], handle)
        with self.assertRaises(WorkbenchError) as caught:
            ManufacturerFeedProvider("vendor", "Vendor", outside, self.feed_root,
                                     ["vendor.example"], "FEED-EVIDENCE")
        self.assertEqual(caught.exception.detail.code, "MANUFACTURER_FEED_PATH_FORBIDDEN")

    def test_step_analyzer_persists_geometry_metrics_without_verifying_asset(self):
        download = self._stage_step_download()
        analyzer = STEPGeometryAnalyzer(self.store, self.quarantine, FakeGeometryBackend())
        result = analyzer.analyze_download(download["download_id"])
        self.assertEqual(result["geometry_status"], "GEOMETRY_VALID")
        self.assertEqual(result["verification_state"],
                         "GEOMETRY_ANALYZED_NOT_ENGINEERING_VERIFIED")
        self.assertEqual(result["metrics"]["bbox_mm"]["x"], 100.0)
        rows = analyzer.list_analyses(download["download_id"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content_hash"], download["content_hash"])

    def test_step_analyzer_rejects_modified_download(self):
        download = self._stage_step_download()
        with open(download["path"], "ab") as handle:
            handle.write(b"tampered")
        analyzer = STEPGeometryAnalyzer(self.store, self.quarantine, FakeGeometryBackend())
        with self.assertRaises(WorkbenchError) as caught:
            analyzer.analyze_download(download["download_id"])
        self.assertEqual(caught.exception.detail.code, "STEP_GEOMETRY_SIZE_MISMATCH")

    def test_step_analyzer_rejects_path_escape(self):
        download = self._stage_step_download()
        self.store.connection.execute(
            "UPDATE online_model_downloads SET staged_path=? WHERE download_id=?",
            (os.path.join(self.root, "outside.step"), download["download_id"]),
        )
        analyzer = STEPGeometryAnalyzer(self.store, self.quarantine, FakeGeometryBackend())
        with self.assertRaises(WorkbenchError) as caught:
            analyzer.analyze_download(download["download_id"])
        self.assertEqual(caught.exception.detail.code, "STEP_GEOMETRY_PATH_FORBIDDEN")

    def test_step_analyzer_detects_same_size_hash_tampering(self):
        download = self._stage_step_download()
        with open(download["path"], "r+b") as handle:
            handle.seek(0)
            handle.write(b"X")
        analyzer = STEPGeometryAnalyzer(self.store, self.quarantine, FakeGeometryBackend())
        with self.assertRaises(WorkbenchError) as caught:
            analyzer.analyze_download(download["download_id"])
        self.assertEqual(caught.exception.detail.code, "STEP_GEOMETRY_HASH_MISMATCH")

    def test_step_analyzer_rejects_non_step_download_record(self):
        download = self._stage_step_download()
        self.store.connection.execute(
            "UPDATE online_model_downloads SET format='SLDPRT' WHERE download_id=?",
            (download["download_id"],),
        )
        analyzer = STEPGeometryAnalyzer(self.store, self.quarantine, FakeGeometryBackend())
        with self.assertRaises(WorkbenchError) as caught:
            analyzer.analyze_download(download["download_id"])
        self.assertEqual(caught.exception.detail.code, "STEP_GEOMETRY_SOURCE_NOT_ELIGIBLE")

    def test_cadquery_backend_worker_protocol_is_json_and_timeout_controlled(self):
        worker = os.path.join(self.root, "fake_step_worker.py")
        with open(worker, "w", encoding="utf-8") as handle:
            handle.write(
                "import json,sys\n"
                "print(json.dumps({'ok':True,'metrics':{'geometry_status':'GEOMETRY_VALID',"
                "'bbox_mm':{},'volume_mm3':1,'surface_area_mm2':2,'topology':{},'kernel':{}}}))\n"
            )
        result = CadQuerySTEPBackend(timeout_seconds=5, worker_path=worker).analyze(
            os.path.join(self.root, "dummy.step"), unit="MM"
        )
        self.assertEqual(result["geometry_status"], "GEOMETRY_VALID")

    def test_cadquery_backend_worker_timeout_is_reported(self):
        worker = os.path.join(self.root, "slow_step_worker.py")
        with open(worker, "w", encoding="utf-8") as handle:
            handle.write("import time\\ntime.sleep(3)\\n")
        with self.assertRaises(WorkbenchError) as caught:
            CadQuerySTEPBackend(timeout_seconds=1, worker_path=worker).analyze(
                os.path.join(self.root, "dummy.step"), unit="MM"
            )
        self.assertEqual(caught.exception.detail.code, "STEP_GEOMETRY_TIMEOUT")

    def test_step_analyzer_requires_known_quarantined_step_record(self):
        analyzer = STEPGeometryAnalyzer(self.store, self.quarantine, FakeGeometryBackend())
        with self.assertRaises(WorkbenchError) as caught:
            analyzer.analyze_download("UNKNOWN-DOWNLOAD")
        self.assertEqual(caught.exception.detail.code, "CAD_DOWNLOAD_NOT_FOUND")
