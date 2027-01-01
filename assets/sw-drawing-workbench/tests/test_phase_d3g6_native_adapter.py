"""Offline COM-double tests for the guarded SW2024 repair adapter."""
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.assembly_repair import RepairPlanError
from solidworks_repair_executor import SolidWorks2024RepairBackend


class FakeDimension:
    def __init__(self, value_m=0.012):
        self.value_m = value_m
    def GetSystemValue3(self, config, names):
        return self.value_m
    def SetSystemValue3(self, value_m, config, names):
        self.value_m = value_m
        return 0


class FakeDisplayDimension:
    def __init__(self, dimension):
        self.dimension = dimension
    def GetDimension(self):
        return self.dimension


class FakeMate:
    Type = 5
    def __init__(self, dimension):
        self.dimension = dimension
    def DisplayDimension2(self, index):
        if index != 0:
            raise ValueError("invalid dimension index")
        return FakeDisplayDimension(self.dimension)


class FakeMateFeature:
    Name = "Distance1"
    def __init__(self, dimension):
        self.mate = FakeMate(dimension)
    def GetTypeName2(self):
        return "MateDistance"
    def GetSpecificFeature2(self):
        return self.mate
    def GetNextSubFeature(self):
        return None


class FakeMateGroup:
    def __init__(self, feature):
        self.feature = feature
    def GetTypeName2(self):
        return "MateGroup"
    def GetFirstSubFeature(self):
        return self.feature
    def GetNextFeature(self):
        return None


class FakeConfiguration:
    Name = "Default"


class FakeConfigurationManager:
    ActiveConfiguration = FakeConfiguration()


class FakeComponent:
    Name2 = "part-1"
    def __init__(self, path):
        self.path = path
    def GetPathName(self):
        return self.path
    def GetChildren(self):
        return None


class FakeAssemblyDoc:
    pass


class FakeDoc:
    def __init__(self, path, dimension):
        self.path = path
        self.dimension = dimension
        self.FirstFeature = FakeMateGroup(FakeMateFeature(dimension))
        self.ConfigurationManager = FakeConfigurationManager()
        self.closed = False
    def GetType(self):
        return 2
    def GetPathName(self):
        return self.path
    def QueryInterface(self, interface):
        return FakeAssemblyDoc()
    def EditRebuild3(self):
        return True
    def ForceRebuild3(self, top_only):
        return True
    def Save3(self, options, errors, warnings):
        with open(self.path, "ab") as handle:
            handle.write(b"-saved")
        return (True, 0, 0)
    def GetTitle(self):
        return os.path.basename(self.path)


class FakeSW:
    def __init__(self, doc):
        self.doc = doc
    @property
    def IActiveDoc2(self):
        return self.doc
    def OpenDoc6(self, path, doc_type, options, config, errors, warnings):
        self.doc.path = path
        return self.doc
    def CloseDoc(self, title):
        self.doc.closed = True


class FakeNative:
    SW_DOC_ASSEMBLY = 2
    def __init__(self, doc, component_path):
        self.sw = FakeSW(doc)
        self.component = FakeComponent(component_path)
    def connect(self, visible=True):
        return self.sw, "create"
    @staticmethod
    def _prop(obj, name):
        try:
            value = getattr(obj, name)
            return value() if callable(value) else value
        except Exception:
            return None
    @staticmethod
    def activate_doc(sw, title):
        return True
    @staticmethod
    def doc_title(doc):
        return doc.GetTitle()
    @staticmethod
    def load_typelib():
        return type("TLB", (), {"IAssemblyDoc": FakeAssemblyDoc})
    def components(self, asm, doc=None):
        return [self.component]


class FakeQuality:
    @staticmethod
    def validate_saved_assembly(assembly_path, report_path):
        report = {"status": "PASS", "schema_version": "swwb.assembly-quality.v1",
                  "issues": [], "summary": {"error_count": 0, "warning_count": 0}}
        with open(report_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        return report


class SolidWorksRepairAdapterTests(unittest.TestCase):
    def _fixture(self, root):
        component_path = os.path.join(root, "part.SLDPRT")
        assembly_path = os.path.join(root, "copy.SLDASM")
        source_path = os.path.join(root, "source.SLDASM")
        report_path = os.path.join(root, "post-quality.json")
        with open(component_path, "wb") as handle:
            handle.write(b"part")
        with open(assembly_path, "wb") as handle:
            handle.write(b"assembly")
        with open(source_path, "wb") as handle:
            handle.write(b"assembly")
        import hashlib
        with open(source_path, "rb") as handle:
            source_hash = "sha256:" + hashlib.sha256(handle.read()).hexdigest()
        dimension = FakeDimension()
        doc = FakeDoc(assembly_path, dimension)
        native = FakeNative(doc, component_path)
        backend = SolidWorks2024RepairBackend(
            [root], report_path, source_path, source_hash,
            native_module=native, quality_module=FakeQuality,
            windows_check=lambda: True,
        )
        return backend, assembly_path, report_path, doc, dimension

    def _proposal(self, **overrides):
        proposal = {
            "action": "ADJUST_MATE_DISTANCE",
            "issue_code": "MATE_FEATURE_ERROR",
            "target_feature": "Distance1",
            "configuration_name": "Default",
            "expected_current": "12.0 mm",
            "proposed_value": "12.5",
            "bounds": {"min": 11.0, "max": 13.0},
        }
        proposal.update(overrides)
        return proposal

    def test_distance_mate_adjustment_rebuild_save_and_g5_pass(self):
        with tempfile.TemporaryDirectory() as root:
            backend, assembly, report, doc, dimension = self._fixture(root)
            applied = backend.apply(assembly, [self._proposal()])
            self.assertEqual(applied["modified_mates"], ["Distance1"])
            self.assertAlmostEqual(dimension.value_m * 1000.0, 12.5, places=6)
            self.assertTrue(doc.closed)
            quality = backend.validate(assembly)
            self.assertEqual(quality["status"], "PASS")
            self.assertTrue(os.path.isfile(report))
            self.assertEqual(quality["artifact"]["assembly_sha256"], applied["sha256_after_edit"])

    def test_mate_suppression_is_disabled(self):
        with tempfile.TemporaryDirectory() as root:
            backend, assembly, _report, doc, _dimension = self._fixture(root)
            with self.assertRaises(RepairPlanError) as caught:
                backend.apply(assembly, [self._proposal(action="SUPPRESS_REDUNDANT_MATE")])
            self.assertEqual(caught.exception.code, "SW_REPAIR_ACTION_NOT_ENABLED_NATIVE")
            self.assertTrue(doc.closed)

    def test_wrong_configuration_is_rejected_before_edit(self):
        with tempfile.TemporaryDirectory() as root:
            backend, assembly, _report, _doc, dimension = self._fixture(root)
            with self.assertRaises(RepairPlanError) as caught:
                backend.apply(assembly, [self._proposal(configuration_name="Other")])
            self.assertEqual(caught.exception.code, "SW_REPAIR_CONFIGURATION_MISMATCH")
            self.assertAlmostEqual(dimension.value_m * 1000.0, 12.0, places=6)

    def test_stale_dimension_baseline_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            backend, assembly, _report, _doc, dimension = self._fixture(root)
            with self.assertRaises(RepairPlanError) as caught:
                backend.apply(assembly, [self._proposal(expected_current="10.0 mm")])
            self.assertEqual(caught.exception.code, "SW_REPAIR_DIMENSION_BASELINE_MISMATCH")
            self.assertAlmostEqual(dimension.value_m * 1000.0, 12.0, places=6)

    def test_out_of_bounds_value_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            backend, assembly, _report, _doc, dimension = self._fixture(root)
            with self.assertRaises(RepairPlanError) as caught:
                backend.apply(assembly, [self._proposal(proposed_value="20")])
            self.assertEqual(caught.exception.code, "SW_REPAIR_VALUE_OUT_OF_BOUNDS")
            self.assertAlmostEqual(dimension.value_m * 1000.0, 12.0, places=6)

    def test_duplicate_mate_names_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            backend, assembly, _report, _doc, _dimension = self._fixture(root)
            native = backend.native
            original = native.components
            with self.assertRaises(RepairPlanError):
                backend.apply(assembly, [
                    self._proposal(),
                    self._proposal(target_feature="Distance1"),
                ])

    def test_post_validation_must_pass(self):
        class FailingQuality:
            @staticmethod
            def validate_saved_assembly(assembly_path, report_path):
                report = {"status": "FAIL", "issues": [{"code": "GEOMETRIC_INTERFERENCE"}]}
                with open(report_path, "w", encoding="utf-8") as handle:
                    json.dump(report, handle)
                return report
        with tempfile.TemporaryDirectory() as root:
            backend, assembly, _report, _doc, _dimension = self._fixture(root)
            backend.quality = FailingQuality
            backend.apply(assembly, [self._proposal()])
            with self.assertRaises(RepairPlanError) as caught:
                backend.validate(assembly)
            self.assertEqual(caught.exception.code, "REPAIR_POST_VALIDATION_FAILED")


if __name__ == "__main__":
    unittest.main()
