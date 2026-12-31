"""Offline D3-D2/D3-D5 tests for rebind, acceptance and FMEA evidence rules."""
import os
import sys
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.reference_rebind import ReferenceRebindError, ReferenceRebindService
from swwb_core.engineering_acceptance import EngineeringAcceptanceService
from swwb_core.fmea import generate_fmea


class ReferenceRebindTests(unittest.TestCase):
    def setUp(self):
        self.service = ReferenceRebindService()
        self.descriptor = {
            "source_file_hash": "sha256:abc", "source_revision_id": "R1",
            "configuration": "Default", "geometric_class": "plane",
            "semantic_role": "mounting_face", "stable_feature_node_id": "datum-base",
            "geometry_signature": {"area": 100.0, "normal_z": 1.0},
        }

    def candidate(self, **overrides):
        result = {
            "candidate_id": "C1", "source_file_hash": "sha256:abc",
            "source_revision_id": "R1", "configuration": "Default",
            "geometric_class": "plane", "semantic_role": "mounting_face",
            "stable_feature_node_id": "datum-base",
            "geometry_signature": {"area": 100.0, "normal_z": 1.0},
        }
        result.update(overrides)
        return result

    def test_exact_identity_resolves_without_approval(self):
        result = self.service.resolve(self.descriptor, [self.candidate()])
        self.assertEqual(result["status"], "EXACT")
        self.assertFalse(result["approval_required"])

    def test_near_match_requires_approval(self):
        result = self.service.resolve(
            self.descriptor,
            [self.candidate(source_file_hash="sha256:new",
                            source_revision_id="R2",
                            geometry_signature={"area": 100.1, "normal_z": 1.0})],
        )
        self.assertEqual(result["status"], "UNIQUE_CANDIDATE")
        self.assertTrue(result["approval_required"])

    def test_missing_candidate_is_not_guessed(self):
        result = self.service.resolve(self.descriptor, [])
        self.assertEqual(result["status"], "MISSING")

    def test_configuration_change_is_incompatible(self):
        result = self.service.resolve(self.descriptor, [self.candidate()],
                                      {"configuration": "Alternate"})
        self.assertEqual(result["status"], "INCOMPATIBLE")

    def test_ordinal_reference_is_forbidden(self):
        invalid = dict(self.descriptor, kind="face_ordinal", ordinal=3)
        with self.assertRaises(ReferenceRebindError):
            self.service.resolve(invalid, [])


class EngineeringAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.service = EngineeringAcceptanceService()
        self.context = {"asset_id": "A1", "asset_revision_id": "A1-R1",
                        "output_hash": "sha256:out", "lifecycle_state": "UNVERIFIED"}

    def evidence(self, category, approved=True):
        return {"category": category, "source_hash": "sha256:out", "status": "CURRENT",
                "result": "PASS", "independent_approval": approved,
                "reviewer_id": "engineer-1" if approved else None}

    def all_evidence(self, approved=True):
        return [self.evidence(category, approved) for category in (
            "geometry_integrity", "functional_interfaces", "dimensions_tolerances",
            "material_process", "license_review")]

    def test_missing_evidence_blocks(self):
        result = self.service.evaluate(self.context, [], [])
        self.assertEqual(result["outcome"], "BLOCKED")

    def test_stale_hash_blocks(self):
        items = self.all_evidence()
        items[0]["source_hash"] = "sha256:old"
        result = self.service.evaluate(self.context, [], items)
        self.assertEqual(result["outcome"], "BLOCKED")

    def test_complete_independently_approved_evidence_accepts_without_promoting(self):
        result = self.service.evaluate(self.context, [], self.all_evidence())
        self.assertEqual(result["outcome"], "ACCEPTED")
        self.assertEqual(result["lifecycle_action"], "NO_AUTOMATIC_PROMOTION")
        self.assertEqual(result["lifecycle_state_after_evaluation"], "UNVERIFIED")

    def test_missing_independent_review_requires_review(self):
        result = self.service.evaluate(self.context, [], self.all_evidence(False))
        self.assertEqual(result["outcome"], "REVIEW_REQUIRED")


class FMEATests(unittest.TestCase):
    def test_missing_ratings_remain_null_and_no_rpn(self):
        graph = {"nodes": [{"id": "hole-1", "operation": "hole"}]}
        result = generate_fmea(graph)
        self.assertIsNone(result["rows"][0]["severity"])
        self.assertIsNone(result["rows"][0]["rpn"])
        self.assertEqual(result["rows"][0]["rating_state"], "RATINGS_REQUIRED")

    def test_rpn_requires_all_approved_ratings(self):
        graph = {"nodes": [{"id": "hole-1", "operation": "hole"}]}
        result = generate_fmea(graph, {"hole-1": {
            "severity": 8, "occurrence": 3, "detection": 2,
        }})
        self.assertEqual(result["rows"][0]["rpn"], 48)

    def test_invalid_rating_rejected(self):
        graph = {"nodes": [{"id": "hole-1", "operation": "hole"}]}
        with self.assertRaises(ValueError):
            generate_fmea(graph, {"hole-1": {"severity": 11}})


if __name__ == "__main__":
    unittest.main()
