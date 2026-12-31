"""Phase C integration tests for the local CAD asset intelligence service."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core import AssetLibrary, EvidenceBus, ProjectManager, WorkbenchStore
from swwb_core.errors import WorkbenchError
from swwb_core.schema_registry import SchemaRegistry
from swwb_core.protocol import stable_fingerprint


class PhaseCTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        self.store = WorkbenchStore(os.path.join(self.root, "state", "workbench.sqlite3"))
        self.project = ProjectManager(self.store).create_project(
            "PRJ-C", "Asset test project", self.root,
            initial_baseline={"units": "MM_N_S_KG", "asset_library": True},
        )
        self.revision = self.project["revision"]
        self.evidence = EvidenceBus(self.store)
        self.library = AssetLibrary(self.store, allowed_roots=[self.root])

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_file(self, name, content):
        path = os.path.join(self.root, name)
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            os.makedirs(parent)
        with open(path, "wb") as handle:
            handle.write(content if isinstance(content, bytes) else content.encode("utf-8"))
        return path

    def make_asset(self, asset_id, filename, content, status="UNVERIFIED",
                   name=None, license_ref=None):
        asset = self.library.register_asset(
            asset_id, name or asset_id, category="mechanical",
            asset_type="PART", lifecycle_status=status, license_ref=license_ref,
        )
        revision_id = asset_id + "-R1"
        revision = self.library.create_asset_revision(
            asset_id, revision_id, {"part_number": asset_id, "units": "mm"},
        )
        path = self.make_file(filename, content)
        file_row = self.library.register_physical_file(
            asset_id + "-FILE", revision_id, path,
        )
        return asset, revision, file_row

    def record_pass(self, evidence_id, check_id, result):
        return self.evidence.record(
            evidence_id, "PRJ-C", self.revision["revision_id"], check_id,
            "PASS", "independent-asset-verifier", "controlled-test", "phase-c-test",
            result,
        )

    def verify_asset(self, asset_id, license_evidence_id, validation_evidence_id):
        asset = self.store.get_row("assets", "asset_id", asset_id)
        files = self.store.connection.execute(
            "SELECT file_id,content_hash FROM physical_files "
            "WHERE asset_revision_id=? AND status IN ('ACTIVE','QUARANTINED') ORDER BY file_id",
            (asset["current_revision_id"],),
        ).fetchall()
        file_hashes = {row["file_id"]: row["content_hash"] for row in files}
        self.record_pass(
            license_evidence_id, "asset-license-review:" + asset_id,
            {"asset_id": asset_id, "license_ref": "LIC-TEST-" + asset_id,
             "derivatives_allowed": True},
        )
        self.record_pass(
            validation_evidence_id, "asset-validation:geometry",
            {"asset_id": asset_id, "asset_revision_id": asset["current_revision_id"],
             "physical_file_hashes": file_hashes, "geometry_valid": True},
        )
        return self.library.verify_asset(
            asset_id, license_evidence_id, [validation_evidence_id]
        )

    def test_one_logical_asset_can_have_multiple_physical_formats(self):
        self.library.register_asset(
            "ASSET-MOTOR", "Motor", category="actuator", asset_type="PART",
            lifecycle_status="UNVERIFIED",
        )
        revision = self.library.create_asset_revision(
            "ASSET-MOTOR", "ASSET-MOTOR-R1", {"part_number": "MTR-001"},
        )
        native = self.make_file("motor.SLDPRT", "native-cad-bytes")
        neutral = self.make_file("motor.step", "neutral-cad-bytes")
        self.library.register_physical_file("FILE-MOTOR-SW", revision["asset_revision_id"], native)
        self.library.register_physical_file("FILE-MOTOR-STEP", revision["asset_revision_id"], neutral)
        result = self.library.search_assets("motor", include_unverified=True)
        self.assertEqual(len(result), 1)
        self.assertEqual({x["format"] for x in result[0]["physical_files"]}, {"SLDPRT", "STEP"})
        self.assertEqual(result[0]["asset_id"], "ASSET-MOTOR")

    def test_verified_status_requires_current_license_and_validation_evidence(self):
        with self.assertRaises(WorkbenchError):
            self.library.register_asset(
                "ASSET-FORGED", "Forged verified asset", lifecycle_status="VERIFIED",
                license_ref="invented",
            )
        self.make_asset("ASSET-VERIFIED", "verified.step", "verified geometry")
        asset = self.verify_asset("ASSET-VERIFIED", "EVD-LIC", "EVD-VAL")
        self.assertEqual(asset["lifecycle_status"], "VERIFIED")
        self.assertEqual(asset["license_ref"], "LIC-TEST-ASSET-VERIFIED")
        self.assertEqual(len(self.library.search_assets("verified")), 1)
        self.library.create_asset_revision(
            "ASSET-VERIFIED", "ASSET-VERIFIED-R2", {"changed": True},
        )
        self.assertEqual(
            self.store.get_row("assets", "asset_id", "ASSET-VERIFIED")["lifecycle_status"],
            "UNVERIFIED",
        )
        self.assertEqual(self.library.search_assets("verified"), [])

    def test_quarantined_legacy_asset_can_only_be_released_with_evidence(self):
        _, revision, file_row = self.make_asset(
            "ASSET-QUARANTINE", "quarantine.step", "quarantined",
            status="QUARANTINED",
        )
        self.assertEqual(file_row["status"], "QUARANTINED")
        verified = self.verify_asset("ASSET-QUARANTINE", "EVD-Q-LIC", "EVD-Q-VAL")
        self.assertEqual(verified["lifecycle_status"], "VERIFIED")
        self.assertEqual(
            self.store.get_row("physical_files", "file_id", file_row["file_id"])["status"],
            "ACTIVE",
        )

    def test_unverified_asset_cannot_be_used_without_explicit_exploration_flag(self):
        asset, revision, _ = self.make_asset("ASSET-CANDIDATE", "candidate.step", "candidate")
        with self.assertRaises(WorkbenchError):
            self.library.add_usage("PRJ-C", self.revision["revision_id"], revision["asset_revision_id"])
        self.library.add_usage(
            "PRJ-C", self.revision["revision_id"], revision["asset_revision_id"],
            allow_unverified=True,
        )

    def test_asset_paths_must_be_inside_explicitly_allowed_roots(self):
        _, revision, _ = self.make_asset("ASSET-PATH", "inside.step", "inside")
        outside_root = tempfile.mkdtemp()
        outside = os.path.join(outside_root, "outside.step")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("outside")
        try:
            with self.assertRaises(WorkbenchError):
                self.library.register_physical_file(
                    "FILE-OUTSIDE", revision["asset_revision_id"], outside,
                )
        finally:
            import shutil
            shutil.rmtree(outside_root)

    def test_geometry_and_interface_fingerprints_are_separate_and_evidence_bound(self):
        _, revision, _ = self.make_asset("ASSET-FP", "fingerprint.step", "geometry")
        geometry = self.library.record_fingerprint(
            "FP-GEO", revision["asset_revision_id"], "GEOMETRY",
            {"bbox_mm": [100.0, 50.0, 20.0], "volume_mm3": 10000.0,
             "surface_area_mm2": 2500.0, "solid_count": 1, "face_count": 42},
            source="CAD_ENGINE", confidence=0.95,
        )
        interface = self.library.record_fingerprint(
            "FP-IFACE", revision["asset_revision_id"], "INTERFACE",
            {"interfaces": [{"interface_id": "MOUNT-1", "type": "bolt-pattern",
                             "coordinate_system": "CS-MOUNT",
                             "hole_diameter_mm": 8.0, "pitch_mm": [40.0, 40.0]}]},
            source="CAD_ENGINE", confidence=0.9,
        )
        self.assertNotEqual(geometry["fingerprint_value"], interface["fingerprint_value"])
        self.record_pass(
            "EVD-FP", "asset-fingerprint:FP-GEO",
            {"fingerprint_id": "FP-GEO", "fingerprint_value": geometry["fingerprint_value"],
             "measured": True},
        )
        verified = self.library.verify_fingerprint("FP-GEO", "EVD-FP")
        self.assertEqual(verified["status"], "VERIFIED")
        self.assertEqual(
            self.store.get_row("asset_fingerprints", "fingerprint_id", "FP-IFACE")["status"],
            "UNVERIFIED",
        )

    def test_asset_dependency_cycle_is_rejected(self):
        _, rev_a, _ = self.make_asset("ASSET-A", "a.step", "a")
        _, rev_b, _ = self.make_asset("ASSET-B", "b.step", "b")
        self.library.add_dependency(rev_a["asset_revision_id"], rev_b["asset_revision_id"])
        with self.assertRaises(WorkbenchError):
            self.library.add_dependency(rev_b["asset_revision_id"], rev_a["asset_revision_id"])

    def test_changed_source_file_marks_dependency_closure_stale(self):
        _, rev_a, file_a = self.make_asset("ASSET-SOURCE", "source.step", "source-v1")
        _, rev_b, file_b = self.make_asset("ASSET-ASSEMBLY", "assembly.sldasm", "assembly-v1")
        self.library.add_dependency(rev_a["asset_revision_id"], rev_b["asset_revision_id"])
        with open(file_a["path"], "wb") as handle:
            handle.write(b"source-v2")
        result = self.library.refresh_physical_file(file_a["file_id"])
        self.assertTrue(result["changed"])
        self.assertEqual(set(result["stale_revision_ids"]),
                         {rev_a["asset_revision_id"], rev_b["asset_revision_id"]})
        self.assertEqual(self.store.get_row(
            "asset_revisions", "asset_revision_id", rev_a["asset_revision_id"]
        )["status"], "STALE")
        self.assertEqual(self.store.get_row(
            "asset_revisions", "asset_revision_id", rev_b["asset_revision_id"]
        )["status"], "STALE")
        self.assertEqual(self.store.get_row(
            "physical_files", "file_id", file_b["file_id"]
        )["status"], "STALE")

    def test_exact_file_hash_duplicates_are_reported_not_merged(self):
        self.make_asset("ASSET-DUP-1", "dup1.step", "identical bytes")
        self.make_asset("ASSET-DUP-2", "dup2.step", "identical bytes")
        duplicates = self.library.find_exact_duplicates()
        self.assertEqual(len(duplicates), 1)
        self.assertFalse(duplicates[0]["merge_recommended"])
        self.assertEqual(duplicates[0]["count"], 2)

    def test_legacy_index_migration_groups_formats_and_quarantines(self):
        legacy_root = os.path.join(self.root, "legacy")
        os.makedirs(os.path.join(legacy_root, "Motor"))
        with open(os.path.join(legacy_root, "Motor", "Motor.SLDPRT"), "wb") as handle:
            handle.write(b"native")
        with open(os.path.join(legacy_root, "Motor", "Motor.step"), "wb") as handle:
            handle.write(b"step")
        with open(os.path.join(legacy_root, "Motor", "Cover.SLDPRT"), "wb") as handle:
            handle.write(b"cover")
        index_path = os.path.join(self.root, "legacy-index.json")
        with open(index_path, "w", encoding="utf-8") as handle:
            json.dump({"count": 3, "items": [
                {"category": "Motor", "name": "Motor", "ext": "sldprt",
                 "rel_path": "Motor/Motor.SLDPRT"},
                {"category": "Motor", "name": "Motor", "ext": "step",
                 "rel_path": "Motor/Motor.step"},
                {"category": "Motor", "name": "Cover", "ext": "sldprt",
                 "rel_path": "Motor/Cover.SLDPRT"},
            ]}, handle)
        result = self.library.import_legacy_index(index_path, legacy_root)
        self.assertEqual(result["legacy_item_count"], 3)
        self.assertEqual(result["imported_assets"], 2)
        self.assertEqual(result["imported_files"], 3)
        assets = self.library.search_assets("", lifecycle_statuses=["QUARANTINED"])
        self.assertEqual(len(assets), 2)
        motor = [x for x in assets if x["name"] == "Motor"][0]
        self.assertEqual({x["format"] for x in motor["physical_files"]}, {"SLDPRT", "STEP"})
        self.assertEqual(self.library.search_assets("motor"), [])
        self.assertEqual(
            self.store.get_row("assets", "asset_id", motor["asset_id"])["lifecycle_status"],
            "QUARANTINED",
        )

    def test_legacy_index_rejects_path_traversal(self):
        legacy_root = os.path.join(self.root, "legacy-safe")
        os.makedirs(legacy_root)
        index_path = os.path.join(self.root, "unsafe-index.json")
        with open(index_path, "w", encoding="utf-8") as handle:
            json.dump({"items": [
                {"category": "bad", "name": "escape", "rel_path": "../outside.SLDPRT"},
                {"category": "bad", "name": "absolute", "rel_path": "/outside.SLDPRT"},
            ]}, handle)
        result = self.library.import_legacy_index(index_path, legacy_root)
        self.assertEqual(result["imported_assets"], 0)
        self.assertEqual(len(result["skipped"]), 2)

    def test_derivation_requires_complete_copy_map_rebind_and_validation(self):
        _, component_a, _ = self.make_asset("ASSET-COMP-A", "comp-a.step", "component-a")
        _, component_b, _ = self.make_asset("ASSET-COMP-B", "comp-b.step", "component-b")
        parent_asset = self.library.register_asset(
            "ASSET-PARENT-ASM", "Parent assembly", category="assembly",
            asset_type="ASSEMBLY", lifecycle_status="UNVERIFIED",
        )
        parent_revision = self.library.create_asset_revision(
            "ASSET-PARENT-ASM", "ASSET-PARENT-ASM-R1", {"assembly": "parent"},
        )
        self.library.register_physical_file(
            "FILE-PARENT-ASM", parent_revision["asset_revision_id"],
            self.make_file("parent.sldasm", "parent assembly bytes"),
        )
        self.library.add_dependency(component_a["asset_revision_id"],
                                    parent_revision["asset_revision_id"])
        self.library.add_dependency(component_b["asset_revision_id"],
                                    parent_revision["asset_revision_id"])
        self.verify_asset("ASSET-PARENT-ASM", "EVD-PARENT-LIC", "EVD-PARENT-VAL")

        plan = self.library.plan_derivation(
            "DER-001", parent_revision["asset_revision_id"],
            "ASSET-CHILD-ASM", "ASSET-CHILD-ASM-R1", "Derived assembly",
            {"operations": [{"type": "replace_component", "target": "COMP-A"}]},
            category="assembly",
        )
        child_a, child_a_rev, _ = self.make_asset(
            "ASSET-CHILD-A", "child-a.step", "component-a-copy"
        )
        child_b, child_b_rev, _ = self.make_asset(
            "ASSET-CHILD-B", "child-b.step", "component-b-copy"
        )
        child_root_file = self.make_file("child.sldasm", "derived assembly bytes")
        self.library.register_physical_file(
            "FILE-CHILD-ASM", plan["child_asset_revision_id"], child_root_file,
        )
        reference_map = {
            parent_revision["asset_revision_id"]: plan["child_asset_revision_id"],
            component_a["asset_revision_id"]: child_a_rev["asset_revision_id"],
            component_b["asset_revision_id"]: child_b_rev["asset_revision_id"],
        }
        map_fingerprint = stable_fingerprint(reference_map)
        self.record_pass("EVD-REBIND", "asset-reference-rebind",
                         {"derivation_id": "DER-001",
                          "child_asset_revision_id": plan["child_asset_revision_id"],
                          "reference_map_fingerprint": map_fingerprint,
                          "references_rebound": True})
        with self.assertRaises(WorkbenchError):
            self.library.record_derivation_mapping(
                "DER-001", {parent_revision["asset_revision_id"]:
                            plan["child_asset_revision_id"]}, "EVD-REBIND",
            )
        self.library.record_derivation_mapping("DER-001", reference_map, "EVD-REBIND")
        self.record_pass("EVD-DERIVE-VALID", "asset-derivation-validation",
                         {"derivation_id": "DER-001",
                          "child_asset_revision_id": plan["child_asset_revision_id"],
                          "reference_map_fingerprint": map_fingerprint,
                          "geometry_valid": True})
        completed = self.library.complete_derivation("DER-001", ["EVD-DERIVE-VALID"])
        self.assertEqual(completed["status"], "COMPLETE")
        self.assertEqual(
            self.store.get_row("assets", "asset_id", "ASSET-CHILD-ASM")["lifecycle_status"],
            "VERIFIED",
        )
        self.assertEqual(
            self.store.get_row("assets", "asset_id", "ASSET-PARENT-ASM")["lifecycle_status"],
            "VERIFIED",
        )
        self.assertNotEqual(
            self.store.get_row("asset_revisions", "asset_revision_id",
                               plan["child_asset_revision_id"])["asset_revision_id"],
            parent_revision["asset_revision_id"],
        )

    def test_derivation_rejects_source_hash_change_before_reference_mapping(self):
        _, parent_revision, _ = self.make_asset("ASSET-SOURCE-CHANGE", "source-change.step", "source-v1")
        plan = self.library.plan_derivation(
            "DER-SOURCE-CHANGE", parent_revision["asset_revision_id"],
            "ASSET-CHILD-SOURCE-CHANGE", "ASSET-CHILD-SOURCE-CHANGE-R1",
            "Derived source change", {"operations": [{"type": "parameter_change"}]},
        )
        child_file = self.make_file("child-source-change.step", "child")
        self.library.register_physical_file(
            "FILE-CHILD-SOURCE-CHANGE", plan["child_asset_revision_id"], child_file,
        )
        source_map = {parent_revision["asset_revision_id"]: plan["child_asset_revision_id"]}
        self.record_pass(
            "EVD-REBIND-SOURCE-CHANGE", "asset-reference-rebind",
            {"derivation_id": "DER-SOURCE-CHANGE",
             "child_asset_revision_id": plan["child_asset_revision_id"],
             "reference_map_fingerprint": stable_fingerprint(source_map),
             "references_rebound": True},
        )
        with open(os.path.join(self.root, "source-change.step"), "wb") as handle:
            handle.write(b"source-v2")
        with self.assertRaises(WorkbenchError):
            self.library.record_derivation_mapping(
                "DER-SOURCE-CHANGE", source_map, "EVD-REBIND-SOURCE-CHANGE",
            )

    def test_user_selected_library_root_preview_confirmation_and_incremental_scan(self):
        library_root = os.path.join(self.root, "user-model-library")
        os.makedirs(os.path.join(library_root, "Fasteners"))
        native = os.path.join(library_root, "Fasteners", "mount.SLDPRT")
        neutral = os.path.join(library_root, "Fasteners", "mount.step")
        assembly = os.path.join(library_root, "Fasteners", "mount.SLDASM")
        for path, payload in [(native, b"native-part"), (neutral, b"neutral-part"),
                              (assembly, b"native-assembly")]:
            with open(path, "wb") as handle:
                handle.write(payload)

        root = self.library.register_library_root(library_root, label="User CAD Library")
        self.assertEqual(root["label"], "User CAD Library")
        self.assertEqual(root["enabled"], 1)

        preview = self.library.preview_library_scan(root["root_id"])
        self.assertTrue(preview["read_only"])
        self.assertTrue(preview["requires_confirmation"])
        self.assertEqual(preview["file_count"], 3)
        self.assertEqual(preview["logical_asset_candidates"], 2)
        self.assertEqual(preview["by_format"], {"SLDASM": 1, "SLDPRT": 1, "STEP": 1})
        self.assertEqual(
            self.store.connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 0,
        )

        with self.assertRaises(WorkbenchError):
            self.library.scan_library_root(
                root["root_id"], confirm=False, preview_id=preview["preview_id"],
            )
        result = self.library.scan_library_root(
            root["root_id"], confirm=True, preview_id=preview["preview_id"],
        )
        with self.assertRaises(WorkbenchError):
            self.library.scan_library_root(
                root["root_id"], confirm=True, preview_id=preview["preview_id"],
            )
        self.assertEqual(result["imported_assets"], 2)
        self.assertEqual(result["imported_files"], 3)
        self.assertFalse(result["source_files_modified"])
        self.assertEqual(
            self.store.connection.execute(
                "SELECT COUNT(*) FROM assets WHERE lifecycle_status='QUARANTINED'"
            ).fetchone()[0], 2,
        )
        self.assertEqual(
            self.store.connection.execute(
                "SELECT COUNT(*) FROM physical_files WHERE status='QUARANTINED'"
            ).fetchone()[0], 3,
        )
        for path, expected in [(native, b"native-part"), (neutral, b"neutral-part"),
                               (assembly, b"native-assembly")]:
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), expected)

        second = AssetLibrary(self.store)
        self.assertIn(os.path.realpath(library_root), second.allowed_roots)
        incremental_preview = second.preview_library_scan(root["root_id"])
        incremental = second.scan_library_root(
            root["root_id"], confirm=True, preview_id=incremental_preview["preview_id"],
        )
        self.assertEqual(incremental["imported_assets"], 0)
        self.assertEqual(incremental["imported_files"], 0)
        self.assertEqual(incremental["unchanged_files"], 3)

        os.remove(neutral)
        third_preview = second.preview_library_scan(root["root_id"])
        third = second.scan_library_root(
            root["root_id"], confirm=True, preview_id=third_preview["preview_id"],
        )
        self.assertEqual(third["missing_files"], 1)
        missing = self.store.connection.execute(
            "SELECT status FROM physical_files WHERE path=?", (os.path.realpath(neutral),)
        ).fetchone()
        self.assertEqual(missing["status"], "MISSING")

    def test_scan_confirmation_is_bound_to_preview_manifest_and_preview_is_single_use(self):
        library_root = os.path.join(self.root, "preview-bound-library")
        os.makedirs(library_root)
        part_path = os.path.join(library_root, "bracket.step")
        with open(part_path, "wb") as handle:
            handle.write(b"before")
        root = self.library.register_library_root(library_root)
        preview = self.library.preview_library_scan(root["root_id"])
        self.assertTrue(preview["preview_id"].startswith("SCAN-"))
        with open(part_path, "wb") as handle:
            handle.write(b"after!")
        with self.assertRaises(WorkbenchError) as caught:
            self.library.scan_library_root(
                root["root_id"], confirm=True, preview_id=preview["preview_id"],
            )
        self.assertEqual(caught.exception.detail.code, "ASSET_SCAN_PREVIEW_STALE")
        refreshed = caught.exception.detail.details["new_preview"]
        self.assertNotEqual(refreshed["preview_id"], preview["preview_id"])
        self.assertEqual(
            self.store.get_row("library_scan_runs", "scan_id", preview["preview_id"])["status"],
            "FAILED",
        )
        result = self.library.scan_library_root(
            root["root_id"], confirm=True, preview_id=refreshed["preview_id"],
        )
        self.assertEqual(result["imported_files"], 1)
        with self.assertRaises(WorkbenchError):
            self.library.scan_library_root(
                root["root_id"], confirm=True, preview_id=refreshed["preview_id"],
            )

    def test_full_scan_detects_content_change_even_when_size_and_mtime_are_preserved(self):
        library_root = os.path.join(self.root, "full-scan-library")
        os.makedirs(library_root)
        part_path = os.path.join(library_root, "bracket.step")
        with open(part_path, "wb") as handle:
            handle.write(b"AAAA")
        root = self.library.register_library_root(library_root, scan_mode="FULL")
        first_preview = self.library.preview_library_scan(root["root_id"])
        first = self.library.scan_library_root(
            root["root_id"], confirm=True, preview_id=first_preview["preview_id"],
        )
        self.assertEqual(first["imported_files"], 1)
        file_row = self.store.connection.execute(
            "SELECT * FROM physical_files WHERE path=?", (os.path.realpath(part_path),)
        ).fetchone()
        original_stat = os.stat(part_path)
        with open(part_path, "wb") as handle:
            handle.write(b"BBBB")
        os.utime(part_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        second_preview = self.library.preview_library_scan(root["root_id"])
        second = self.library.scan_library_root(
            root["root_id"], confirm=True, preview_id=second_preview["preview_id"],
        )
        self.assertEqual(second["changed_files"], 1)
        updated = self.store.get_row("physical_files", "file_id", file_row["file_id"])
        self.assertEqual(updated["status"], "STALE")
        self.assertEqual(second["scan_mode"], "FULL")

    def test_library_root_can_move_while_preserving_asset_identity(self):
        original = os.path.join(self.root, "movable-library")
        moved = os.path.join(self.root, "moved-library")
        os.makedirs(original)
        part_path = os.path.join(original, "bracket.SLDPRT")
        with open(part_path, "wb") as handle:
            handle.write(b"bracket-native")
        root = self.library.register_library_root(original)
        initial_preview = self.library.preview_library_scan(root["root_id"])
        self.library.scan_library_root(
            root["root_id"], confirm=True, preview_id=initial_preview["preview_id"],
        )
        file_row = self.store.connection.execute(
            "SELECT * FROM physical_files WHERE path=?", (os.path.realpath(part_path),)
        ).fetchone()
        asset_id = self.store.get_row(
            "asset_revisions", "asset_revision_id", file_row["asset_revision_id"]
        )["asset_id"]
        os.rename(original, moved)
        result = self.library.update_library_root_path(root["root_id"], moved)
        self.assertEqual(result["rebound_files"], 1)
        new_path = os.path.realpath(os.path.join(moved, "bracket.SLDPRT"))
        updated_file = self.store.get_row("physical_files", "file_id", file_row["file_id"])
        self.assertEqual(updated_file["path"], new_path)
        self.assertEqual(updated_file["content_hash"], file_row["content_hash"])
        self.assertEqual(
            self.store.get_row("asset_revisions", "asset_revision_id",
                               file_row["asset_revision_id"])["asset_id"],
            asset_id,
        )
        self.assertNotIn(os.path.realpath(original), self.library.allowed_roots)
        self.assertIn(os.path.realpath(moved), self.library.allowed_roots)
        self.assertEqual(self.library.preview_library_scan(root["root_id"])["file_count"], 1)

    def test_multiple_library_roots_can_be_registered_and_disabled_without_deleting_assets(self):
        first = os.path.join(self.root, "library-one")
        second = os.path.join(self.root, "library-two")
        os.makedirs(first)
        os.makedirs(second)
        root_a = self.library.register_library_root(first)
        root_b = self.library.register_library_root(second)
        nested = os.path.join(first, "nested-library")
        os.makedirs(nested)
        with self.assertRaises(WorkbenchError):
            self.library.register_library_root(nested)
        self.assertNotIn(os.path.realpath(nested), self.library.allowed_roots)
        self.assertNotEqual(root_a["root_id"], root_b["root_id"])
        self.assertEqual(len(self.library.list_library_roots(include_disabled=False)), 2)
        disabled = self.library.set_library_root_enabled(root_a["root_id"], False)
        self.assertEqual(disabled["enabled"], 0)
        self.assertEqual(len(self.library.list_library_roots(include_disabled=False)), 1)
        self.assertEqual(len(self.library.list_library_roots(include_disabled=True)), 2)
        with self.assertRaises(WorkbenchError):
            self.library.preview_library_scan(root_a["root_id"])
        enabled = self.library.set_library_root_enabled(root_a["root_id"], True)
        self.assertEqual(enabled["enabled"], 1)

    def test_asset_library_cli_uses_per_user_database_by_default(self):
        library_root = os.path.join(self.root, "default-db-library")
        os.makedirs(library_root)
        with open(os.path.join(library_root, "sample.step"), "wb") as handle:
            handle.write(b"sample-geometry")
        appdata = os.path.join(self.root, "local-app-data")
        cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts",
                                           "asset_library.py"))
        env = os.environ.copy()
        env["LOCALAPPDATA"] = appdata
        env.pop("DSH_SW_WORKBENCH_HOME", None)
        status_before = subprocess.run(
            [sys.executable, cli, "setup-status"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=30, env=env,
        )
        self.assertEqual(status_before.returncode, 0, status_before.stderr)
        self.assertTrue(json.loads(status_before.stdout)["first_run_required"])
        result = subprocess.run(
            [sys.executable, cli, "root-add", "--path", library_root],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=30, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        root_data = json.loads(result.stdout)
        self.assertEqual(root_data["path"], os.path.realpath(library_root))
        preview_result = subprocess.run(
            [sys.executable, cli, "scan-preview", "--root-id", root_data["root_id"]],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=30, env=env,
        )
        self.assertEqual(preview_result.returncode, 0, preview_result.stderr)
        preview_data = json.loads(preview_result.stdout)
        self.assertTrue(preview_data["preview_id"])
        scan_result = subprocess.run(
            [sys.executable, cli, "scan", "--root-id", root_data["root_id"],
             "--preview-id", preview_data["preview_id"], "--confirm"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=30, env=env,
        )
        self.assertEqual(scan_result.returncode, 0, scan_result.stderr)
        self.assertEqual(json.loads(scan_result.stdout)["imported_files"], 1)
        status_after = subprocess.run(
            [sys.executable, cli, "setup-status"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=30, env=env,
        )
        self.assertEqual(status_after.returncode, 0, status_after.stderr)
        self.assertFalse(json.loads(status_after.stdout)["first_run_required"])
        database = os.path.join(appdata, "SWWorkbench", "state", "workbench.sqlite3")
        self.assertTrue(os.path.isfile(database))
        self.assertFalse(os.path.commonpath([os.path.realpath(library_root),
                                             os.path.realpath(database)]) ==
                         os.path.realpath(library_root))

    def test_asset_library_cli_migration_is_opt_in_and_backed_up(self):
        legacy_root = os.path.join(self.root, "cli-legacy")
        os.makedirs(legacy_root)
        with open(os.path.join(legacy_root, "gear.step"), "wb") as handle:
            handle.write(b"gear")
        index_path = os.path.join(self.root, "cli-index.json")
        with open(index_path, "w", encoding="utf-8") as handle:
            json.dump({"items": [
                {"category": "gear", "name": "gear", "rel_path": "gear.step"},
            ]}, handle)
        database = os.path.join(self.root, "cli-state", "asset-library.sqlite3")
        cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts",
                                           "asset_library.py"))
        command = [
            sys.executable, cli, "--db", database, "migrate-legacy",
            "--index", index_path, "--source-root", legacy_root,
        ]
        first = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               universal_newlines=True, timeout=30)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(first.stdout)["imported_assets"], 1)
        second = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=30)
        self.assertEqual(second.returncode, 0, second.stderr)
        second_result = json.loads(second.stdout)
        self.assertEqual(second_result["existing_assets"], 1)
        self.assertTrue(second_result["backup"])
        self.assertTrue(os.path.isfile(second_result["backup"]))

    def test_all_phase_c_schemas_are_registered_and_valid(self):
        schema_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "schemas"))
        registry = SchemaRegistry(schema_root)
        samples = {
            "asset.v1.json": {
                "asset_id": "AST-1", "scope": "LIBRARY", "asset_type": "PART",
                "name": "Bracket", "category": "mechanical",
                "lifecycle_status": "UNVERIFIED", "provenance": {}, "metadata": {},
            },
            "asset-revision.v1.json": {
                "asset_revision_id": "AST-1-R1", "asset_id": "AST-1",
                "revision_number": 1, "manifest": {}, "content_fingerprint": "sha256:abc",
                "status": "ACTIVE",
            },
            "physical-file.v1.json": {
                "file_id": "FILE-1", "asset_revision_id": "AST-1-R1",
                "format": "STEP", "file_role": "NEUTRAL", "path": "/library/bracket.step",
                "status": "ACTIVE", "metadata": {},
            },
            "asset-fingerprint.v1.json": {
                "fingerprint_id": "FP-1", "asset_revision_id": "AST-1-R1",
                "fingerprint_type": "GEOMETRY", "algorithm": "descriptor-v1",
                "fingerprint_value": "sha256:abc", "descriptor": {}, "units": "mm",
                "coordinate_system": "CS-WORLD", "source": "CAD_ENGINE",
                "confidence": 0.9, "status": "UNVERIFIED",
            },
            "asset-dependency.v1.json": {
                "upstream_revision_id": "AST-2-R1",
                "downstream_revision_id": "AST-1-R1", "relation": "contains",
            },
            "derivation.v1.json": {
                "derivation_id": "DER-1", "parent_asset_revision_id": "AST-1-R1",
                "child_asset_revision_id": "AST-1-R2", "operation_plan": {},
                "dependency_closure": ["AST-1-R1"], "source_hashes": {},
                "reference_map": {}, "validation_refs": [], "status": "PLANNED",
            },
        }
        for name, sample in samples.items():
            schema_id = registry.load(name)
            self.assertTrue(schema_id.startswith("swwb."))
            self.assertTrue(registry.validate(schema_id, sample), name)


if __name__ == "__main__":
    unittest.main()
