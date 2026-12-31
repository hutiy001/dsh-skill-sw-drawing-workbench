"""Phase D tests: provider normalization, provenance and safe quarantine staging."""
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core import WorkbenchStore
from swwb_core.errors import WorkbenchError
from swwb_core.online_catalog import CatalogProvider, CatalogSearchService
from swwb_core.download_manager import CADDownloadManager


class FixtureProvider(CatalogProvider):
    provider_id = "vendor-fixture"
    source_tier = "MANUFACTURER"
    display_name = "Fixture Manufacturer"

    def search(self, query, filters=None):
        return [{
            "title": "Linear Guide Rail",
            "manufacturer": "Example Motion",
            "part_number": "EG-15-400",
            "product_url": "https://vendor.example/products/eg-15-400",
            "cad_download_url": "https://cdn.vendor.example/eg-15-400.step",
            "cad_format": "STEP",
            "dimensions_mm": {"length": 400, "width": 15, "height": 15},
            "license_state": "UNKNOWN",
            "metadata": {},
        }]


class PhaseDTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.store = WorkbenchStore(os.path.join(self.root, "state", "workbench.sqlite3"))
        self.search = CatalogSearchService(self.store, [FixtureProvider()])

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_provider_results_are_normalized_and_persisted(self):
        result = self.search.search("EG-15-400")
        self.assertEqual(result["candidate_count"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["source_tier"], "MANUFACTURER")
        self.assertEqual(candidate["license_state"], "UNKNOWN")
        stored = self.search.list_candidates()
        self.assertEqual(stored[0]["candidate_id"], candidate["candidate_id"])
        self.assertEqual(stored[0]["review_status"], "PENDING_REVIEW")
        self.search.review_license(candidate["candidate_id"], "REVIEW_REQUIRED",
                                   "https://vendor.example/license", "human:reviewer",
                                   "Terms need a separate review")
        history = self.store.connection.execute(
            "SELECT license_state,evidence_ref,reviewer FROM online_model_license_reviews "
            "WHERE candidate_id=?", (candidate["candidate_id"],)
        ).fetchone()
        self.assertEqual(history["license_state"], "REVIEW_REQUIRED")
        self.assertEqual(history["reviewer"], "human:reviewer")
        self.assertEqual(stored[0]["candidate_id"], candidate["candidate_id"])
        self.assertEqual(self.search.list_candidates()[0]["license_reviewer"], "human:reviewer")

    def test_provider_payload_cannot_forge_trust_tier(self):
        class ForgedProvider(FixtureProvider):
            def search(self, query, filters=None):
                return [{
                    "title": "Fake",
                    "product_url": "https://evil.example/model",
                    "source_tier": "MANUFACTURER",
                }]
        result = CatalogSearchService(self.store, [ForgedProvider()]).search("part")
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(len(result["provider_errors"]), 1)

    def test_online_candidate_schema_is_loadable_and_valid(self):
        from swwb_core.schema_registry import SchemaRegistry
        schema_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "schemas"))
        registry = SchemaRegistry(schema_root)
        schema_id = registry.load("online-model-candidate.v1.json")
        sample = {
            "candidate_id": "CAND-1", "provider_id": "vendor-fixture",
            "source_tier": "MANUFACTURER", "title": "Rail",
            "product_url": "https://vendor.example/rail",
            "cad_download_url": "https://vendor.example/rail.step",
            "cad_format": "STEP", "license_state": "UNKNOWN",
            "license_evidence_ref": "", "license_reviewer": "",
            "review_status": "PENDING_REVIEW", "metadata": {},
            "dimensions_mm": {},
        }
        self.assertTrue(registry.validate(schema_id, sample))

    def test_http_private_and_credential_urls_are_rejected(self):
        from swwb_core.online_catalog import validate_external_https_url
        for value in ["http://vendor.example/model", "https://127.0.0.1/model",
                      "https://user:pass@vendor.example/model", "https://localhost/model"]:
            with self.assertRaises(WorkbenchError):
                validate_external_https_url(value)

    def test_download_requires_explicit_license_evidence(self):
        candidate_id = self.search.search("EG-15-400")["candidates"][0]["candidate_id"]
        manager = CADDownloadManager(
            self.store, os.path.join(self.root, "quarantine"),
            transport=lambda url, limit: {"content": b"ISO-10303-21;\nEND-ISO-10303-21;",
                                          "final_url": url},
        )
        with self.assertRaises(WorkbenchError) as caught:
            manager.download_candidate(candidate_id)
        self.assertEqual(caught.exception.detail.code, "LICENSE_UNVERIFIED")

    def test_download_stages_step_in_quarantine_and_keeps_unverified(self):
        candidate_id = self.search.search("EG-15-400")["candidates"][0]["candidate_id"]
        self.search.review_license(candidate_id, "ALLOWED_FOR_LOCAL_CAD",
                                   "LIC-EVIDENCE-1", "human:reviewer",
                                   "Manufacturer terms permit local CAD use")
        manager = CADDownloadManager(
            self.store, os.path.join(self.root, "quarantine"),
            transport=lambda url, limit: {"content": b"ISO-10303-21;\nEND-ISO-10303-21;",
                                          "final_url": url},
        )
        downloaded = manager.download_candidate(candidate_id)
        self.assertEqual(downloaded["status"], "STAGED_QUARANTINED")
        self.assertEqual(downloaded["asset_lifecycle_status"], "QUARANTINED")
        self.assertTrue(os.path.isfile(downloaded["path"]))
        self.assertEqual(downloaded["format"], "STEP")
        row = self.store.connection.execute(
            "SELECT status,content_hash FROM online_model_downloads WHERE download_id=?",
            (downloaded["download_id"],),
        ).fetchone()
        self.assertEqual(row["status"], "STAGED_QUARANTINED")
        self.assertEqual(row["content_hash"], downloaded["content_hash"])

    def test_download_rejects_redirect_to_unapproved_host(self):
        candidate_id = self.search.search("EG-15-400")["candidates"][0]["candidate_id"]
        self.search.review_license(candidate_id, "ALLOWED_FOR_LOCAL_CAD",
                                   "LIC-EVIDENCE-2", "human:reviewer")
        manager = CADDownloadManager(
            self.store, os.path.join(self.root, "quarantine"),
            transport=lambda url, limit: {"content": b"ISO-10303-21;",
                                          "final_url": "https://unapproved.example/file.step"},
        )
        with self.assertRaises(WorkbenchError) as caught:
            manager.download_candidate(candidate_id)
        self.assertEqual(caught.exception.detail.code, "DOWNLOAD_REDIRECT_HOST_FORBIDDEN")

    def test_download_enforces_byte_limit(self):
        candidate_id = self.search.search("EG-15-400")["candidates"][0]["candidate_id"]
        self.search.review_license(candidate_id, "ALLOWED_FOR_LOCAL_CAD",
                                   "LIC-EVIDENCE-LIMIT", "human:reviewer")
        manager = CADDownloadManager(
            self.store, os.path.join(self.root, "quarantine"),
            transport=lambda url, limit: {"content": b"X" * 20, "final_url": url},
            max_bytes=10,
        )
        with self.assertRaises(WorkbenchError) as caught:
            manager.download_candidate(candidate_id)
        self.assertEqual(caught.exception.detail.code, "DOWNLOAD_TOO_LARGE")

    def test_download_rejects_invalid_step_payload(self):
        candidate_id = self.search.search("EG-15-400")["candidates"][0]["candidate_id"]
        self.search.review_license(candidate_id, "ALLOWED_FOR_LOCAL_CAD",
                                   "LIC-EVIDENCE-3", "human:reviewer")
        manager = CADDownloadManager(
            self.store, os.path.join(self.root, "quarantine"),
            transport=lambda url, limit: {"content": b"not a STEP file", "final_url": url},
        )
        with self.assertRaises(WorkbenchError) as caught:
            manager.download_candidate(candidate_id)
        self.assertEqual(caught.exception.detail.code, "DOWNLOAD_CONTENT_MISMATCH")
