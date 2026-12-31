"""D3-G2 strict Feature Graph geometry and worker-boundary tests."""
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.design_workflow import DesignWorkflowError, DesignWorkflowPlanner
from swwb_core.feature_graph import (
    FeatureGraphError, FeatureGraphPlanner, FeatureGraphValidator,
)
import solidworks_worker
import solidworks_feature_executor as native_executor
from swwb_core.geometry_validation import (
    GeometryValidationError, inspect_native_part, validate_geometry_metrics,
    write_evidence_report,
)


def valid_graph():
    return {
        "schema_version": "1.0",
        "graph_id": "g2-fixture",
        "units": {"length": "mm", "angle": "rad"},
        "provenance": {"source": "unit-test", "revision": "fixture-1"},
        "acceptance_criteria": {
            "solid_body_count": 1,
            "volume_mm3": {"min": 7999.0, "max": 8001.0},
            "bounding_box_mm": {
                "x": {"min": 39.9, "max": 40.1},
                "y": {"min": 19.9, "max": 20.1},
                "z": {"min": 9.9, "max": 10.1},
            },
            "face_count": 6,
            "required_feature_names": ["base-profile", "base-extrude"],
        },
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

    def test_legacy_graph_without_execution_geometry_remains_validatable(self):
        graph = valid_graph()
        graph["nodes"][0].pop("geometry")
        result = self.validator.validate(graph)
        self.assertEqual(result["topological_order"], ["base-profile", "base-extrude"])

    def test_rejects_geometry_on_non_sketch_node(self):
        graph = valid_graph()
        graph["nodes"][1]["geometry"] = {"plane": "Top Plane"}
        with self.assertRaises(FeatureGraphError) as caught:
            self.validator.validate(graph)
        self.assertEqual(caught.exception.code, "FEATURE_GRAPH_GEOMETRY_NOT_ALLOWED")


class DesignWorkflowNativeTaskTests(unittest.TestCase):
    def request(self, native_execution):
        component = {
            "component_id": "bracket", "name": "Bracket",
            "feature_graph": valid_graph(),
        }
        if native_execution is not None:
            component["native_execution"] = native_execution
        return {
            "design_id": "g2-design",
            "design_input": {
                "approval_status": "APPROVED",
                "requirements": [{"id": "R1", "text": "Create a native bracket"}],
            },
            "components": [component],
        }

    def test_planner_emits_worker_bound_native_part_task_when_paths_are_supplied(self):
        native = {
            "graph_path": "C:/work/bracket.graph.json",
            "part_template_path": "C:/templates/part.prtdot",
            "output_path": "C:/work/bracket.SLDPRT",
            "allowed_roots": ["C:/work", "C:/templates"],
        }
        plan = DesignWorkflowPlanner().plan(self.request(native))
        task = next(item for item in plan["tasks"]
                    if item["kind"] == "BUILD_FEATURE_GRAPH_PART")
        self.assertTrue(task["approval_required"])
        self.assertEqual(task["worker_request"]["operation"], "build_feature_graph_part")
        self.assertEqual(task["worker_request"]["payload"]["graph_path"], native["graph_path"])
        self.assertTrue(task["worker_request"]["payload"]["require_geometry_validation"])

    def test_planner_keeps_legacy_plan_only_route_without_native_paths(self):
        plan = DesignWorkflowPlanner().plan(self.request(None))
        kinds = [item["kind"] for item in plan["tasks"]]
        self.assertIn("EXECUTE_FEATURE_GRAPH", kinds)
        self.assertNotIn("BUILD_FEATURE_GRAPH_PART", kinds)

    def test_planner_rejects_native_execution_without_acceptance_criteria(self):
        request = self.request({
            "graph_path": "C:/work/bracket.graph.json",
            "part_template_path": "C:/templates/part.prtdot",
            "output_path": "C:/work/bracket.SLDPRT",
            "allowed_roots": ["C:/work", "C:/templates"],
        })
        request["components"][0]["feature_graph"].pop("acceptance_criteria")
        with self.assertRaises(DesignWorkflowError) as caught:
            DesignWorkflowPlanner().plan(request)
        self.assertEqual(caught.exception.code, "DESIGN_GEOMETRY_ACCEPTANCE_REQUIRED")

    def test_planner_rejects_incomplete_native_execution_paths(self):
        with self.assertRaises(DesignWorkflowError) as caught:
            DesignWorkflowPlanner().plan(self.request({"graph_path": "C:/work/graph.json"}))
        self.assertEqual(caught.exception.code, "DESIGN_NATIVE_EXECUTION_FIELDS_REQUIRED")


class _FakeFeature(object):
    def __init__(self):
        self.Name = "Sketch1"


class _FakeSketchManager(object):
    def __init__(self):
        self.calls = []
    def InsertSketch(self, value):
        self.calls.append(("InsertSketch", value))
    def CreateCenterRectangle(self, *args):
        self.calls.append(("CreateCenterRectangle", args))
        return object()
    def CreateCircleByRadius(self, *args):
        self.calls.append(("CreateCircleByRadius", args))
        return object()


class _FakeExtension(object):
    def __init__(self):
        self.selected = []
    def SelectByID2(self, *args):
        self.selected.append(args)
        return True


class _FakeFeatureManager(object):
    def __init__(self):
        self.calls = []
    def FeatureExtrusion2(self, *args):
        self.calls.append(("extrude", args))
        return _FakeFeature()
    def FeatureCut3(self, *args):
        self.calls.append(("cut", args))
        return _FakeFeature()


class _FakeNativeDoc(object):
    def __init__(self):
        self.SketchManager = _FakeSketchManager()
        self.Extension = _FakeExtension()
        self.FeatureManager = _FakeFeatureManager()
        self.clears = 0
        self.rebuilds = 0
    def ClearSelection2(self, value):
        self.clears += 1
    def FeatureByPositionReverse(self, index):
        return _FakeFeature()
    def ForceRebuild3(self, value):
        self.rebuilds += 1
        return True
    def EditRebuild3(self):
        return True


class NativeFeatureExecutorUnitTests(unittest.TestCase):
    def setUp(self):
        self.doc = _FakeNativeDoc()

    def test_rectangle_sketch_is_created_and_stably_named(self):
        node = {
            "id": "profile-main", "geometry": {
                "plane": "Front Plane",
                "profile": {"type": "rectangle", "width_mm": 40,
                            "height_mm": 20, "center_mm": [0, 0]},
            },
        }
        result = native_executor._create_sketch(self.doc, node)
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual(self.doc.SketchManager.calls[0][0], "InsertSketch")
        self.assertEqual(self.doc.SketchManager.calls[1][0], "CreateCenterRectangle")
        self.assertEqual(self.doc.SketchManager.calls[-1], ("InsertSketch", True))

    def test_circle_sketch_uses_mm_to_metre_conversion(self):
        node = {
            "id": "profile-round", "geometry": {
                "plane": "Top Plane",
                "profile": {"type": "circle", "diameter_mm": 20,
                            "center_mm": [0, 0]},
            },
        }
        native_executor._create_sketch(self.doc, node)
        call = next(item for item in self.doc.SketchManager.calls
                    if item[0] == "CreateCircleByRadius")
        self.assertAlmostEqual(call[1][-1], 0.01)

    def test_extrude_selects_named_sketch_and_converts_depth(self):
        node = {"id": "boss-main",
                "parameters": {"depth": {"value": 12, "unit": "mm"}}}
        result = native_executor._create_feature(
            self.doc, node, "extrude", "profile-main")
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual(self.doc.Extension.selected[0][0], "profile-main")
        args = self.doc.FeatureManager.calls[0][1]
        self.assertAlmostEqual(args[5], 0.012)
        self.assertEqual(self.doc.rebuilds, 1)

    def test_cut_extrude_uses_native_cut_api(self):
        node = {"id": "cut-main",
                "parameters": {"depth": {"value": 5, "unit": "mm"}}}
        result = native_executor._create_feature(
            self.doc, node, "cut_extrude", "profile-cut")
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual(self.doc.FeatureManager.calls[0][0], "cut")
        self.assertEqual(self.doc.Extension.selected[0][0], "profile-cut")

class GeometryAcceptanceTests(unittest.TestCase):
    def test_acceptance_criteria_are_normalized_into_graph_and_plan(self):
        graph = valid_graph()
        validated = FeatureGraphValidator().validate(graph)
        self.assertEqual(validated["graph"]["acceptance_criteria"]["solid_body_count"], 1)
        plan = FeatureGraphPlanner().plan(graph)
        self.assertEqual(plan["acceptance_criteria"]["face_count"], 6)

    def test_geometry_metrics_pass_within_all_expected_bounds(self):
        criteria = valid_graph()["acceptance_criteria"]
        metrics = {
            "solid_body_count": 1, "volume_mm3": 8000.0,
            "bounding_box_mm": {"x": 40.0, "y": 20.0, "z": 10.0},
            "face_count": 6,
            "feature_names": ["base-profile", "base-extrude"],
        }
        result = validate_geometry_metrics(criteria, metrics)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(len(result["failures"]), 0)

    def test_missing_required_metric_fails_closed(self):
        result = validate_geometry_metrics(
            {"volume_mm3": {"min": 1.0}},
            {"solid_body_count": 1},
        )
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["checks"][0]["status"], "UNAVAILABLE")

    def test_out_of_range_bbox_and_missing_feature_fail(self):
        criteria = {"bounding_box_mm": {
            "x": {"min": 39, "max": 41},
            "y": {"min": 19, "max": 21},
            "z": {"min": 9, "max": 11},
        }, "required_feature_names": ["boss-1"]}
        metrics = {"bounding_box_mm": {"x": 42, "y": 20, "z": 10},
                   "feature_names": []}
        result = validate_geometry_metrics(criteria, metrics)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(len(result["failures"]), 2)

    def test_invalid_criteria_rejected(self):
        with self.assertRaises(GeometryValidationError):
            validate_geometry_metrics(
                {"bounding_box_mm": {"x": {"min": 1}, "y": {"min": 1}}},
                {},
            )

    def test_evidence_report_is_atomic_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "part.validation.json")
            result = write_evidence_report(path, {"status": "PASS"})
            self.assertTrue(os.path.isfile(path))
            self.assertTrue(result["sha256"].startswith("sha256:"))
            with self.assertRaises(IOError):
                write_evidence_report(path, {"status": "FAIL"})

    def test_native_inspector_does_not_claim_partial_bbox_or_unknown_solid_state(self):
        class Body:
            def GetVolume(self):
                return 0.000008
            def GetBodyBox(self):
                return [0, 0, 0, 0.04, 0.02, 0.01]
        class Doc:
            pass
        class FakeNative:
            @staticmethod
            def _bodies(doc):
                return [Body(), object()]
            @staticmethod
            def _faces(body):
                return iter([])
            @staticmethod
            def _walk_features(doc):
                return []
        metrics = inspect_native_part(Doc(), FakeNative)
        self.assertIsNone(metrics["solid_body_count"])
        self.assertIsNone(metrics["bounding_box_mm"])

    def test_native_inspector_converts_body_volume_and_bbox_units(self):
        class Face:
            pass
        class Body:
            def IsSolid(self):
                return True
            def GetVolume(self):
                return 0.000008
            def GetBodyBox(self):
                return [0, 0, 0, 0.04, 0.02, 0.01]
        class Feature:
            Name = "base-extrude"
        class Doc:
            pass
        class FakeNative:
            @staticmethod
            def _bodies(doc):
                return [Body()]
            @staticmethod
            def _faces(body):
                return iter([Face()] * 6)
            @staticmethod
            def _walk_features(doc):
                return [("Boss", Feature(), None)]
        metrics = inspect_native_part(Doc(), FakeNative)
        self.assertEqual(metrics["solid_body_count"], 1)
        self.assertEqual(metrics["face_count"], 6)
        self.assertAlmostEqual(metrics["volume_mm3"], 8000.0)
        self.assertAlmostEqual(metrics["bounding_box_mm"]["x"], 40.0)
        self.assertIn("base-extrude", metrics["feature_names"])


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
        self.assertEqual(os.path.normcase(validated[0]), os.path.normcase(os.path.realpath(self.graph_path)))
        self.assertFalse(validated[-1])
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

    def test_rejects_extrude_without_explicit_sketch_dependency_before_com(self):
        graph = valid_graph()
        graph["nodes"][1]["depends_on"] = []
        with open(self.graph_path, "w", encoding="utf-8") as handle:
            json.dump(graph, handle)
        with self.assertRaises(ValueError) as caught:
            solidworks_worker._validate_feature_graph_payload(self.payload())
        self.assertIn("exactly one sketch_profile", str(caught.exception))

    def test_rejects_legacy_sketch_without_execution_geometry_before_com(self):
        graph = valid_graph()
        graph["nodes"][0].pop("geometry")
        with open(self.graph_path, "w", encoding="utf-8") as handle:
            json.dump(graph, handle)
        with self.assertRaises(ValueError) as caught:
            solidworks_worker._validate_feature_graph_payload(self.payload())
        self.assertIn("explicit sketch_profile.geometry", str(caught.exception))

    def test_rejects_unconsumed_sketch_profile_before_com(self):
        graph = valid_graph()
        graph["nodes"].append({
            "id": "unused-profile", "operation": "sketch_profile",
            "parameters": {}, "depends_on": [], "references": [],
            "geometry": {"plane": "Top Plane",
                         "profile": {"type": "circle", "diameter_mm": 5}},
            "provenance": {"source": "test"},
        })
        with open(self.graph_path, "w", encoding="utf-8") as handle:
            json.dump(graph, handle)
        with self.assertRaises(ValueError) as caught:
            solidworks_worker._validate_feature_graph_payload(self.payload())
        self.assertIn("consumed by exactly one", str(caught.exception))

    def test_rejects_existing_output(self):
        with open(self.output_path, "wb") as handle:
            handle.write(b"do-not-overwrite")
        with self.assertRaises(ValueError):
            solidworks_worker._validate_feature_graph_payload(self.payload())

    def test_g3_requires_acceptance_criteria_when_flagged(self):
        graph = valid_graph()
        graph.pop("acceptance_criteria")
        with open(self.graph_path, "w", encoding="utf-8") as handle:
            json.dump(graph, handle)
        payload = self.payload()
        payload["require_geometry_validation"] = True
        with self.assertRaises(ValueError) as caught:
            solidworks_worker._validate_feature_graph_payload(payload)
        self.assertIn("acceptance_criteria", str(caught.exception))

    def test_rejects_missing_approval(self):
        payload = self.payload()
        payload.pop("approval")
        with self.assertRaises(ValueError):
            solidworks_worker._validate_feature_graph_payload(payload)


if __name__ == "__main__":
    unittest.main()
