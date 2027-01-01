"""D3-G6 repair planner and transaction safety tests."""
import hashlib
import json
import os
import sys
import tempfile
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

from swwb_core.assembly_repair import (
    NativeRepairBackend, RepairPlanError, build_repair_plan,
    execute_repair_transaction,
)
from swwb_core.design_workflow import DesignWorkflowPlanner
import solidworks_worker


def quality(issues=None):
    return {
        "schema_version": "swwb.assembly-quality.v1",
        "status": "FAIL" if issues else "PASS",
        "summary": {"error_count": len(issues or []), "warning_count": 0},
        "issues": issues or [],
    }


def digest(path):
    with open(path, "rb") as handle:
        return "sha256:" + hashlib.sha256(handle.read()).hexdigest()


class RepairPlannerTests(unittest.TestCase):
    def test_interference_generates_manual_review_not_automatic_move(self):
        report = quality([{
            "severity": "ERROR", "code": "GEOMETRIC_INTERFERENCE",
            "components": ["housing-1", "shaft-1"], "volume_mm3": 10,
        }])
        plan = build_repair_plan(report, {
            "assembly_path": "assembly.SLDASM",
            "assembly_sha256": "sha256:baseline",
        })
        self.assertEqual(plan["execution_state"], "PLAN_ONLY")
        self.assertEqual(plan["proposals"], [])
        self.assertEqual(len(plan["manual_review"]), 1)
        self.assertIn("automatic movement is prohibited", plan["manual_review"][0]["reason"])

    def test_underconstrained_mechanism_is_not_locked_automatically(self):
        report = quality([{
            "severity": "WARNING", "code": "COMPONENT_UNDER_CONSTRAINED",
            "component": "slider-1",
        }])
        plan = build_repair_plan(report, {
            "assembly_path": "assembly.SLDASM", "assembly_sha256": "sha256:baseline",
        })
        self.assertEqual(plan["proposals"], [])
        self.assertIn("Mobility may be intentional", plan["manual_review"][0]["reason"])

    def test_engineer_reviewed_bounded_candidate_is_proposed_not_executed(self):
        report = quality([{
            "severity": "ERROR", "code": "MATE_FEATURE_ERROR",
            "feature": "Distance1", "error_code": 2,
        }])
        candidate = {
            "candidate_id": "candidate-01",
            "issue_index": 0,
            "action": "ADJUST_MATE_DISTANCE",
            "target_feature": "Distance1",
            "configuration_name": "Default",
            "expected_current": "12.0 mm",
            "proposed_value": "12.5",
            "bounds": {"min": 11.0, "max": 13.0},
            "rationale": "Approved clearance adjustment from interface drawing",
            "evidence_ref": "drawing:REV-C:detail-4",
            "baseline_hash": "sha256:baseline",
            "independent_engineer_review": True,
        }
        plan = build_repair_plan(report, {
            "assembly_path": "assembly.SLDASM",
            "assembly_sha256": "sha256:baseline",
            "policy": {"approved_candidates": [candidate]},
        })
        self.assertEqual(plan["proposals"][0]["state"], "PROPOSED_NOT_EXECUTED")
        self.assertTrue(plan["approval_required"])

    def test_candidate_without_independent_review_rejected(self):
        candidate = {
            "candidate_id": "candidate-01", "issue_index": 0,
            "action": "SUPPRESS_REDUNDANT_MATE", "target_feature": "Mate2",
            "expected_current": "unsuppressed", "proposed_value": "suppressed",
            "rationale": "review", "evidence_ref": "evidence:1",
            "baseline_hash": "sha256:baseline",
            "independent_engineer_review": False,
        }
        with self.assertRaises(RepairPlanError):
            build_repair_plan(quality([{"code": "COMPONENT_OVER_CONSTRAINED"}]), {
                "assembly_path": "assembly.SLDASM", "assembly_sha256": "sha256:baseline",
                "policy": {"approved_candidates": [candidate]},
            })

    def test_out_of_bounds_candidate_rejected(self):
        candidate = {
            "candidate_id": "candidate-01", "issue_index": 0,
            "action": "ADJUST_MATE_DISTANCE", "target_feature": "Distance1",
            "configuration_name": "Default",
            "expected_current": "12.0 mm", "proposed_value": "20",
            "bounds": {"min": 10, "max": 15},
            "rationale": "approved", "evidence_ref": "drawing:1",
            "baseline_hash": "sha256:baseline",
            "independent_engineer_review": True,
        }
        with self.assertRaises(RepairPlanError) as caught:
            build_repair_plan(quality([{"code": "MATE_FEATURE_ERROR"}]), {
                "assembly_path": "assembly.SLDASM", "assembly_sha256": "sha256:baseline",
                "policy": {"approved_candidates": [candidate]},
            })
        self.assertEqual(caught.exception.code, "REPAIR_VALUE_OUT_OF_BOUNDS")

    def test_unsupported_repair_action_rejected(self):
        candidate = {
            "candidate_id": "candidate-01", "issue_index": 0,
            "action": "MOVE_COMPONENT", "target_feature": "shaft-1",
            "expected_current": "0,0,0", "proposed_value": "1,0,0",
            "rationale": "move", "evidence_ref": "evidence:1",
            "baseline_hash": "sha256:baseline",
            "independent_engineer_review": True,
        }
        with self.assertRaises(RepairPlanError):
            build_repair_plan(quality([{"code": "GEOMETRIC_INTERFERENCE"}]), {
                "assembly_path": "assembly.SLDASM", "assembly_sha256": "sha256:baseline",
                "policy": {"approved_candidates": [candidate]},
            })


class RepairTransactionTests(unittest.TestCase):
    def _plan(self, source):
        return build_repair_plan(quality([{"code": "MATE_FEATURE_ERROR"}]), {
            "assembly_path": source, "assembly_sha256": digest(source),
            "policy": {"approved_candidates": []},
        })

    def test_missing_native_backend_fails_closed_and_rolls_back_copy(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "source.SLDASM")
            output = os.path.join(root, "repaired.SLDASM")
            with open(source, "wb") as handle:
                handle.write(b"original-assembly")
            plan = self._plan(source)
            approval = {"approved": True, "plan_fingerprint": plan["plan_fingerprint"],
                        "independent_engineer": True}
            with self.assertRaises(RepairPlanError) as caught:
                execute_repair_transaction(plan, approval, source, output, NativeRepairBackend())
            self.assertEqual(caught.exception.code, "SOLIDWORKS_REPAIR_BACKEND_UNAVAILABLE")
            self.assertFalse(os.path.exists(output))
            self.assertEqual(digest(source), plan["baseline_assembly_sha256"])

    def test_approval_must_match_exact_plan(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "source.SLDASM")
            with open(source, "wb") as handle:
                handle.write(b"original")
            plan = self._plan(source)
            approval = {"approved": True, "plan_fingerprint": "sha256:wrong",
                        "independent_engineer": True}
            with self.assertRaises(RepairPlanError) as caught:
                execute_repair_transaction(plan, approval, source,
                                            os.path.join(root, "copy.SLDASM"), object())
            self.assertEqual(caught.exception.code, "REPAIR_APPROVAL_PLAN_MISMATCH")

    def test_plan_content_tampering_invalidates_fingerprint(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "source.SLDASM")
            with open(source, "wb") as handle:
                handle.write(b"original")
            plan = self._plan(source)
            plan["manual_review"].append({"issue_index": 0, "reason": "tampered"})
            approval = {"approved": True, "plan_fingerprint": plan["plan_fingerprint"],
                        "independent_engineer": True}
            with self.assertRaises(RepairPlanError) as caught:
                execute_repair_transaction(plan, approval, source,
                                            os.path.join(root, "copy.SLDASM"), object())
            self.assertEqual(caught.exception.code, "REPAIR_PLAN_FINGERPRINT_INVALID")

    def test_source_hash_drift_blocks_repair(self):
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "source.SLDASM")
            with open(source, "wb") as handle:
                handle.write(b"before")
            plan = self._plan(source)
            with open(source, "wb") as handle:
                handle.write(b"after")
            approval = {"approved": True, "plan_fingerprint": plan["plan_fingerprint"],
                        "independent_engineer": True}
            with self.assertRaises(RepairPlanError) as caught:
                execute_repair_transaction(plan, approval, source,
                                            os.path.join(root, "copy.SLDASM"), object())
            self.assertEqual(caught.exception.code, "REPAIR_BASELINE_MISMATCH")

    def test_failed_post_validation_deletes_derived_copy(self):
        class Backend:
            def apply(self, path, proposals):
                with open(path, "ab") as handle:
                    handle.write(b"-modified")
            def validate(self, path):
                return {"status": "FAIL"}
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "source.SLDASM")
            output = os.path.join(root, "copy.SLDASM")
            with open(source, "wb") as handle:
                handle.write(b"original")
            plan = self._plan(source)
            approval = {"approved": True, "plan_fingerprint": plan["plan_fingerprint"],
                        "independent_engineer": True}
            with self.assertRaises(RepairPlanError) as caught:
                execute_repair_transaction(plan, approval, source, output, Backend())
            self.assertEqual(caught.exception.code, "REPAIR_POST_VALIDATION_FAILED")
            self.assertFalse(os.path.exists(output))
            self.assertEqual(digest(source), plan["baseline_assembly_sha256"])


class RepairWorkerPreflightTests(unittest.TestCase):
    def test_planner_requires_paths_inside_roots_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as root:
            assembly = os.path.join(root, "assembly.SLDASM")
            report = os.path.join(root, "quality.json")
            with open(assembly, "wb") as handle:
                handle.write(b"assembly")
            with open(report, "w", encoding="utf-8") as handle:
                json.dump(quality(), handle)
            payload = {
                "assembly_path": assembly, "quality_report_path": report,
                "output_path": os.path.join(root, "review", "repair.json"),
                "allowed_roots": [root], "policy": {},
            }
            validated = solidworks_worker._validate_repair_plan_payload(payload)
            self.assertEqual(os.path.normcase(os.path.realpath(validated[0])),
                             os.path.normcase(os.path.realpath(assembly)))
            os.makedirs(os.path.dirname(payload["output_path"]))
            with open(payload["output_path"], "w") as handle:
                handle.write("{}")
            with self.assertRaises(ValueError):
                solidworks_worker._validate_repair_plan_payload(payload)


class G6WorkflowPlanTests(unittest.TestCase):
    def test_g6_plan_task_follows_g5_and_is_non_mutating(self):
        with tempfile.TemporaryDirectory() as root:
            recipe_path = os.path.join(root, "assembly_recipe.json")
            output_path = os.path.join(root, "run-01", "assembly.SLDASM")
            request = {
                "design_id": "g6-assembly",
                "design_input": {
                    "approval_status": "APPROVED",
                    "requirements": [{"id": "R1", "text": "Build, verify and diagnose assembly"}],
                },
                "components": [{"component_id": "base", "name": "Base", "depends_on": []}],
                "assembly_execution": {
                    "recipe_path": recipe_path, "output_path": output_path,
                    "allowed_roots": [root],
                },
            }
            plan = DesignWorkflowPlanner().plan(request)
            tasks = {item["task_id"]: item for item in plan["tasks"]}
            g5 = tasks[plan["assembly"]["quality_task_id"]]
            g6 = tasks[plan["assembly"]["repair_plan_task_id"]]
            self.assertEqual(g6["kind"], "PLAN_ASSEMBLY_REPAIRS")
            self.assertEqual(g6["depends_on"], [g5["task_id"]])
            self.assertFalse(g6["approval_required"])
            self.assertEqual(g6["worker_request"]["operation"], "plan_assembly_repairs")
            self.assertEqual(g6["execution_state"], "PLAN_ONLY")
            self.assertEqual(plan["assembly"]["repair_execution_state"],
                             "DYNAMIC_PLAN_APPROVAL_REQUIRED")
            execute = tasks[plan["assembly"]["repair_execute_task_id"]]
            self.assertEqual(execute["kind"], "EXECUTE_ASSEMBLY_REPAIR")
            self.assertEqual(execute["depends_on"], [g6["task_id"]])
            self.assertFalse(execute["approval_required"])
            self.assertEqual(execute["worker_request"]["operation"], "execute_assembly_repair")


if __name__ == "__main__":
    unittest.main()
