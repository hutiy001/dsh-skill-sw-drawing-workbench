"""Stable Feature Graph reference descriptors and conservative rebind decisions."""
from __future__ import absolute_import

import math


class ReferenceRebindError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def validate_reference_descriptor(descriptor):
    if not isinstance(descriptor, dict):
        raise ReferenceRebindError("REFERENCE_DESCRIPTOR_INVALID", "Reference descriptor must be an object")
    if descriptor.get("kind") in ("face_ordinal", "edge_ordinal") or "ordinal" in descriptor:
        raise ReferenceRebindError("REFERENCE_ORDINAL_FORBIDDEN", "Face/edge ordinal is not a durable identity")
    required = ("source_file_hash", "source_revision_id", "configuration",
                "geometric_class", "semantic_role")
    missing = [key for key in required if not descriptor.get(key)]
    if missing:
        raise ReferenceRebindError("REFERENCE_DESCRIPTOR_INCOMPLETE",
                                   "Missing reference fields: " + ", ".join(missing))
    signature = descriptor.get("geometry_signature")
    if not isinstance(signature, dict) or not signature:
        raise ReferenceRebindError("REFERENCE_SIGNATURE_REQUIRED", "A normalized geometry signature is required")
    return True


def _similarity(expected, actual):
    """Return a bounded deterministic signature similarity; missing keys are not matches."""
    if not isinstance(expected, dict) or not expected:
        return 0.0
    keys = sorted(expected)
    if any(key not in actual for key in keys):
        return 0.0
    scores = []
    for key in keys:
        left, right = expected[key], actual[key]
        if isinstance(left, bool) or isinstance(right, bool):
            scores.append(1.0 if left == right else 0.0)
            continue
        try:
            a, b = float(left), float(right)
        except (TypeError, ValueError):
            scores.append(1.0 if left == right else 0.0)
            continue
        if not math.isfinite(a) or not math.isfinite(b):
            scores.append(0.0)
        else:
            scale = max(abs(a), abs(b), 1e-9)
            scores.append(max(0.0, 1.0 - abs(a - b) / scale))
    return sum(scores) / float(len(scores))


class ReferenceRebindService(object):
    """Resolve references conservatively; non-exact outcomes always require review."""

    def resolve(self, descriptor, candidates, target_context=None, unique_threshold=0.98,
                ambiguity_margin=0.015):
        validate_reference_descriptor(descriptor)
        target_context = target_context or {}
        if (target_context.get("configuration") and
                target_context["configuration"] != descriptor["configuration"]):
            return {"status": "INCOMPATIBLE", "candidates": [],
                    "reason": "Configuration changed; reference cannot be rebound automatically",
                    "approval_required": True}
        if not isinstance(candidates, list):
            raise ReferenceRebindError("REFERENCE_CANDIDATES_INVALID", "Candidates must be a list")
        ranked = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if candidate.get("geometric_class") != descriptor["geometric_class"]:
                continue
            if candidate.get("semantic_role") != descriptor["semantic_role"]:
                continue
            signature = candidate.get("geometry_signature")
            score = _similarity(descriptor["geometry_signature"], signature)
            exact_identity = (
                candidate.get("stable_feature_node_id") == descriptor.get("stable_feature_node_id")
                and candidate.get("source_file_hash") == descriptor["source_file_hash"]
                and candidate.get("source_revision_id") == descriptor["source_revision_id"]
                and candidate.get("configuration") == descriptor["configuration"]
                and candidate.get("geometric_class") == descriptor["geometric_class"]
                and candidate.get("semantic_role") == descriptor["semantic_role"]
                and candidate.get("geometry_signature") == descriptor["geometry_signature"]
            )
            ranked.append({
                "candidate_id": candidate.get("candidate_id"),
                "stable_feature_node_id": candidate.get("stable_feature_node_id"),
                "score": round(score, 8),
                "exact_identity": bool(exact_identity),
            })
        ranked.sort(key=lambda item: (-int(item["exact_identity"]), -item["score"],
                                      str(item.get("candidate_id") or "")))
        exact = [item for item in ranked if item["exact_identity"]]
        if len(exact) == 1:
            return {"status": "EXACT", "selected": exact[0], "candidates": ranked,
                    "approval_required": False, "reason": "Stable identity and signature match"}
        if len(exact) > 1:
            return {"status": "AMBIGUOUS", "selected": None, "candidates": ranked,
                    "approval_required": True, "reason": "Multiple exact identity candidates"}
        if not ranked:
            return {"status": "MISSING", "selected": None, "candidates": [],
                    "approval_required": True, "reason": "No compatible geometric/semantic candidate"}
        top = ranked[0]
        second = ranked[1]["score"] if len(ranked) > 1 else 0.0
        if top["score"] >= unique_threshold and top["score"] - second > ambiguity_margin:
            return {"status": "UNIQUE_CANDIDATE", "selected": top, "candidates": ranked,
                    "approval_required": True, "reason": "Strong candidate; human approval required"}
        return {"status": "AMBIGUOUS", "selected": None, "candidates": ranked,
                "approval_required": True, "reason": "Candidate scores are ambiguous or below threshold"}
