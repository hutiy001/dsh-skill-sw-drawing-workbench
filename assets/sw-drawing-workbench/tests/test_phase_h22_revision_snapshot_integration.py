from __future__ import absolute_import
import hashlib
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.baseline_snapshot import create_baseline_snapshot
from swwb_core.errors import WorkbenchError
from swwb_core.projects import ProjectManager
from swwb_core.revisions import RevisionManager
from swwb_core.store import WorkbenchStore
from swwb_core.protocol import stable_fingerprint


class RevisionSnapshotIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.store = WorkbenchStore(os.path.join(self.root, "state.sqlite3"))
        ProjectManager(self.store).create_project(
            "PROJECT-SNAP", "Snapshot fixture",
            os.path.join(self.root, "workspace"), initial_baseline={"initial": True},
        )
        self.part = os.path.join(self.root, "part.SLDPRT")
        with open(self.part, "wb") as stream:
            stream.write(b"part bytes")
        self.snapshot = create_baseline_snapshot(
            "PROJECT-SNAP", "REV-B",
            {"design": "fixture"}, {"components": [{"component_id": "A"}]},
            {"nodes": [{"component_id": "A"}]}, {"A": []},
            [{"artifact_id": "part-A", "role": "NATIVE_PART",
              "component_id": "A", "path": self.part,
              "sha256": "sha256:" + hashlib.sha256(b"part bytes").hexdigest()}],
            [self.root],
        )
        self.snapshot_path = os.path.join(self.root, "baseline.json")
        with open(self.snapshot_path, "w", encoding="utf-8") as stream:
            json.dump(self.snapshot, stream)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_verified_snapshot_creates_new_draft_revision(self):
        revision = RevisionManager(self.store).create_revision_from_snapshot(
            "PROJECT-SNAP", self.snapshot_path, [self.root],
            "New verified baseline", actor="test",
        )
        self.assertEqual(revision["status"], "DRAFT")
        self.assertEqual(revision["baseline_fingerprint"], stable_fingerprint(self.snapshot))
        frozen = RevisionManager(self.store).freeze(revision["revision_id"], actor="test")
        self.assertEqual(frozen["status"], "FROZEN")

    def test_snapshot_for_another_project_rejected(self):
        with self.assertRaises(WorkbenchError):
            RevisionManager(self.store).create_revision_from_snapshot(
                "OTHER-PROJECT", self.snapshot_path, [self.root],
                "Wrong project", actor="test",
            )

    def test_artifact_drift_prevents_revision_creation(self):
        with open(self.part, "wb") as stream:
            stream.write(b"changed part")
        with self.assertRaises(WorkbenchError):
            RevisionManager(self.store).create_revision_from_snapshot(
                "PROJECT-SNAP", self.snapshot_path, [self.root],
                "Stale artifact", actor="test",
            )


if __name__ == "__main__":
    unittest.main()
