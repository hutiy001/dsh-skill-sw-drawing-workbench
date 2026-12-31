"""Local CAD geometry fingerprinting for explicitly indexed library assets.

The service is intentionally backend-agnostic. STEP analysis runs in an isolated
CadQuery worker; SLDPRT analysis delegates to the installed SolidWorks 2024 COM
runtime. Results are retrieval evidence, never engineering or license approval.
"""
from __future__ import absolute_import

import hashlib
import json
import math
import os
import subprocess
import sys
import uuid

from .errors import ErrorCategory, WorkbenchError
from .store import utc_now


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _inside(root, path):
    try:
        return os.path.commonpath([
            os.path.realpath(os.path.abspath(root)),
            os.path.realpath(os.path.abspath(path)),
        ]) == os.path.realpath(os.path.abspath(root))
    except ValueError:
        return False


def _bbox_list(value):
    if isinstance(value, dict):
        value = [value.get("x"), value.get("y"), value.get("z")]
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise WorkbenchError("LIBRARY_GEOMETRY_INVALID",
                             "Geometry backend must return three bbox dimensions",
                             category=ErrorCategory.VALIDATION)
    result = []
    for item in value:
        try:
            number = float(item)
        except (TypeError, ValueError):
            number = 0.0
        if number <= 0 or number != number or number == float("inf"):
            raise WorkbenchError("LIBRARY_GEOMETRY_INVALID",
                                 "Bounding-box dimensions must be finite and positive",
                                 category=ErrorCategory.VALIDATION)
        result.append(number)
    return result


class SolidWorksNativePartBackend:
    """Run the SW2024 COM geometry worker in a separate Windows Python process."""

    backend_id = "solidworks-2024-com-worker"

    def __init__(self, timeout_seconds=180, worker_path=None, python_executable=None):
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.python_executable = python_executable or sys.executable
        self.worker_path = os.path.realpath(worker_path or os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "solidworks_part_geometry_worker.py"
        ))

    def analyze(self, path):
        if os.name != "nt":
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_WINDOWS_REQUIRED",
                                 "SLDPRT native analysis requires Windows and SolidWorks 2024",
                                 category=ErrorCategory.DEPENDENCY)
        if not os.path.isfile(self.worker_path):
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_WORKER_MISSING",
                                 "SolidWorks native geometry worker is missing",
                                 category=ErrorCategory.DEPENDENCY)
        command = [self.python_executable, self.worker_path, os.path.realpath(path)]
        try:
            completed = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, universal_newlines=True,
                timeout=self.timeout_seconds, check=False,
            )
        except subprocess.TimeoutExpired:
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_TIMEOUT",
                                 "SolidWorks geometry analysis exceeded its time limit",
                                 category=ErrorCategory.DEPENDENCY)
        if completed.returncode != 0:
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_FAILED",
                                 "SolidWorks native geometry worker failed",
                                 category=ErrorCategory.VALIDATION,
                                 details={"returncode": completed.returncode,
                                          "stderr": (completed.stderr or "")[-4000:]})
        try:
            result = json.loads(completed.stdout)
        except ValueError:
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_OUTPUT_INVALID",
                                 "SolidWorks worker did not return valid JSON",
                                 category=ErrorCategory.VALIDATION)
        return result


class GeometryFingerprintService:
    """Analyze explicitly indexed STEP/SLDPRT files and persist revision-bound fingerprints."""

    def __init__(self, library, step_backend=None, solidworks_backend=None,
                 max_bytes=500 * 1024 * 1024):
        self.library = library
        self.store = library.store
        if step_backend is None:
            from .step_geometry import CadQuerySTEPBackend
            step_backend = CadQuerySTEPBackend()
        self.backends = {
            "STEP": step_backend,
            "SLDPRT": solidworks_backend or SolidWorksNativePartBackend(),
        }
        self.max_bytes = int(max_bytes)
        if self.max_bytes <= 0:
            raise WorkbenchError("LIBRARY_GEOMETRY_LIMIT_INVALID",
                                 "max_bytes must be positive", category=ErrorCategory.INPUT)

    def list_pending(self, formats=None, limit=100):
        allowed = set(formats or ("STEP", "SLDPRT"))
        allowed.intersection_update(self.backends)
        if not allowed:
            return []
        marks = ",".join("?" for _ in allowed)
        rows = self.store.connection.execute(
            "SELECT pf.file_id,pf.asset_revision_id,pf.path,pf.format AS file_format,pf.status,"
            "pf.content_hash,a.asset_id,a.name,a.category,a.lifecycle_status,"
            "ar.status AS revision_status "
            "FROM physical_files pf "
            "JOIN asset_revisions ar ON ar.asset_revision_id=pf.asset_revision_id "
            "JOIN assets a ON a.asset_id=ar.asset_id "
            "WHERE pf.format IN (" + marks + ") "
            "AND pf.status IN ('ACTIVE','QUARANTINED') "
            "AND ar.status='ACTIVE' AND a.current_revision_id=pf.asset_revision_id "
            "ORDER BY a.name,pf.format,pf.path LIMIT ?",
            tuple(sorted(allowed)) + (max(1, min(int(limit), 1000)),),
        ).fetchall()
        return [dict(row) for row in rows]

    def analyze_file(self, file_id, actor="library-geometry-indexer", force=False):
        row = self.store.connection.execute(
            "SELECT pf.*,pf.format AS file_format,a.asset_id,a.name,a.category,a.lifecycle_status,"
            "ar.status AS revision_status,a.current_revision_id "
            "FROM physical_files pf "
            "JOIN asset_revisions ar ON ar.asset_revision_id=pf.asset_revision_id "
            "JOIN assets a ON a.asset_id=ar.asset_id WHERE pf.file_id=?",
            (file_id,),
        ).fetchone()
        if not row:
            raise WorkbenchError("LIBRARY_GEOMETRY_FILE_NOT_FOUND",
                                 "Indexed physical file does not exist",
                                 category=ErrorCategory.INPUT)
        item = dict(row)
        if item["file_format"] not in self.backends:
            raise WorkbenchError("LIBRARY_GEOMETRY_FORMAT_UNSUPPORTED",
                                 "Only indexed STEP and SLDPRT files are supported in D3-B",
                                 category=ErrorCategory.INPUT)
        if item["status"] not in {"ACTIVE", "QUARANTINED"}:
            raise WorkbenchError("LIBRARY_GEOMETRY_FILE_NOT_ACTIVE",
                                 "Physical file must be ACTIVE or QUARANTINED",
                                 category=ErrorCategory.VALIDATION)
        if item["revision_status"] != "ACTIVE" or item["current_revision_id"] != item["asset_revision_id"]:
            raise WorkbenchError("LIBRARY_GEOMETRY_REVISION_NOT_CURRENT",
                                 "Geometry can only be indexed on the current ACTIVE revision",
                                 category=ErrorCategory.VALIDATION)
        path = self.library._resolve_allowed_file(item["path"])
        if not os.path.isfile(path):
            raise WorkbenchError("LIBRARY_GEOMETRY_FILE_MISSING",
                                 "Indexed CAD file is missing", category=ErrorCategory.IO)
        size = os.path.getsize(path)
        if size <= 0 or size > self.max_bytes:
            raise WorkbenchError("LIBRARY_GEOMETRY_SIZE_INVALID",
                                 "CAD file is empty or exceeds the configured size limit",
                                 category=ErrorCategory.SECURITY)
        digest = _sha256(path)
        if digest != item["content_hash"]:
            raise WorkbenchError("LIBRARY_GEOMETRY_HASH_MISMATCH",
                                 "CAD file changed after library indexing; rescan and review it first",
                                 category=ErrorCategory.SECURITY)
        backend = self.backends[item["file_format"]]
        existing = self.store.connection.execute(
            "SELECT fingerprint_id,descriptor_json FROM asset_fingerprints "
            "WHERE asset_revision_id=? AND fingerprint_type='GEOMETRY' "
            "AND source='AUTO_GEOMETRY_ANALYSIS' ORDER BY created_at DESC",
            (item["asset_revision_id"],),
        ).fetchall()
        if not force:
            for old in existing:
                try:
                    descriptor = json.loads(old["descriptor_json"])
                except ValueError:
                    continue
                if (descriptor.get("source_content_hash") == digest
                        and descriptor.get("backend_id") == backend.backend_id):
                    return {
                        "file_id": file_id, "asset_id": item["asset_id"],
                        "asset_revision_id": item["asset_revision_id"],
                        "status": "UNCHANGED", "geometry_fingerprint_id": old["fingerprint_id"],
                        "source_content_hash": digest,
                    }
        metrics = backend.analyze(path)
        if not isinstance(metrics, dict) or metrics.get("geometry_status") != "GEOMETRY_VALID":
            raise WorkbenchError("LIBRARY_GEOMETRY_NOT_VALID",
                                 "Geometry backend did not confirm a valid CAD shape",
                                 category=ErrorCategory.VALIDATION,
                                 details={"geometry_status": (metrics or {}).get("geometry_status")})
        bbox = _bbox_list(metrics.get("bbox_mm"))
        topology = metrics.get("topology") or {}
        try:
            volume = float(metrics.get("volume_mm3"))
            area = float(metrics.get("surface_area_mm2"))
            solids = int(topology.get("solid_count", metrics.get("solid_count", 0)))
            faces = int(topology.get("face_count", metrics.get("face_count", 0)))
        except (TypeError, ValueError):
            raise WorkbenchError("LIBRARY_GEOMETRY_METRICS_INCOMPLETE",
                                 "Geometry metrics are missing numeric volume, area or topology",
                                 category=ErrorCategory.VALIDATION)
        if (not math.isfinite(volume) or not math.isfinite(area)
                or volume <= 0 or area <= 0 or solids <= 0 or faces <= 0):
            raise WorkbenchError("LIBRARY_GEOMETRY_METRICS_INCOMPLETE",
                                 "Volume, surface area, solid count and face count must be positive",
                                 category=ErrorCategory.VALIDATION)
        descriptor = {
            "bbox_mm": bbox, "volume_mm3": volume, "surface_area_mm2": area,
            "solid_count": solids, "face_count": faces,
            "edge_count": int(topology.get("edge_count", metrics.get("edge_count", 0))),
            "vertex_count": int(topology.get("vertex_count", metrics.get("vertex_count", 0))),
            "source_content_hash": digest, "source_file_id": file_id,
            "backend_id": backend.backend_id, "analyzed_at": utc_now(),
            "feature_summary": metrics.get("feature_summary", {}),
            "kernel": metrics.get("kernel", {}),
            "geometry_status": "GEOMETRY_VALID",
            "verification_state": "GEOMETRY_ANALYZED_NOT_ENGINEERING_VERIFIED",
        }
        confidence = 0.88 if item["file_format"] == "STEP" else 0.82
        fingerprint = self.library.record_fingerprint(
            "GEO-" + uuid.uuid4().hex[:24].upper(), item["asset_revision_id"],
            "GEOMETRY", descriptor, source="AUTO_GEOMETRY_ANALYSIS",
            confidence=confidence, actor=actor,
        )
        interfaces = metrics.get("interfaces")
        interface_fingerprint = None
        if isinstance(interfaces, list):
            interface_fingerprint = self.library.record_fingerprint(
                "INT-" + uuid.uuid4().hex[:24].upper(), item["asset_revision_id"],
                "INTERFACE", {"interfaces": interfaces,
                              "source_content_hash": digest,
                              "backend_id": backend.backend_id,
                              "verification_state": "INFERRED_GEOMETRY_ONLY"},
                source="AUTO_GEOMETRY_ANALYSIS", confidence=0.55, actor=actor,
            )
        return {
            "file_id": file_id, "asset_id": item["asset_id"],
            "asset_revision_id": item["asset_revision_id"], "status": "ANALYZED",
            "geometry_status": "GEOMETRY_VALID", "source_content_hash": digest,
            "geometry_fingerprint_id": fingerprint["fingerprint_id"],
            "interface_fingerprint_id": (interface_fingerprint["fingerprint_id"]
                                         if interface_fingerprint else None),
            "confidence": confidence,
            "verification_state": "GEOMETRY_ANALYZED_NOT_ENGINEERING_VERIFIED",
            "feature_summary": metrics.get("feature_summary", {}),
        }

    def index_pending(self, formats=None, limit=100, actor="library-geometry-indexer"):
        results = []
        for item in self.list_pending(formats=formats, limit=limit):
            try:
                results.append(self.analyze_file(item["file_id"], actor=actor))
            except WorkbenchError as exc:
                results.append({"file_id": item["file_id"], "asset_id": item["asset_id"],
                                "status": "SKIPPED", "error": exc.to_dict()})
        return {
            "scanned": len(results),
            "analyzed": sum(1 for item in results if item.get("status") == "ANALYZED"),
            "unchanged": sum(1 for item in results if item.get("status") == "UNCHANGED"),
            "skipped": sum(1 for item in results if item.get("status") == "SKIPPED"),
            "results": results,
            "source_files_modified": False,
            "assets_promoted": 0,
        }
