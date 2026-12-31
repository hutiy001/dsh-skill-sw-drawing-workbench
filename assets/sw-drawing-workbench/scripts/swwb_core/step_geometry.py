"""Explicit STEP geometry inspection for quarantined online CAD downloads.

CadQuery/OpenCascade is an optional dependency. Geometry metrics are evidence for
engineering review, never a license decision or VERIFIED asset state.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid

from .errors import ErrorCategory, WorkbenchError
from .store import json_dumps, utc_now


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _inside(root, path):
    root = os.path.realpath(os.path.abspath(root))
    target = os.path.realpath(os.path.abspath(path))
    try:
        return os.path.commonpath([root, target]) == root
    except ValueError:
        return False


class CadQuerySTEPBackend:
    """Real STEP parser backed by CadQuery and its OpenCascade (OCP) kernel."""

    backend_id = "cadquery-opencascade"

    def __init__(self, cadquery_module=None):
        self._cq = cadquery_module

    def analyze(self, path, unit="MM"):
        cq = self._cq
        if cq is None:
            try:
                import cadquery as cq
            except ImportError:
                raise WorkbenchError(
                    "STEP_GEOMETRY_DEPENDENCY_MISSING",
                    "STEP geometry analysis requires optional CadQuery/OCP. Install a supported "
                    "CadQuery build in the workbench Python environment.",
                    category=ErrorCategory.DEPENDENCY,
                )
        try:
            workplane = cq.importers.importStep(path, unit=unit)
            values = workplane.vals()
            if not values:
                raise ValueError("STEP reader returned no top-level shapes")
            shape = values[0] if len(values) == 1 else workplane.val()
            bbox = shape.BoundingBox()
            center = shape.Center()
            solids = shape.Solids()
            faces = shape.Faces()
            edges = shape.Edges()
            vertices = shape.Vertices()
            is_valid = bool(shape.isValid())
            return {
                "geometry_status": "GEOMETRY_VALID" if is_valid else "GEOMETRY_INVALID",
                "shape_type": str(shape.ShapeType()),
                "is_valid": is_valid,
                "unit": unit,
                "bbox_mm": {
                    "x": float(bbox.xlen), "y": float(bbox.ylen), "z": float(bbox.zlen),
                    "xmin": float(bbox.xmin), "ymin": float(bbox.ymin), "zmin": float(bbox.zmin),
                    "xmax": float(bbox.xmax), "ymax": float(bbox.ymax), "zmax": float(bbox.zmax),
                },
                "volume_mm3": float(shape.Volume()),
                "surface_area_mm2": float(shape.Area()),
                "center_of_mass_mm": {
                    "x": float(center.x), "y": float(center.y), "z": float(center.z),
                },
                "topology": {
                    "solid_count": len(solids), "face_count": len(faces),
                    "edge_count": len(edges), "vertex_count": len(vertices),
                },
                "kernel": {
                    "name": "OpenCascade via CadQuery",
                    "cadquery_version": str(getattr(cq, "__version__", "unknown")),
                },
                "warnings": [] if is_valid else ["OpenCascade reports an invalid shape."],
            }
        except WorkbenchError:
            raise
        except Exception as exc:
            raise WorkbenchError("STEP_GEOMETRY_PARSE_FAILED",
                                 "OpenCascade could not analyze STEP geometry: " + str(exc),
                                 category=ErrorCategory.VALIDATION)


class STEPGeometryAnalyzer:
    """Analyze only known, hash-matched STEP downloads inside quarantine."""

    def __init__(self, store, quarantine_root, backend=None, max_bytes=250 * 1024 * 1024):
        self.store = store
        self.quarantine_root = os.path.realpath(os.path.abspath(quarantine_root))
        self.backend = backend or CadQuerySTEPBackend()
        self.max_bytes = int(max_bytes)
        if self.max_bytes <= 0:
            raise WorkbenchError("STEP_GEOMETRY_LIMIT_INVALID", "max_bytes must be positive",
                                 category=ErrorCategory.INPUT)

    def analyze_download(self, download_id, unit="MM", actor="step-geometry-analyzer"):
        if unit != "MM":
            raise WorkbenchError("STEP_GEOMETRY_UNIT_UNSUPPORTED",
                                 "Workbench geometry metrics are normalized to millimeters",
                                 category=ErrorCategory.INPUT)
        row = self.store.connection.execute(
            "SELECT * FROM online_model_downloads WHERE download_id=?", (download_id,)
        ).fetchone()
        if not row:
            raise WorkbenchError("CAD_DOWNLOAD_NOT_FOUND", "Download record does not exist",
                                 category=ErrorCategory.INPUT)
        download = dict(row)
        if download["status"] != "STAGED_QUARANTINED" or download["format"] != "STEP":
            raise WorkbenchError("STEP_GEOMETRY_SOURCE_NOT_ELIGIBLE",
                                 "Only quarantined STEP downloads can be analyzed",
                                 category=ErrorCategory.SECURITY)
        path = os.path.realpath(os.path.abspath(download["staged_path"]))
        if not _inside(self.quarantine_root, path):
            raise WorkbenchError("STEP_GEOMETRY_PATH_FORBIDDEN",
                                 "STEP file is outside the configured quarantine root",
                                 category=ErrorCategory.SECURITY)
        if not os.path.isfile(path):
            raise WorkbenchError("STEP_GEOMETRY_FILE_MISSING", "Quarantined STEP file is missing",
                                 category=ErrorCategory.IO)
        size = os.path.getsize(path)
        if size <= 0 or size > self.max_bytes or size != int(download["size_bytes"]):
            raise WorkbenchError("STEP_GEOMETRY_SIZE_MISMATCH",
                                 "STEP file size is empty, over limit or differs from download record",
                                 category=ErrorCategory.SECURITY)
        digest = _sha256_file(path)
        if digest != download["content_hash"]:
            raise WorkbenchError("STEP_GEOMETRY_HASH_MISMATCH",
                                 "STEP file changed after download staging",
                                 category=ErrorCategory.SECURITY)
        with open(path, "rb") as handle:
            prefix = handle.read(4096).lstrip(b"\\xef\\xbb\\xbf \\t\\r\\n")
        if not prefix.startswith(b"ISO-10303-21"):
            raise WorkbenchError("STEP_GEOMETRY_SIGNATURE_INVALID",
                                 "File does not contain a STEP Part 21 header",
                                 category=ErrorCategory.VALIDATION)
        metrics = self.backend.analyze(path, unit=unit)
        if not isinstance(metrics, dict) or metrics.get("geometry_status") not in {
            "GEOMETRY_VALID", "GEOMETRY_INVALID"
        }:
            raise WorkbenchError("STEP_GEOMETRY_BACKEND_INVALID",
                                 "Geometry backend returned an invalid result contract",
                                 category=ErrorCategory.VALIDATION)
        required = {"bbox_mm", "volume_mm3", "surface_area_mm2", "topology", "kernel"}
        missing = required - set(metrics)
        if missing:
            raise WorkbenchError("STEP_GEOMETRY_METRICS_INCOMPLETE",
                                 "Geometry backend omitted required metrics",
                                 category=ErrorCategory.VALIDATION,
                                 details={"missing": sorted(missing)})
        analysis_id = "STEPAN-" + uuid.uuid4().hex.upper()
        now = utc_now()
        metrics["source_download_id"] = download_id
        metrics["source_content_hash"] = digest
        metrics["analysis_actor"] = actor
        metrics["verification_state"] = "GEOMETRY_ANALYZED_NOT_ENGINEERING_VERIFIED"
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO step_geometry_analyses("
                "analysis_id,download_id,content_hash,backend_id,geometry_status,unit,"
                "metrics_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (analysis_id, download_id, digest,
                 getattr(self.backend, "backend_id", type(self.backend).__name__),
                 metrics["geometry_status"], unit, json_dumps(metrics), now),
            )
        return {
            "analysis_id": analysis_id,
            "download_id": download_id,
            "content_hash": digest,
            "geometry_status": metrics["geometry_status"],
            "verification_state": metrics["verification_state"],
            "metrics": metrics,
            "created_at": now,
        }

    def list_analyses(self, download_id, limit=20):
        rows = self.store.connection.execute(
            "SELECT * FROM step_geometry_analyses WHERE download_id=? "
            "ORDER BY created_at DESC,analysis_id LIMIT ?",
            (download_id, max(1, min(int(limit), 100))),
        ).fetchall()
        return [dict(row) for row in rows]
