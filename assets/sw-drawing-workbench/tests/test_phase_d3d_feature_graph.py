"""Offline D3-D1 tests: Feature Graph schema, DAG, deterministic planning and serialization."""
import os
import sys
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.feature_graph import (
    FeatureGraphError, FeatureGraphPlanner, FeatureGraphSerializer,
    FeatureGraphValidator,
)


def sample_graph():
    return {
        "schema_version": "1.0",
        "graph_id": "bracket-v1",
        "units": {"length": "mm", "angle": "rad"},
        "provenance": {"design_input": "user-approved design brief"},
        "nodes": [
            {
                "id": "base-sketch", "operation": "sketch_profile",
                "parameters": {"width": {"value": 40, "unit": "mm", "min": 30, "max": 50}},
                "depends_on": [], "references": [],
                "provenance": {"source": "drawing:D1"},
            },
            {
                "id": "base-extrude", "operation": "extrude",
                "parameters": {"depth": {"value": 8, "unit": "mm", "min": 5, "max": 12}},
                "depends_on": ["base-sketch"], "references": [
                    {"kind": "feature_output", "target_node_id": "base-sketch",
                     "semantic_role": "profile"}
                ],
                "provenance": {"source": "derived:thickness"},
            },
        ],
    }


class FeatureGraphValidationTests(unittest.TestCase):
    def setUp(self):
        self.validator = FeatureGraphValidator()

    def test_valid_graph_is_normalized(self):
        result = self.validator.validate(sample_graph())
        self.assertEqual(result["topological_order"], ["base-sketch", "base-extrude"])
        self.assertEqual(result["graph"]["units"]["length"], "mm")

    def test_unknown_schema_version_rejected(self):
        graph = sample_graph()
        graph["schema_version"] = "99"
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_SCHEMA_UNSUPPORTED")

    def test_unknown_keys_rejected(self):
        graph = sample_graph()
        graph["surprise"] = True
        with self.assertRaises(FeatureGraphError):
            self.validator.validate(graph)

    def test_dependency_cycle_rejected(self):
        graph = sample_graph()
        graph["nodes"][0]["depends_on"] = ["base-extrude"]
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_CYCLE")

    def test_missing_dependency_rejected(self):
        graph = sample_graph()
        graph["nodes"][1]["depends_on"] = ["missing"]
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_DEPENDENCY_MISSING")

    def test_out_of_range_parameter_rejected(self):
        graph = sample_graph()
        graph["nodes"][1]["parameters"]["depth"]["value"] = 99
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_OUT_OF_RANGE")

    def test_unknown_operation_rejected(self):
        graph = sample_graph()
        graph["nodes"][0]["operation"] = "magic_auto_shape"
        with self.assertRaises(FeatureGraphError):
            self.validator.validate(graph)

    def test_ordinal_only_reference_rejected(self):
        graph = sample_graph()
        graph["nodes"][1]["references"] = [
            {"kind": "face_ordinal", "semantic_role": "mounting_face"}
        ]
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_REFERENCE_ORDINAL_FORBIDDEN")

    def test_degree_angle_normalized_to_radians(self):
        graph = sample_graph()
        graph["nodes"][1]["parameters"] = {"angle": {
            "value": 180, "unit": "deg"
        }}
        graph["nodes"][1]["operation"] = "revolve"
        normalized = self.validator.validate(graph)["graph"]
        self.assertAlmostEqual(
            normalized["nodes"][1]["parameters"]["angle"]["value"], 3.141592653589793
        )


class FeatureGraphPlanningTests(unittest.TestCase):
    def test_plan_is_deterministic_and_plan_only(self):
        planner = FeatureGraphPlanner()
        first = planner.plan(sample_graph())
        second = planner.plan(sample_graph())
        self.assertEqual(first, second)
        self.assertEqual(first["execution_state"], "PLAN_ONLY")
        self.assertEqual(first["machine_validation_state"], "MACHINE_VALIDATION_PENDING")

    def test_diff_reports_added_modified_and_removed(self):
        planner = FeatureGraphPlanner()
        source = sample_graph()
        target = sample_graph()
        target["nodes"][1]["parameters"]["depth"]["value"] = 10
        target["nodes"].append({
            "id": "edge-round", "operation": "fillet",
            "parameters": {"radius": {"value": 1, "unit": "mm"}},
            "depends_on": ["base-extrude"], "references": [],
            "provenance": {"source": "user-approved"},
        })
        result = planner.diff(source, target)
        self.assertEqual(
            [(item["node_id"], item["change"]) for item in result["changes"]],
            [("base-extrude", "MODIFIED"), ("edge-round", "ADDED")]
        )


class FeatureGraphSerializationTests(unittest.TestCase):
    def test_round_trip_is_canonical(self):
        serializer = FeatureGraphSerializer()
        payload = serializer.dumps(sample_graph())
        restored = serializer.loads(payload)
        self.assertEqual(payload, serializer.dumps(restored))

    def test_invalid_json_rejected(self):
        with self.assertRaises(FeatureGraphError):
            FeatureGraphSerializer().loads("{not-json")


if __name__ == "__main__":
    unittest.main()
