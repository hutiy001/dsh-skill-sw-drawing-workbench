from __future__ import absolute_import
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.revision_impact import (
    RevisionImpactError, analyze_revision_impact, verify_revision_impact,
)
import solidworks_worker


class RevisionImpactTests(unittest.TestCase):
    def test_no_change_is_empty_and_plan_only(self):
        baseline = {"components": {"A": {"material": "6061"}}}
        result = analyze_revision_impact(baseline, baseline)
        self.assertEqual(result["change_count"], 0)
        self.assertEqual(result["execution_state"], "PLAN_ONLY")
        self.assertTrue(verify_revision_impact(result))

    def test_geometry_change_is_critical(self):
        old = {"components": {"A": {"geometry": {"length_mm": 10}}}}
        new = {"components": {"A": {"geometry": {"length_mm": 12}}}}
        result = analyze_revision_impact(old, new)
        self.assertTrue(result["requires_engineering_review"])
        self.assertEqual(result["directly_affected_components"], ["A"])

    def test_downstream_dependency_closure(self):
        old = {"components": {"A": {"material": "steel"}, "B": {}, "C": {}}}
        new = {"components": {"A": {"material": "aluminum"}, "B": {}, "C": {}}}
        result = analyze_revision_impact(old, new, {"B": ["A"], "C": ["B"]})
        self.assertEqual(result["directly_affected_components"], ["A"])
        self.assertEqual(result["downstream_affected_components"], ["B", "C"])
        self.assertEqual(result["rebuild_scope"], ["A", "B", "C"])

    def test_administrative_change_not_engineering_critical(self):
        old = {"components": {"A": {"description": "Old name"}}}
        new = {"components": {"A": {"description": "New name"}}}
        result = analyze_revision_impact(old, new)
        self.assertFalse(result["requires_engineering_review"])
        self.assertTrue(result["administrative_only"])

    def test_component_addition_requires_review(self):
        result = analyze_revision_impact({"components": {}},
                                         {"components": {"NEW": {"part_number": "P1"}}})
        self.assertTrue(result["requires_engineering_review"])

    def test_invalid_dependency_graph_rejected(self):
        with self.assertRaises(RevisionImpactError):
            analyze_revision_impact({}, {}, {"A": "B"})

    def test_dependency_graph_rejects_non_string_nodes(self):
        with self.assertRaises(RevisionImpactError):
            analyze_revision_impact({}, {}, {"A": [None]})

    def test_tampered_impact_rejected(self):
        result = analyze_revision_impact({"a": 1}, {"a": 2})
        result["change_count"] = 99
        with self.assertRaises(RevisionImpactError):
            verify_revision_impact(result)



    def test_worker_persists_impact_report_without_cad_host(self):
        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(directory, "impact.json")
            status, result, error = solidworks_worker._run_revision_impact({
                "allowed_roots": [directory], "output_path": output,
                "previous_baseline": {"components": {"A": {"geometry": {"length": 10}}}},
                "current_baseline": {"components": {"A": {"geometry": {"length": 11}}}},
                "dependency_graph": {},
            })
            self.assertEqual(status, "SUCCEEDED")
            self.assertIsNone(error)
            self.assertFalse(result["cad_host_invoked"])
            self.assertTrue(os.path.isfile(output))
            with open(output, "r", encoding="utf-8") as stream:
                saved = json.load(stream)
            self.assertTrue(verify_revision_impact(saved))

if __name__ == "__main__":
    unittest.main()
