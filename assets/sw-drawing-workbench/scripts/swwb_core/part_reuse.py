"""Local-first part reuse and generated-part registration.

This module deliberately does not call online catalogs. It ranks existing local
assets first, exposes safe scale/adaptation hints, and records newly generated
parts as UNVERIFIED until independent engineering and license evidence is supplied.
"""
from __future__ import absolute_import

import itertools
import json
import math
import os
import uuid

from .errors import ErrorCategory, WorkbenchError
from .protocol import stable_fingerprint
from .store import json_dumps, utc_now


def _finite_positive(value, field):
    if isinstance(value, bool):
        raise WorkbenchError("PART_PROFILE_INVALID", field + " must be numeric",
                             category=ErrorCategory.INPUT)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise WorkbenchError("PART_PROFILE_INVALID", field + " must be numeric",
                             category=ErrorCategory.INPUT)
    if not math.isfinite(number) or number <= 0:
        raise WorkbenchError("PART_PROFILE_INVALID", field + " must be finite and positive",
                             category=ErrorCategory.INPUT)
    return number


def _normalize_bbox(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise WorkbenchError("PART_PROFILE_INVALID", "bbox_mm must contain exactly three dimensions",
                             category=ErrorCategory.INPUT)
    return [_finite_positive(x, "bbox_mm") for x in value]


def _clamp(value):
    return max(0.0, min(1.0, float(value)))


def _ratio_similarity(left, right):
    """Symmetric similarity for positive scalar values, in [0, 1]."""
    a = _finite_positive(left, "left")
    b = _finite_positive(right, "right")
    return min(a, b) / max(a, b)


def _bbox_similarity(left, right):
    """Compare principal extents independent of axis permutation."""
    a = sorted(_normalize_bbox(left))
    b = sorted(_normalize_bbox(right))
    return sum(_ratio_similarity(x, y) for x, y in zip(a, b)) / 3.0


def _scale_hints(source_bbox, target_bbox):
    source = _normalize_bbox(source_bbox)
    target = _normalize_bbox(target_bbox)
    # Find the target-axis permutation with the most uniform scale. This avoids
    # presenting a false non-uniform warning merely because a part is rotated.
    choices = []
    for order in itertools.permutations(range(3)):
        ratios = [target[order[i]] / source[i] for i in range(3)]
        uniform = sum(ratios) / 3.0
        spread = (max(ratios) - min(ratios)) / max(uniform, 1e-12)
        choices.append((spread, order, ratios, uniform))
    spread, order, ratios, uniform = min(choices, key=lambda item: item[0])
    return {
        "axis_scale_factors": ratios,
        "target_axis_order": list(order),
        "uniform_scale_factor": uniform,
        "uniform_scale_deviation": spread,
        "uniform_scale_candidate": spread <= 0.02,
        "warning": (
            "Uniform scaling is geometrically plausible only; it does not validate interfaces, "
            "fits, strength, material, tolerances or manufacturing suitability."
            if spread <= 0.02 else
            "Non-uniform scaling would distort geometry; prefer parametric feature edits and "
            "revalidate all interfaces."
        ),
    }


def _interface_signature(descriptor):
    if not isinstance(descriptor, dict):
        return None
    interfaces = descriptor.get("interfaces")
    if not isinstance(interfaces, list):
        return None
    signatures = []
    for item in interfaces:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or item.get("type") or "").strip().upper()
        if not kind:
            continue
        signature = {"kind": kind}
        for key in ("diameter_mm", "width_mm", "height_mm", "pitch_mm", "count"):
            if key in item:
                try:
                    signature[key] = _finite_positive(item[key], key)
                except WorkbenchError:
                    continue
        signatures.append(signature)
    return signatures


def _interface_similarity(source, target):
    source_sig = _interface_signature(source)
    target_sig = _interface_signature(target)
    if source_sig is None or target_sig is None:
        return {"score": None, "state": "UNKNOWN", "matched": 0, "required": 0}
    if not target_sig:
        return {"score": None, "state": "NOT_REQUIRED", "matched": 0, "required": 0}
    if not source_sig:
        return {"score": 0.0, "state": "MISMATCH", "matched": 0,
                "required": len(target_sig)}
    matched = 0
    for required in target_sig:
        best = 0.0
        for candidate in source_sig:
            if candidate["kind"] != required["kind"]:
                continue
            keys = [key for key in required if key != "kind"]
            if not keys:
                best = 1.0
            else:
                comparisons = [
                    _ratio_similarity(candidate[key], required[key])
                    for key in keys if key in candidate
                ]
                best = (sum(comparisons) / len(comparisons)) if len(comparisons) == len(keys) else 0.0
            if best > 0.98:
                break
        if best >= 0.98:
            matched += 1
    score = matched / float(len(target_sig))
    return {"score": score, "state": "MATCH" if score >= 0.98 else "MISMATCH",
            "matched": matched, "required": len(target_sig)}


class PartReuseService:
    """Rank local assets using existing geometry/interface fingerprint records."""

    def __init__(self, asset_library):
        self.library = asset_library
        self.store = asset_library.store

    def _fingerprints(self, revision_id):
        rows = self.store.connection.execute(
            "SELECT * FROM asset_fingerprints WHERE asset_revision_id=? "
            "AND status IN ('VERIFIED','UNVERIFIED') ORDER BY fingerprint_type,created_at",
            (revision_id,),
        ).fetchall()
        result = {}
        for row in rows:
            result[row["fingerprint_type"]] = {
                "descriptor": json.loads(row["descriptor_json"]),
                "status": row["status"],
                "confidence": float(row["confidence"]),
                "source": row["source"],
            }
        return result

    def search_similar_parts(self, target_geometry, target_interfaces=None,
                             category=None, include_unverified=False, limit=20):
        if not isinstance(target_geometry, dict):
            raise WorkbenchError("PART_PROFILE_INVALID", "target_geometry must be an object",
                                 category=ErrorCategory.INPUT)
        target_bbox = _normalize_bbox(target_geometry.get("bbox_mm"))
        target_volume = _finite_positive(target_geometry.get("volume_mm3"), "volume_mm3")
        target_area = _finite_positive(target_geometry.get("surface_area_mm2"),
                                       "surface_area_mm2")
        target_solids = int(target_geometry.get("solid_count", 0))
        target_faces = int(target_geometry.get("face_count", 0))
        if target_solids <= 0 or target_faces <= 0:
            raise WorkbenchError("PART_PROFILE_INVALID",
                                 "solid_count and face_count must be positive",
                                 category=ErrorCategory.INPUT)
        statuses = ["VERIFIED", "UNVERIFIED"] if include_unverified else ["VERIFIED"]
        assets = self.library.search_assets(
            "", lifecycle_statuses=statuses, include_unverified=include_unverified,
            limit=max(100, int(limit) * 10),
        )
        results = []
        for asset in assets:
            if category and str(category).casefold() not in str(asset.get("category") or "").casefold():
                continue
            active_files = [item for item in asset.get("physical_files", [])
                            if item.get("status") == "ACTIVE"]
            if not active_files:
                continue
            asset["physical_files"] = active_files
            fingerprints = self._fingerprints(asset.get("asset_revision_id"))
            geometry_record = fingerprints.get("GEOMETRY")
            if not geometry_record:
                continue
            source = geometry_record["descriptor"]
            try:
                bbox_score = _bbox_similarity(source.get("bbox_mm"), target_bbox)
                volume_score = _ratio_similarity(source.get("volume_mm3"), target_volume)
                area_score = _ratio_similarity(source.get("surface_area_mm2"), target_area)
            except WorkbenchError:
                continue
            source_solids = max(1, int(source.get("solid_count", 1)))
            source_faces = max(1, int(source.get("face_count", 1)))
            topology_score = (
                _ratio_similarity(source_solids, target_solids) * 0.5
                + _ratio_similarity(source_faces, target_faces) * 0.5
            )
            interface_record = fingerprints.get("INTERFACE")
            source_interfaces = interface_record["descriptor"] if interface_record else None
            interface = _interface_similarity(source_interfaces, target_interfaces)
            geometry_score = bbox_score * 0.55 + volume_score * 0.25 + area_score * 0.20
            # Unknown interfaces are not treated as a match. The ranking remains useful,
            # but reuse action will be conservative and request interface verification.
            if interface["score"] is None:
                score = geometry_score * 0.72 + topology_score * 0.18
            else:
                score = geometry_score * 0.48 + topology_score * 0.17 + interface["score"] * 0.35
            score *= geometry_record["confidence"]
            if asset["lifecycle_status"] != "VERIFIED":
                score *= 0.92
            scale = _scale_hints(source["bbox_mm"], target_bbox)
            if interface["state"] == "MISMATCH":
                action = "GENERATE_NEW_OR_REDESIGN"
            elif asset["lifecycle_status"] != "VERIFIED" and score >= 0.88 and interface["state"] == "MATCH":
                action = "REVIEW_SOURCE_THEN_REUSE"
            elif asset["lifecycle_status"] != "VERIFIED" and score >= 0.62:
                action = "REVIEW_SOURCE_THEN_ADAPT"
            elif score >= 0.88 and interface["state"] == "MATCH":
                action = "COPY_AND_REUSE_AFTER_VALIDATION"
            elif score >= 0.62:
                action = "COPY_AND_ADAPT_AFTER_INTERFACE_REVIEW"
            else:
                action = "REFERENCE_ONLY"
            results.append({
                "asset_id": asset["asset_id"],
                "asset_revision_id": asset["asset_revision_id"],
                "name": asset["name"],
                "category": asset["category"],
                "lifecycle_status": asset["lifecycle_status"],
                "score": round(_clamp(score), 6),
                "score_breakdown": {
                    "bbox": round(bbox_score, 6),
                    "volume": round(volume_score, 6),
                    "surface_area": round(area_score, 6),
                    "topology": round(topology_score, 6),
                    "interfaces": interface,
                    "fingerprint_confidence": geometry_record["confidence"],
                },
                "scale_hints": scale,
                "action": action,
                "physical_files": asset.get("physical_files", []),
                "manifest": asset.get("manifest", {}),
                "warnings": [
                    "Similarity is a retrieval aid, not proof of interchangeability.",
                    "All copied or modified models require independent validation.",
                ] + (["Interface fingerprint unavailable; compatibility is unknown."]
                     if interface["state"] == "UNKNOWN" else []),
            })
        results.sort(key=lambda item: (-item["score"], item["name"].casefold(),
                                       item["asset_revision_id"]))
        return results[:max(1, int(limit))]

    def decide(self, target_name, target_geometry, target_interfaces=None,
               category=None, include_unverified=False, limit=20):
        candidates = self.search_similar_parts(
            target_geometry, target_interfaces=target_interfaces, category=category,
            include_unverified=include_unverified, limit=limit,
        )
        reusable = [x for x in candidates
                    if x["action"] in {"COPY_AND_REUSE_AFTER_VALIDATION",
                                       "COPY_AND_ADAPT_AFTER_INTERFACE_REVIEW",
                                       "REVIEW_SOURCE_THEN_REUSE",
                                       "REVIEW_SOURCE_THEN_ADAPT"}]
        if reusable:
            top = reusable[0]
            decision = "REUSE_OR_ADAPT_LOCAL_ASSET"
            next_step = top["action"]
        else:
            decision = "GENERATE_NEW_PART"
            next_step = "PARTFORGE_IF_SUPPORTED_ELSE_FEATURE_GRAPH_MODELING"
        result = {
            "decision": decision,
            "target_name": str(target_name or "Unnamed Part"),
            "next_step": next_step,
            "candidate_count": len(candidates),
            "candidates": candidates,
            "automatic_model_library_registration": "AFTER_GENERATION_AND_VALIDATION",
        }
        if decision == "GENERATE_NEW_PART":
            result["generation_requirements"] = {
                "target_geometry": target_geometry,
                "target_interfaces": target_interfaces or {"interfaces": []},
                "category": category or "",
                "prefer_existing_native_feature_tree": True,
                "required_model_detail_level": "L3",
                "must_not_replace_real_parts_with_primitive_blocks": True,
                "require_independent_validation": True,
            }
        return result


    def register_generated_part(self, name, category, file_path, manifest,
                                geometry_profile=None, interface_profile=None,
                                actor="ai-part-generator"):
        """Register an AI-generated file as UNVERIFIED; never auto-promote to VERIFIED."""
        if not isinstance(manifest, dict) or not manifest:
            raise WorkbenchError("GENERATED_PART_MANIFEST_REQUIRED",
                                 "A non-empty generation manifest is required",
                                 category=ErrorCategory.INPUT)
        path = os.path.realpath(os.path.abspath(file_path))
        if not os.path.isfile(path):
            raise WorkbenchError("GENERATED_PART_FILE_MISSING",
                                 "Generated CAD output does not exist",
                                 category=ErrorCategory.IO)
        # Validate the destination before creating any database rows, avoiding orphan assets.
        self.library._resolve_allowed_file(path)
        extension = os.path.splitext(path)[1].lower()
        if extension not in {".sldprt", ".step", ".stp"}:
            raise WorkbenchError("GENERATED_PART_FORMAT_UNSUPPORTED",
                                 "Generated part must be SLDPRT or STEP",
                                 category=ErrorCategory.INPUT)
        normalized_geometry = None
        if geometry_profile:
            normalized_geometry = dict(geometry_profile)
            bbox_value = geometry_profile.get("bbox_mm")
            if isinstance(bbox_value, dict):
                bbox_value = [bbox_value.get("x"), bbox_value.get("y"), bbox_value.get("z")]
            normalized_geometry["bbox_mm"] = _normalize_bbox(bbox_value)
            for key in ("volume_mm3", "surface_area_mm2"):
                _finite_positive(geometry_profile.get(key), key)
            for key in ("solid_count", "face_count"):
                if int(geometry_profile.get(key, 0)) <= 0:
                    raise WorkbenchError("PART_PROFILE_INVALID", key + " must be positive",
                                         category=ErrorCategory.INPUT)
            confidence = float(geometry_profile.get("confidence", 0.75))
            if not math.isfinite(confidence) or confidence < 0 or confidence > 1:
                raise WorkbenchError("PART_PROFILE_INVALID", "confidence must be between 0 and 1",
                                     category=ErrorCategory.INPUT)
            normalized_geometry.pop("confidence", None)
        if interface_profile is not None and not isinstance(
                interface_profile.get("interfaces") if isinstance(interface_profile, dict) else None,
                list):
            raise WorkbenchError("PART_PROFILE_INVALID",
                                 "interface_profile must contain an interfaces array",
                                 category=ErrorCategory.INPUT)
        asset_id = "GEN-" + uuid.uuid4().hex[:20].upper()
        revision_id = asset_id + "-R001"
        file_id = "GENFILE-" + uuid.uuid4().hex[:20].upper()
        generation_manifest = dict(manifest)
        source_revision_id = manifest.get("source_asset_revision_id")
        generation_method = manifest.get("generation_method", "AI_FEATURE_GRAPH")
        generation_manifest.update({
            "manifest_schema": "swwb.generated-part.v1",
            "generation": {
                "method": generation_method,
                "created_at": utc_now(),
                "source_asset_revision_id": source_revision_id,
                "parameters": dict(manifest.get("parameters") or {}),
            },
        })
        derivation = None
        if source_revision_id:
            source_revision = self.store.get_row(
                "asset_revisions", "asset_revision_id", source_revision_id
            )
            source_asset = (self.store.get_row("assets", "asset_id", source_revision["asset_id"])
                            if source_revision else None)
            if not source_revision or not source_asset:
                raise WorkbenchError("GENERATED_PART_SOURCE_REVISION_NOT_FOUND",
                                     "Source asset revision does not exist",
                                     category=ErrorCategory.INPUT)
            if (source_asset["lifecycle_status"] != "VERIFIED"
                    or source_asset["current_revision_id"] != source_revision_id):
                raise WorkbenchError(
                    "GENERATED_PART_SOURCE_NOT_VERIFIED",
                    "Copy-on-write generation requires a current VERIFIED source asset; "
                    "complete license and engineering review first.",
                    category=ErrorCategory.VALIDATION,
                )
            derivation = self.library.plan_derivation(
                "DER-" + uuid.uuid4().hex[:20].upper(),
                source_revision_id, asset_id, revision_id, name,
                operation_plan={
                    "operation": "COPY_AND_MODIFY_GENERATED_PART",
                    "generation_method": generation_method,
                    "parameters": dict(manifest.get("parameters") or {}),
                },
                category=category or "Unclassified", actor=actor,
            )
            generation_manifest["derived_from"] = source_revision_id
            generation_manifest["operation_plan"] = {
                "operation": "COPY_AND_MODIFY_GENERATED_PART",
                "generation_method": generation_method,
                "parameters": dict(manifest.get("parameters") or {}),
            }
            with self.store.transaction():
                self.store.connection.execute(
                    "UPDATE asset_revisions SET manifest_json=?,content_fingerprint=? "
                    "WHERE asset_revision_id=?",
                    (json_dumps(generation_manifest), stable_fingerprint(generation_manifest),
                     revision_id),
                )
            revision = self.store.get_row("asset_revisions", "asset_revision_id", revision_id)
            asset = self.store.get_row("assets", "asset_id", asset_id)
        else:
            asset = self.library.register_asset(
                asset_id, name, category=category or "Unclassified", asset_type="PART",
                scope="LIBRARY", lifecycle_status="UNVERIFIED",
                provenance={"source": "AI_GENERATED", "generator": actor},
                metadata={"generation_method": generation_method}, actor=actor,
            )
            revision = self.library.create_asset_revision(
                asset_id, revision_id, generation_manifest, actor=actor,
            )
        physical = self.library.register_physical_file(
            file_id, revision_id, path,
            file_role="NATIVE" if extension == ".sldprt" else "NEUTRAL",
            file_format="SLDPRT" if extension == ".sldprt" else "STEP",
            metadata={"origin": "AI_GENERATED", "generation_method": generation_method},
            actor=actor,
        )
        fingerprints = []
        if geometry_profile:
            fingerprint = self.library.record_fingerprint(
                "GENFP-" + uuid.uuid4().hex[:20].upper(), revision_id, "GEOMETRY",
                normalized_geometry, source="AI_GENERATED_GEOMETRY_ANALYSIS",
                confidence=float(normalized_geometry.get("confidence", 0.75)), actor=actor,
            )
            fingerprints.append(fingerprint["fingerprint_id"])
        if interface_profile:
            fingerprint = self.library.record_fingerprint(
                "GENFP-" + uuid.uuid4().hex[:20].upper(), revision_id, "INTERFACE",
                interface_profile, source="AI_GENERATED_INTERFACE_ANALYSIS",
                confidence=float(interface_profile.get("confidence", 0.5)), actor=actor,
            )
            fingerprints.append(fingerprint["fingerprint_id"])
        return {
            "asset": asset,
            "revision": revision,
            "physical_file": physical,
            "derivation": derivation,
            "fingerprint_ids": fingerprints,
            "lifecycle_status": "UNVERIFIED",
            "verification_required": True,
            "message": "Generated part indexed locally; independent engineering and license evidence are required before VERIFIED reuse.",
        }
