from __future__ import absolute_import
import hashlib
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.baseline_snapshot import (
    BaselineSnapshotError, create_baseline_snapshot, verify_baseline_snapshot,
)
import solidworks_worker


class BaselineSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.part = os.path.join(self.root, "part.SLDPRT")
        with open(self.part, "wb") as stream:
            stream.write(b"part-v1")
        self.artifacts = [{"artifact_id": "part-A", "role": "NATIVE_PART",
                           "component_id": "A", "path": self.part,
                           "sha256": "sha256:" + hashlib.sha256(b"part-v1").hexdigest()}]

    def tearDown(self):
        self.temp.cleanup()

    def snapshot(self):
        return create_baseline_snapshot(
            "PROJECT-1", "REV-A", {"input": "fixture"},
            {"components": [{"component_id": "A"}]},
            {"nodes": [{"component_id": "A"}]}, {"A": []},
            self.artifacts, [self.root],
        )

    def test_snapshot_is_fingerprinted_and_verifiable(self):
        snapshot = self.snapshot()
        self.assertTrue(verify_baseline_snapshot(snapshot, [self.root]))
        self.assertEqual(snapshot["execution_state"], "BASELINE_FROZEN_CANDIDATE")

    def test_artifact_hash_drift_rejected_at_creation(self):
        self.artifacts[0]["sha256"] = "sha256:stale"
        with self.assertRaises(BaselineSnapshotError):
            self.snapshot()

    def test_artifact_change_after_snapshot_rejected(self):
        snapshot = self.snapshot()
        with open(self.part, "wb") as stream:
            stream.write(b"part-v2")
        with self.assertRaises(BaselineSnapshotError):
            verify_baseline_snapshot(snapshot, [self.root])

    def test_artifact_path_escape_rejected(self):
        with tempfile.TemporaryDirectory() as outside:
            path = os.path.join(outside, "external.sldprt")
            with open(path, "wb") as stream:
                stream.write(b"external")
            self.artifacts[0]["path"] = path
            self.artifacts[0]["sha256"] = "sha256:" + hashlib.sha256(b"external").hexdigest()
            with self.assertRaises(BaselineSnapshotError):
                self.snapshot()

    def test_duplicate_artifact_ids_rejected(self):
        self.artifacts.append(dict(self.artifacts[0]))
        with self.assertRaises(BaselineSnapshotError):
            self.snapshot()

    def test_snapshot_tampering_rejected(self):
        snapshot = self.snapshot()
        snapshot["design_contract"]["components"].append({"component_id": "B"})
        with self.assertRaises(BaselineSnapshotError):
            verify_baseline_snapshot(snapshot, [self.root], verify_files=False)



    def test_worker_persists_baseline_candidate_without_cad_host(self):
        with tempfile.TemporaryDirectory() as directory:
            output = os.path.join(self.root, "baseline.json")
            status, result, error = solidworks_worker._run_baseline_snapshot({
                "allowed_roots": [self.root],
                "output_path": output,
                "project_id": "PROJECT-1",
                "revision_label": "REV-A",
                "design_input": {"input": "fixture"},
                "design_contract": {"components": [{"component_id": "A"}]},
                "feature_graph": {"nodes": [{"component_id": "A"}]},
                "dependency_graph": {"A": []},
                "artifacts": self.artifacts,
            })
            self.assertEqual(status, "SUCCEEDED")
            self.assertIsNone(error)
            self.assertFalse(result["cad_host_invoked"])
            self.assertTrue(os.path.isfile(output))
            self.assertTrue(verify_baseline_snapshot(result["baseline"], [self.root]))

if __name__ == "__main__":
    unittest.main()
