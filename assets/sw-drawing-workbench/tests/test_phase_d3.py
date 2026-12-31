"""D3-A tests for local-first similarity, adaptation hints and generated asset indexing."""
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core import AssetLibrary, PartReuseService, WorkbenchStore
from swwb_core.errors import WorkbenchError


class PartReuseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.library_root = os.path.join(self.root, "model-library")
        os.makedirs(self.library_root)
        self.store = WorkbenchStore(os.path.join(self.root, "state", "workbench.sqlite3"))
        self.library = AssetLibrary(self.store, [self.library_root])
        self.service = PartReuseService(self.library)
        self.geometry = {
            "bbox_mm": [100.0, 50.0, 20.0],
            "volume_mm3": 50000.0,
            "surface_area_mm2": 18000.0,
            "solid_count": 1,
            "face_count": 24,
        }
        self.interfaces = {
            "interfaces": [{"kind": "MOUNTING_HOLE_PATTERN",
                            "diameter_mm": 6.0, "pitch_mm": 40.0, "count": 4}]
        }
        self._add_asset()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _add_asset(self, asset_id="ASSET-001", name="Mounting Bracket",
                   category="Bracket", lifecycle="UNVERIFIED",
                   geometry=None, interfaces=None):
        path = os.path.join(self.library_root, asset_id + ".step")
        with open(path, "wb") as handle:
            handle.write(b"STEP-FIXTURE-" + asset_id.encode("ascii"))
        self.library.register_asset(
            asset_id, name, category=category, asset_type="PART",
            lifecycle_status=lifecycle,
            provenance={"source": "TEST_FIXTURE"},
        )
        revision_id = asset_id + "-R001"
        self.library.create_asset_revision(asset_id, revision_id, {"fixture": True})
        self.library.register_physical_file(
            asset_id + "-FILE", revision_id, path, file_role="NEUTRAL", file_format="STEP",
        )
        self.library.record_fingerprint(
            asset_id + "-GEO", revision_id, "GEOMETRY", geometry or self.geometry,
            source="TEST_GEOMETRY", confidence=0.99,
        )
        if interfaces is not False:
            self.library.record_fingerprint(
                asset_id + "-IF", revision_id, "INTERFACE",
                interfaces or self.interfaces, source="TEST_INTERFACE", confidence=0.99,
            )
        return revision_id

    def test_exact_local_match_is_ranked_for_reuse_after_validation(self):
        result = self.service.decide(
            "Required Bracket", self.geometry, self.interfaces, include_unverified=True
        )
        self.assertEqual(result["decision"], "REUSE_OR_ADAPT_LOCAL_ASSET")
        self.assertEqual(result["candidates"][0]["action"], "COPY_AND_REUSE_AFTER_VALIDATION")
        self.assertGreaterEqual(result["candidates"][0]["score"], 0.88)

    def test_bbox_similarity_is_independent_of_axis_permutation(self):
        target = dict(self.geometry)
        target["bbox_mm"] = [20.0, 100.0, 50.0]
        results = self.service.search_similar_parts(target, self.interfaces, include_unverified=True)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["score_breakdown"]["bbox"], 1.0)

    def test_uniform_scale_hint_is_proposed_but_not_applied(self):
        target = dict(self.geometry)
        target["bbox_mm"] = [200.0, 100.0, 40.0]
        target["volume_mm3"] = self.geometry["volume_mm3"] * 8
        target["surface_area_mm2"] = self.geometry["surface_area_mm2"] * 4
        interfaces = {"interfaces": [{"kind": "MOUNTING_HOLE_PATTERN",
                                      "diameter_mm": 12.0, "pitch_mm": 80.0, "count": 4}]}
        result = self.service.search_similar_parts(target, interfaces, include_unverified=True)[0]
        self.assertTrue(result["scale_hints"]["uniform_scale_candidate"])
        self.assertAlmostEqual(result["scale_hints"]["uniform_scale_factor"], 2.0)
        self.assertIn("does not validate interfaces", result["scale_hints"]["warning"])

    def test_nonuniform_scale_is_flagged_as_distortion(self):
        target = dict(self.geometry)
        target["bbox_mm"] = [200.0, 50.0, 20.0]
        result = self.service.search_similar_parts(target, self.interfaces, include_unverified=True)[0]
        self.assertFalse(result["scale_hints"]["uniform_scale_candidate"])
        self.assertIn("Non-uniform", result["scale_hints"]["warning"])

    def test_interface_mismatch_blocks_reuse_recommendation(self):
        target_interfaces = {"interfaces": [{"kind": "MOUNTING_HOLE_PATTERN",
                                              "diameter_mm": 12.0, "pitch_mm": 40.0, "count": 4}]}
        result = self.service.decide(
            "Bracket", self.geometry, target_interfaces, include_unverified=True
        )
        self.assertEqual(result["decision"], "GENERATE_NEW_PART")
        self.assertEqual(result["candidates"][0]["action"], "GENERATE_NEW_OR_REDESIGN")

    def test_missing_interface_profile_is_unknown_not_a_match(self):
        self._add_asset(asset_id="ASSET-002", name="Plain Bracket", interfaces=False)
        results = self.service.search_similar_parts(self.geometry, self.interfaces, include_unverified=True)
        candidate = next(x for x in results if x["asset_id"] == "ASSET-002")
        self.assertEqual(candidate["score_breakdown"]["interfaces"]["state"], "UNKNOWN")
        self.assertNotEqual(candidate["action"], "COPY_AND_REUSE_AFTER_VALIDATION")

    def test_unverified_assets_are_excluded_when_requested(self):
        results = self.service.search_similar_parts(
            self.geometry, self.interfaces, include_unverified=False
        )
        self.assertEqual(results, [])

    def test_category_filter_limits_candidates(self):
        results = self.service.search_similar_parts(
            self.geometry, self.interfaces, category="Motor", include_unverified=True
        )
        self.assertEqual(results, [])

    def test_empty_library_decision_requests_new_generation(self):
        empty_store = WorkbenchStore(os.path.join(self.root, "empty.sqlite3"))
        try:
            empty_library = AssetLibrary(empty_store, [self.library_root])
            result = PartReuseService(empty_library).decide(
                "New Part", self.geometry, self.interfaces
            )
            self.assertEqual(result["decision"], "GENERATE_NEW_PART")
            self.assertEqual(result["next_step"],
                             "PARTFORGE_IF_SUPPORTED_ELSE_FEATURE_GRAPH_MODELING")
            self.assertEqual(result["generation_requirements"]["required_model_detail_level"], "L3")
        finally:
            empty_store.close()

    def test_generated_part_is_indexed_but_never_auto_verified(self):
        path = os.path.join(self.library_root, "generated.step")
        with open(path, "wb") as handle:
            handle.write(b"GENERATED-STEP-FIXTURE")
        result = self.service.register_generated_part(
            "AI Bracket", "Bracket", path,
            {"generation_method": "PARTFORGE", "parameters": {"length": 100}},
            geometry_profile=self.geometry, interface_profile=self.interfaces,
        )
        self.assertEqual(result["lifecycle_status"], "UNVERIFIED")
        self.assertTrue(result["verification_required"])
        self.assertEqual(result["asset"]["lifecycle_status"], "UNVERIFIED")
        self.assertEqual(len(result["fingerprint_ids"]), 2)

    def test_generated_part_rejects_path_outside_registered_library(self):
        outside = os.path.join(self.root, "outside.step")
        with open(outside, "wb") as handle:
            handle.write(b"OUTSIDE")
        before = self.store.connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        with self.assertRaises(WorkbenchError):
            self.service.register_generated_part(
                "Unsafe", "Test", outside, {"generation_method": "AI_FEATURE_GRAPH"}
            )
        after = self.store.connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        self.assertEqual(before, after)

    def test_generated_part_requires_manifest(self):
        path = os.path.join(self.library_root, "bad.step")
        with open(path, "wb") as handle:
            handle.write(b"BAD")
        with self.assertRaises(WorkbenchError):
            self.service.register_generated_part("Bad", "Test", path, {})

    def test_unverified_source_cannot_be_used_for_copy_on_write_derivation(self):
        path = os.path.join(self.library_root, "derived.step")
        with open(path, "wb") as handle:
            handle.write(b"DERIVED-STEP")
        before = self.store.connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        with self.assertRaises(WorkbenchError) as caught:
            self.service.register_generated_part(
                "Modified Bracket", "Bracket", path,
                {"generation_method": "COPIED_AND_MODIFIED",
                 "source_asset_revision_id": "ASSET-001-R001",
                 "parameters": {"length": 120}},
            )
        self.assertEqual(caught.exception.detail.code, "GENERATED_PART_SOURCE_NOT_VERIFIED")
        after = self.store.connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
