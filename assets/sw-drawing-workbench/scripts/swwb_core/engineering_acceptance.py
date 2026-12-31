"""Evidence completeness gates for engineering acceptance; never performs engineering analysis."""
from __future__ import absolute_import

REQUIRED_CATEGORIES = (
    "geometry_integrity", "functional_interfaces", "dimensions_tolerances",
    "material_process", "license_review",
)


class EngineeringAcceptanceService(object):
    def evaluate(self, asset_context, requirements, evidence, require_independent_reviewer=True):
        if not isinstance(asset_context, dict) or not asset_context.get("output_hash"):
            raise ValueError("asset_context.output_hash is required")
        if not isinstance(requirements, list) or not isinstance(evidence, list):
            raise ValueError("requirements and evidence must be lists")
        current_hash = asset_context["output_hash"]
        by_category = {}
        for item in evidence:
            if isinstance(item, dict):
                by_category.setdefault(item.get("category"), []).append(item)
        blockers, reviews, accepted = [], [], []
        categories = sorted(set(REQUIRED_CATEGORIES) | set(requirements))
        for category in categories:
            entries = by_category.get(category, [])
            if not entries:
                blockers.append({"category": category, "reason": "EVIDENCE_MISSING"})
                continue
            valid = [entry for entry in entries
                     if entry.get("source_hash") == current_hash and entry.get("status") == "CURRENT"]
            if not valid:
                blockers.append({"category": category, "reason": "EVIDENCE_STALE_OR_HASH_MISMATCH"})
                continue
            failed = [entry for entry in valid if entry.get("result") == "FAIL"]
            if failed:
                blockers.append({"category": category, "reason": "EVIDENCE_FAILED"})
                continue
            passed = [entry for entry in valid if entry.get("result") == "PASS"]
            if not passed:
                blockers.append({"category": category, "reason": "EVIDENCE_RESULT_UNCONFIRMED"})
                continue
            approvals = [entry for entry in passed if entry.get("independent_approval") is True
                         and entry.get("reviewer_id")]
            if require_independent_reviewer and not approvals:
                reviews.append({"category": category, "reason": "INDEPENDENT_REVIEW_REQUIRED"})
                continue
            accepted.append(category)
        if blockers:
            outcome = "BLOCKED"
        elif reviews:
            outcome = "REVIEW_REQUIRED"
        else:
            outcome = "ACCEPTED"
        return {
            "outcome": outcome,
            "asset_id": asset_context.get("asset_id"),
            "asset_revision_id": asset_context.get("asset_revision_id"),
            "output_hash": current_hash,
            "accepted_categories": accepted,
            "blockers": blockers,
            "review_requirements": reviews,
            "lifecycle_action": "NO_AUTOMATIC_PROMOTION",
            "lifecycle_state_after_evaluation": asset_context.get("lifecycle_state", "UNVERIFIED"),
            "evaluated_evidence_count": len(evidence),
        }
