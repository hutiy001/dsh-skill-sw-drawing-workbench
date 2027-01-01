"""Phase B integration tests: project/revision/artifact/evidence/STALE graph."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core import (
    ArtifactRegistry, DependencyGraph, EvidenceBus, ProjectManager,
    RevisionManager, WorkbenchStore,
)
from swwb_core.errors import WorkbenchError
from swwb_core.schema_registry import SchemaRegistry


class PhaseBTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.store = WorkbenchStore(os.path.join(self.root, "state", "workbench.sqlite3"))
        self.projects = ProjectManager(self.store)
        self.artifacts = ArtifactRegistry(self.store)
        self.evidence = EvidenceBus(self.store)
        self.graph = DependencyGraph(self.store)
        created = self.projects.create_project(
            "PRJ-001", "Test project", self.root,
            initial_baseline={"units": "MM_N_S_KG", "design_input": {"shaft_d": 20}},
        )
        self.project = created["project"]
        self.revision = created["revision"]

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_file(self, name, content):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def register_artifact(self, artifact_id, filename, content, dependencies=None,
                          project_id="PRJ-001", revision_id=None):
        return self.artifacts.register(
            artifact_id, project_id, revision_id or self.revision["revision_id"],
            "CAD_NATIVE", self.make_file(filename, content), "unit-test",
            dependencies=dependencies,
        )

    def test_project_and_initial_revision_created(self):
        self.assertEqual(self.project["project_id"], "PRJ-001")
        self.assertEqual(self.revision["status"], "DRAFT")
        self.assertTrue(self.revision["baseline_fingerprint"].startswith("sha256:"))
        self.assertEqual(self.projects.get_project("PRJ-001")["active_revision_id"],
                         self.revision["revision_id"])

    def test_revision_freeze_and_new_baseline(self):
        manager = RevisionManager(self.store)
        frozen = manager.freeze(self.revision["revision_id"])
        self.assertEqual(frozen["status"], "FROZEN")
        next_revision = manager.create_revision(
            "PRJ-001", {"units": "MM_N_S_KG", "design_input": {"shaft_d": 22}},
            "Shaft diameter changed", parent_revision_id=self.revision["revision_id"],
        )
        self.assertNotEqual(frozen["baseline_fingerprint"], next_revision["baseline_fingerprint"])
        self.assertEqual(manager.get_active("PRJ-001")["revision_id"],
                         next_revision["revision_id"])
        with self.assertRaises(WorkbenchError):
            manager.freeze("missing-revision")

    def test_artifact_hash_and_transitive_stale_propagation(self):
        source = self.register_artifact("ART-SOURCE", "source.txt", "diameter=20")
        derived = self.register_artifact(
            "ART-DERIVED", "derived.txt", "shaft model", dependencies=["ART-SOURCE"]
        )
        proof = self.evidence.record(
            "EVD-001", "PRJ-001", self.revision["revision_id"], "geometry-check",
            "PASS", "independent-verifier", "hash-and-geometry-check", "test-1",
            {"valid": True}, subject_artifact_id="ART-DERIVED",
            input_refs=["ART-SOURCE"],
        )
        self.assertEqual(proof["status"], "PASS")
        self.assertTrue(self.evidence.is_eligible(
            "EVD-001", "PRJ-001", self.revision["revision_id"]
        ))
        self.assertEqual(self.evidence.current_passes(
            "PRJ-001", self.revision["revision_id"]
        ), ["EVD-001"])

        self.make_file("source.txt", "diameter=22")
        refreshed = self.artifacts.refresh_hash("ART-SOURCE")
        self.assertTrue(refreshed["changed"])
        self.assertIn("ART-DERIVED", refreshed["stale_ids"])
        self.assertIn("EVD-001", refreshed["stale_ids"])
        self.assertEqual(self.store.get_row("artifacts", "artifact_id", "ART-DERIVED")["status"],
                         "STALE")
        self.assertEqual(self.store.get_row("evidence", "evidence_id", "EVD-001")["status"],
                         "STALE")
        self.assertFalse(self.evidence.is_eligible(
            "EVD-001", "PRJ-001", self.revision["revision_id"]
        ))
        self.assertEqual(self.evidence.current_passes(
            "PRJ-001", self.revision["revision_id"]
        ), [])

    def test_unchanged_artifact_does_not_invalidate_downstream(self):
        self.register_artifact("ART-SOURCE", "same.txt", "same")
        self.register_artifact("ART-DERIVED", "derived2.txt", "derived",
                               dependencies=["ART-SOURCE"])
        result = self.artifacts.refresh_hash("ART-SOURCE")
        self.assertFalse(result["changed"])
        self.assertEqual(result["stale_ids"], [])
        self.assertEqual(self.store.get_row("artifacts", "artifact_id", "ART-DERIVED")["status"],
                         "ACTIVE")

    def test_dependency_cycle_is_rejected(self):
        self.register_artifact("ART-A", "a.txt", "a")
        self.register_artifact("ART-B", "b.txt", "b", dependencies=["ART-A"])
        with self.assertRaises(WorkbenchError) as caught:
            self.graph.add_dependency("ART-B", "ART-A")
        self.assertEqual(caught.exception.to_dict()["code"], "DEPENDENCY_CYCLE")

    def test_cross_project_dependency_is_rejected(self):
        other = self.projects.create_project("PRJ-002", "Other", self.root)
        self.register_artifact("ART-A", "a.txt", "a")
        self.artifacts.register(
            "ART-OTHER", "PRJ-002", other["revision"]["revision_id"], "CAD_NATIVE",
            self.make_file("other.txt", "other"), "unit-test",
        )
        with self.assertRaises(WorkbenchError):
            self.graph.add_dependency("ART-A", "ART-OTHER")
        with self.assertRaises(WorkbenchError):
            self.register_artifact("ART-BAD", "bad.txt", "bad", dependencies=["ART-OTHER"])
        self.assertIsNone(self.store.get_row("artifacts", "artifact_id", "ART-BAD"))

    def test_evidence_cannot_inherit_a_failed_evidence_as_current_pass(self):
        self.register_artifact("ART-INPUT", "input.txt", "input")
        self.evidence.record(
            "EVD-FAIL", "PRJ-001", self.revision["revision_id"], "upstream-check",
            "FAIL", "verifier", "negative-test", "test-1", {"valid": False},
            subject_artifact_id="ART-INPUT",
        )
        self.evidence.record(
            "EVD-CLAIMED-PASS", "PRJ-001", self.revision["revision_id"], "downstream-check",
            "PASS", "verifier", "dependent-test", "test-1", {"valid": True},
            input_refs=["EVD-FAIL"],
        )
        self.assertFalse(self.evidence.is_eligible(
            "EVD-CLAIMED-PASS", "PRJ-001", self.revision["revision_id"]
        ))
        self.assertNotIn("EVD-CLAIMED-PASS", self.evidence.current_passes(
            "PRJ-001", self.revision["revision_id"]
        ))

    def test_evidence_from_old_revision_is_not_eligible_for_new_revision(self):
        self.register_artifact("ART-OLD", "old.txt", "old")
        self.evidence.record(
            "EVD-OLD", "PRJ-001", self.revision["revision_id"], "check",
            "PASS", "verifier", "method", "test-1", {"valid": True},
            subject_artifact_id="ART-OLD",
        )
        new_revision = RevisionManager(self.store).create_revision(
            "PRJ-001", {"design_input": {"shaft_d": 24}}, "new design input",
            parent_revision_id=self.revision["revision_id"],
        )
        self.assertFalse(self.evidence.is_eligible(
            "EVD-OLD", "PRJ-001", new_revision["revision_id"]
        ))

    def test_artifact_path_must_be_inside_project_workspace(self):
        outside = os.path.join(os.path.dirname(self.root), os.path.basename(self.root) + "-outside-artifact.txt")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("outside")
        try:
            with self.assertRaises(WorkbenchError):
                self.artifacts.register(
                    "ART-OUTSIDE", "PRJ-001", self.revision["revision_id"],
                    "CAD_NATIVE", outside, "unit-test",
                )
            self.assertIsNone(self.store.get_row("artifacts", "artifact_id", "ART-OUTSIDE"))
        finally:
            if os.path.exists(outside):
                os.remove(outside)

    def test_additive_migration_adds_evidence_input_fingerprints(self):
        legacy_db = os.path.join(self.root, "legacy.sqlite3")
        conn = sqlite3.connect(legacy_db)
        conn.execute("""
            CREATE TABLE evidence (
                evidence_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                revision_id TEXT NOT NULL,
                check_id TEXT NOT NULL,
                subject_artifact_id TEXT,
                subject_artifact_hash TEXT NOT NULL,
                baseline_fingerprint TEXT NOT NULL,
                status TEXT NOT NULL,
                producer TEXT NOT NULL,
                method TEXT NOT NULL,
                tool_version TEXT NOT NULL,
                result_json TEXT NOT NULL,
                input_refs_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                stale_reason TEXT
            )
        """)
        conn.commit()
        conn.close()
        migrated = WorkbenchStore(legacy_db)
        try:
            columns = {row["name"] for row in migrated.connection.execute(
                "PRAGMA table_info(evidence)"
            ).fetchall()}
            self.assertIn("input_fingerprints_json", columns)
        finally:
            migrated.close()

    def test_invalid_evidence_reference_does_not_create_partial_row(self):
        with self.assertRaises(WorkbenchError):
            self.evidence.record(
                "EVD-BAD", "PRJ-001", self.revision["revision_id"], "check",
                "PASS", "verifier", "method", "test-1", {"valid": True},
                input_refs=["DOES-NOT-EXIST"],
            )
        self.assertIsNone(self.store.get_row("evidence", "evidence_id", "EVD-BAD"))

    def test_event_log_records_project_revision_and_artifact_events(self):
        self.register_artifact("ART-LOG", "log.txt", "log")
        types = [row["event_type"] for row in self.store.list_events("PRJ-001")]
        self.assertIn("PROJECT_CREATED", types)
        self.assertIn("REVISION_CREATED", types)
        self.assertIn("ARTIFACT_REGISTERED", types)

    def test_phase_b_schemas_load_and_validate(self):
        schema_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "schemas"))
        registry = SchemaRegistry(schema_root)
        project_schema = registry.load("project.v1.json")
        project_manifest = json.loads(self.project["manifest_json"])
        self.assertEqual(project_schema, "swwb.project.v1")
        self.assertTrue(registry.validate(project_schema, project_manifest))

        revision_schema = registry.load("revision.v1.json")
        revision_payload = {
            "revision_id": self.revision["revision_id"],
            "project_id": self.revision["project_id"],
            "reason": self.revision["reason"],
            "status": self.revision["status"],
            "baseline_fingerprint": self.revision["baseline_fingerprint"],
            "baseline": json.loads(self.revision["baseline_json"]),
        }
        self.assertTrue(registry.validate(revision_schema, revision_payload))

        self.register_artifact("ART-SCHEMA", "schema.txt", "schema")
        artifact_schema = registry.load("artifact.v1.json")
        artifact = self.store.get_row("artifacts", "artifact_id", "ART-SCHEMA")
        artifact_payload = {
            "artifact_id": artifact["artifact_id"],
            "project_id": artifact["project_id"],
            "revision_id": artifact["revision_id"],
            "artifact_type": artifact["artifact_type"],
            "path": artifact["path"],
            "content_hash": artifact["content_hash"],
            "producer": artifact["producer"],
            "status": artifact["status"],
            "metadata": json.loads(artifact["metadata_json"]),
        }
        self.assertTrue(registry.validate(artifact_schema, artifact_payload))

        evidence_schema = registry.load("evidence.v1.json")
        evidence = self.evidence.record(
            "EVD-SCHEMA", "PRJ-001", self.revision["revision_id"], "schema-check",
            "PASS", "verifier", "schema-validation", "test-1", {"valid": True},
            subject_artifact_id="ART-SCHEMA",
        )
        evidence_payload = {
            "evidence_id": evidence["evidence_id"],
            "project_id": evidence["project_id"],
            "revision_id": evidence["revision_id"],
            "check_id": evidence["check_id"],
            "subject_artifact_id": evidence["subject_artifact_id"],
            "subject_artifact_hash": evidence["subject_artifact_hash"],
            "baseline_fingerprint": evidence["baseline_fingerprint"],
            "status": evidence["status"],
            "producer": evidence["producer"],
            "method": evidence["method"],
            "tool_version": evidence["tool_version"],
            "result": json.loads(evidence["result_json"]),
            "input_refs": json.loads(evidence["input_refs_json"]),
        }
        self.assertTrue(registry.validate(evidence_schema, evidence_payload))

        edge_schema = registry.load("dependency-edge.v1.json")
        self.assertTrue(registry.validate(edge_schema, {
            "upstream_id": "ART-SCHEMA", "downstream_id": "EVD-SCHEMA",
            "relation": "evidence_input",
        }))
        event_schema = registry.load("event.v1.json")
        self.assertTrue(registry.validate(event_schema, {
            "event_id": "EVT-TEST", "event_type": "TEST_EVENT",
            "project_id": "PRJ-001", "revision_id": self.revision["revision_id"],
            "actor": "test", "payload": {"ok": True},
        }))


if __name__ == "__main__":
    unittest.main()
