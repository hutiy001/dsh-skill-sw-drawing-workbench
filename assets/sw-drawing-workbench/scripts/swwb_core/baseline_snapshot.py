"""Content-addressed immutable design baseline snapshot builder."""
from __future__ import absolute_import
import hashlib
import json
import os

SCHEMA = "swwb.design-baseline-snapshot.v1"


class BaselineSnapshotError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _fingerprint(value):
    return "sha256:" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise BaselineSnapshotError("BASELINE_INPUT_INVALID", field + " is required")
    return value.strip()


def _path(path, roots):
    canonical = os.path.realpath(os.path.abspath(_text(path, "artifact.path")))
    for root in roots:
        root = os.path.normcase(os.path.realpath(os.path.abspath(root)))
        target = os.path.normcase(canonical)
        try:
            if os.path.commonpath([root, target]) == root:
                if os.path.isfile(canonical):
                    return canonical
                raise BaselineSnapshotError("BASELINE_ARTIFACT_MISSING",
                                             "Artifact file does not exist: " + canonical)
        except ValueError:
            pass
    raise BaselineSnapshotError("BASELINE_PATH_OUTSIDE_ROOTS",
                                "Artifact path is outside registered roots")


def create_baseline_snapshot(project_id, revision_label, design_input,
                             design_contract, feature_graph, dependency_graph,
                             artifacts, allowed_roots):
    if not all(isinstance(item, dict) for item in
               (design_input, design_contract, feature_graph)):
        raise BaselineSnapshotError("BASELINE_INPUT_INVALID",
                                    "design input, contract and feature graph must be objects")
    if not isinstance(allowed_roots, list) or not allowed_roots:
        raise BaselineSnapshotError("BASELINE_ROOTS_REQUIRED",
                                    "allowed_roots must be a non-empty list")
    if not isinstance(artifacts, list):
        raise BaselineSnapshotError("BASELINE_ARTIFACTS_INVALID", "artifacts must be a list")
    artifact_ids = set()
    snapshot_artifacts = []
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            raise BaselineSnapshotError("BASELINE_ARTIFACT_INVALID",
                                        "artifact %d must be an object" % index)
        artifact_id = _text(artifact.get("artifact_id"), "artifact.artifact_id")
        if artifact_id in artifact_ids:
            raise BaselineSnapshotError("BASELINE_ARTIFACT_DUPLICATE",
                                        "artifact IDs must be unique")
        artifact_ids.add(artifact_id)
        path = _path(artifact.get("path"), allowed_roots)
        actual = _sha256(path)
        expected = _text(artifact.get("sha256"), "artifact.sha256")
        if actual != expected:
            raise BaselineSnapshotError("BASELINE_ARTIFACT_HASH_MISMATCH",
                                        "Artifact hash mismatch: " + artifact_id)
        snapshot_artifacts.append({
            "artifact_id": artifact_id,
            "role": _text(artifact.get("role"), "artifact.role"),
            "component_id": artifact.get("component_id"),
            "path": path,
            "sha256": actual,
            "size_bytes": os.path.getsize(path),
        })
    snapshot = {
        "schema_version": SCHEMA,
        "project_id": _text(project_id, "project_id"),
        "revision_label": _text(revision_label, "revision_label"),
        "design_input": design_input,
        "design_input_fingerprint": _fingerprint(design_input),
        "design_contract": design_contract,
        "design_contract_fingerprint": _fingerprint(design_contract),
        "feature_graph": feature_graph,
        "feature_graph_fingerprint": _fingerprint(feature_graph),
        "dependency_graph": dependency_graph or {},
        "artifacts": sorted(snapshot_artifacts, key=lambda item: item["artifact_id"]),
        "execution_state": "BASELINE_FROZEN_CANDIDATE",
    }
    snapshot["baseline_fingerprint"] = _fingerprint(snapshot)
    return snapshot


def verify_baseline_snapshot(snapshot, allowed_roots, verify_files=True):
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != SCHEMA:
        raise BaselineSnapshotError("BASELINE_SCHEMA_INVALID",
                                    "Unsupported baseline snapshot schema")
    body = dict(snapshot)
    supplied = body.pop("baseline_fingerprint", None)
    if not isinstance(supplied, str) or _fingerprint(body) != supplied:
        raise BaselineSnapshotError("BASELINE_FINGERPRINT_INVALID",
                                    "Baseline snapshot was modified")
    for key in ("design_input", "design_contract", "feature_graph"):
        expected = snapshot.get(key + "_fingerprint")
        if expected != _fingerprint(snapshot.get(key)):
            raise BaselineSnapshotError("BASELINE_SECTION_FINGERPRINT_INVALID",
                                        key + " section fingerprint mismatch")
    if verify_files:
        for artifact in snapshot.get("artifacts", []):
            path = _path(artifact.get("path"), allowed_roots)
            if _sha256(path) != artifact.get("sha256"):
                raise BaselineSnapshotError("BASELINE_ARTIFACT_HASH_MISMATCH",
                                            "Artifact changed after baseline freeze: "
                                            + str(artifact.get("artifact_id")))
    return True
