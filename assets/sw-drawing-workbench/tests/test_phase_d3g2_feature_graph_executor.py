"""D3-G2 strict Feature Graph geometry and worker-boundary tests."""
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.feature_graph import (
    FeatureGraphError, FeatureGraphPlanner, FeatureGraphValidator,
)
import solidworks_worker


def valid_graph():
    return {
        "schema_version": "1.0",
        "graph_id": "g2-fixture",
        "units": {"length": "mm", "angle": "rad"},
        "provenance": {"source": "unit-test", "revision": "fixture-1"},
        "nodes": [
            {
                "id": "base-profile", "operation": "sketch_profile",
                "parameters": {}, "depends_on": [], "references": [],
                "geometry": {
                    "plane": "Front Plane",
                    "profile": {"type": "rectangle", "width_mm": 40.0,
                                "height_mm": 20.0, "center_mm": [0.0, 0.0]},
                },
                "provenance": {"source": "test"},
            },
            {
                "id": "base-extrude", "operation": "extrude",
                "parameters": {"depth": {"value": 10.0, "unit": "mm"}},
                "depends_on": ["base-profile"], "references": [],
                "provenance": {"source": "test"},
            },
        ],
    }


def approval_context():
    return {
        "approval": {"approved": True, "approval_ref": "approval://fixture",
                     "reviewer": "reviewer", "plan_fingerprint": "sha256:plan"},
        "workflow_context": {
            "run_id": "RUN-G2", "task_id": "TASK-G2", "attempt_id": "ATT-G2",
            "attempt_number": 1, "worker_id": "worker-g2",
            "input_fingerprint": "sha256:input",
        },
    }


class FeatureGraphG2ValidationTests(unittest.TestCase):
    def setUp(self):
        self.validator = FeatureGraphValidator()

    def test_rectangle_profile_and_extrude_are_normalized(self):
        graph = valid_graph()
        result = self.validator.validate(graph)
        self.assertEqual(result["topological_order"], ["base-profile", "base-extrude"])
        plan = FeatureGraphPlanner(self.validator).plan(graph)
        self.assertEqual(plan["steps"][0]["geometry"]["profile"]["type"], "rectangle")
        self.assertEqual(plan["steps"][1]["operation"], "extrude")

    def test_circle_profile_is_supported(self):
        graph = valid_graph()
        graph["nodes"][0]["geometry"]["profile"] = {
            "type": "circle", "diameter_mm": 12.0, "center_mm": [2.0, 3.0],
        }
        self.assertEqual(
            self.validator.validate(graph)["graph"]["nodes"][0]["geometry"]["profile"]["type"],
            "circle",
        )

    def test_rejects_unsupported_plane(self):
        graph = valid_graph()
        graph["nodes"][0]["geometry"]["plane"] = "Face<1>"
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_SKETCH_PLANE_UNSUPPORTED")

    def test_rejects_nonpositive_profile_dimension(self):
        graph = valid_graph()
        graph["nodes"][0]["geometry"]["profile"]["width_mm"] = 0
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_PROFILE_DIMENSION_INVALID")

    def test_rejects_extrude_without_sketch_dependency(self):
        graph = valid_graph()
        graph["nodes"][1]["depends_on"] = []
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_PROFILE_DEPENDENCY_REQUIRED")

    def test_rejects_geometry_on_non_sketch_node(self):
        graph = valid_graph()
        graph["nodes"][1]["geometry"] = {"plane": "Top Plane"}
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_GEOMETRY_NOT_ALLOWED")


class FeatureGraphWorkerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.graph_path = os.path.join(self.root, "graph.json")
        self.template_path = os.path.join(self.root, "part.prtdot")
        self.output_path = os.path.join(self.root, "output.SLDPRT")
        with open(self.graph_path, "w", encoding="utf-8") as handle:
            json.dump(valid_graph(), handle)
        with open(self.template_path, "wb") as handle:
            handle.write(b"template-fixture")

    def tearDown(self):
        self.temp.cleanup()

    def payload(self):
        payload = approval_context()
        payload.update({
            "graph_path": self.graph_path,
            "part_template_path": self.template_path,
            "output_path": self.output_path,
            "allowed_roots": [self.root],
        })
        return payload

    def test_valid_payload_is_accepted_and_windows_gate_is_explicit(self):
        validated = solidworks_worker._validate_feature_graph_payload(self.payload())
        self.assertEqual(validated[0], self.graph_path)
        if os.name != "nt":
            status, result, error = solidworks_worker._run_feature_graph_part(self.payload())
            self.assertEqual(status, "BLOCKED")
            self.assertEqual(error["code"], "SOLIDWORKS_WINDOWS_REQUIRED")

    def test_rejects_graph_path_escape(self):
        outside = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        outside.close()
        try:
            payload = self.payload()
            payload["graph_path"] = outside.name
            with self.assertRaises(ValueError):
                solidworks_worker._validate_feature_graph_payload(payload)
        finally:
            os.unlink(outside.name)

    def test_rejects_unsupported_feature_operation_before_com(self):
        graph = valid_graph()
        graph["nodes"].append({
            "id": "fillet-1", "operation": "fillet",
            "parameters": {"radius": {"value": 1.0, "unit": "mm"}},
            "depends_on": ["base-extrude"], "references": [],
            "provenance": {"source": "test"},
        })
        with open(self.graph_path, "w", encoding="utf-8") as handle:
            json.dump(graph, handle)
        with self.assertRaises(ValueError) as caught:
            solidworks_worker._validate_feature_graph_payload(self.payload())
        self.assertIn("fillet", str(caught.exception))

    def test_rejects_existing_output(self):
        with open(self.output_path, "wb") as handle:
            handle.write(b"do-not-overwrite")
        with self.assertRaises(ValueError):
            solidworks_worker._validate_feature_graph_payload(self.payload())

    def test_rejects_missing_approval(self):
        payload = self.payload()
        payload.pop("approval")
        with self.assertRaises(ValueError):
            solidworks_worker._validate_feature_graph_payload(payload)


if __name__ == "__main__":
    unittest.main()
