"""Safe staging for externally sourced CAD files.

A downloader transport must enforce outbound-network policy and byte limits. Files
are staged as quarantined evidence; this module never marks assets VERIFIED.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from urllib.parse import urlsplit

from .errors import ErrorCategory, WorkbenchError
from .online_catalog import validate_external_https_url
from .store import json_dumps, utc_now


FORMAT_EXTENSIONS = {
    "SLDPRT": {".sldprt"}, "SLDASM": {".sldasm"}, "STEP": {".step", ".stp"},
    "IGES": {".igs", ".iges"}, "PARASOLID": {".x_t", ".x_b"},
    "STL": {".stl"}, "3MF": {".3mf"}, "OBJ": {".obj"},
    "DXF": {".dxf"}, "DWG": {".dwg"},
}


def _sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _safe_child(root, filename):
    root = os.path.realpath(os.path.abspath(root))
    path = os.path.realpath(os.path.join(root, filename))
    try:
        inside = os.path.commonpath([root, path]) == root
    except ValueError:
        inside = False
    if not inside:
        raise WorkbenchError("DOWNLOAD_PATH_FORBIDDEN", "Staging path escapes quarantine",
                             category=ErrorCategory.SECURITY)
    return path


class CADDownloadManager:
    def __init__(self, store, quarantine_root, transport=None, max_bytes=250 * 1024 * 1024,
                 approved_redirect_hosts=None):
        self.store = store
        self.quarantine_root = os.path.realpath(os.path.abspath(quarantine_root))
        self.transport = transport
        self.approved_redirect_hosts = {
            str(host).strip().lower().rstrip(".")
            for host in (approved_redirect_hosts or [])
        }
        self.max_bytes = int(max_bytes)
        if self.max_bytes <= 0:
            raise WorkbenchError("DOWNLOAD_LIMIT_INVALID", "max_bytes must be positive",
                                 category=ErrorCategory.INPUT)
        os.makedirs(self.quarantine_root, exist_ok=True)

    def download_candidate(self, candidate_id):
        row = self.store.connection.execute(
            "SELECT * FROM online_model_candidates WHERE candidate_id=?", (candidate_id,)
        ).fetchone()
        if not row:
            raise WorkbenchError("CATALOG_CANDIDATE_NOT_FOUND", "Candidate does not exist",
                                 category=ErrorCategory.INPUT)
        candidate = dict(row)
        if candidate["review_status"] != "LICENSE_APPROVED" or \
                candidate["license_state"] != "ALLOWED_FOR_LOCAL_CAD" or \
                not candidate["license_evidence_ref"]:
            raise WorkbenchError(
                "LICENSE_UNVERIFIED",
                "Download is blocked until local-CAD use is explicitly approved with evidence",
                category=ErrorCategory.SECURITY,
                details={"candidate_id": candidate_id,
                         "license_state": candidate["license_state"],
                         "review_status": candidate["review_status"]},
            )
        if not candidate["cad_download_url"] or not candidate["cad_format"]:
            raise WorkbenchError("CAD_DOWNLOAD_UNAVAILABLE",
                                 "Candidate has no direct CAD download URL or format",
                                 category=ErrorCategory.INPUT)
        if self.transport is None:
            raise WorkbenchError("DOWNLOAD_TRANSPORT_UNAVAILABLE",
                                 "No authorized download transport is configured",
                                 category=ErrorCategory.DEPENDENCY)
        source_url = validate_external_https_url(candidate["cad_download_url"],
                                                 "cad_download_url")
        job_id = "DL-" + uuid.uuid4().hex.upper()
        try:
            payload = self.transport(source_url, self.max_bytes)
        except Exception as exc:
            raise WorkbenchError("CAD_DOWNLOAD_FAILED", str(exc),
                                 category=ErrorCategory.IO, retryable=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), bytes):
            raise WorkbenchError("DOWNLOAD_TRANSPORT_INVALID",
                                 "Transport must return {content: bytes, final_url: str}",
                                 category=ErrorCategory.VALIDATION)
        content = payload["content"]
        if not content:
            raise WorkbenchError("DOWNLOAD_EMPTY", "Downloaded CAD file is empty",
                                 category=ErrorCategory.VALIDATION)
        if len(content) > self.max_bytes:
            raise WorkbenchError("DOWNLOAD_TOO_LARGE", "Downloaded file exceeds max_bytes",
                                 category=ErrorCategory.SECURITY,
                                 details={"size_bytes": len(content), "max_bytes": self.max_bytes})
        final_url = validate_external_https_url(payload.get("final_url") or source_url,
                                                "final_url")
        source_host = urlsplit(source_url).hostname.lower()
        final_host = urlsplit(final_url).hostname.lower()
        if final_host != source_host and final_host not in self.approved_redirect_hosts:
            raise WorkbenchError("DOWNLOAD_REDIRECT_HOST_FORBIDDEN",
                                 "Download redirected to an unapproved host",
                                 category=ErrorCategory.SECURITY,
                                 details={"source_host": source_host, "final_host": final_host})
        fmt = candidate["cad_format"].upper()
        ext = {"STEP": ".step", "IGES": ".igs", "PARASOLID": ".x_t"}.get(
            fmt, "." + fmt.lower()
        )
        if ext not in FORMAT_EXTENSIONS.get(fmt, set()):
            raise WorkbenchError("DOWNLOAD_FORMAT_INVALID", "Unsupported extension mapping",
                                 category=ErrorCategory.VALIDATION)
        if fmt == "STEP":
            prefix = content[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
            if not prefix.startswith(b"ISO-10303-21"):
                raise WorkbenchError("DOWNLOAD_CONTENT_MISMATCH",
                                     "Payload does not have a STEP Part 21 header",
                                     category=ErrorCategory.VALIDATION)
        filename = job_id.lower() + ext
        path = _safe_child(self.quarantine_root, filename)
        temp_path = path + ".part"
        try:
            with open(temp_path, "xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except Exception as exc:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
            raise WorkbenchError("DOWNLOAD_STAGE_WRITE_FAILED", str(exc),
                                 category=ErrorCategory.IO)
        digest = _sha256(content)
        now = utc_now()
        try:
            with self.store.transaction():
                self.store.connection.execute(
                    "INSERT INTO online_model_downloads("
                    "download_id,candidate_id,status,staged_path,content_hash,size_bytes,"
                    "final_url,format,license_evidence_ref,error_json,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job_id, candidate_id, "STAGED_QUARANTINED", path, digest,
                     len(content), final_url, fmt, candidate["license_evidence_ref"],
                     "{}", now, now),
                )
                self.store.connection.execute(
                    "UPDATE online_model_candidates SET review_status='DOWNLOADED_QUARANTINED',"
                    "updated_at=? WHERE candidate_id=?", (now, candidate_id)
                )
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        return {
            "download_id": job_id,
            "candidate_id": candidate_id,
            "status": "STAGED_QUARANTINED",
            "path": path,
            "format": fmt,
            "size_bytes": len(content),
            "content_hash": digest,
            "final_url": final_url,
            "license_evidence_ref": candidate["license_evidence_ref"],
            "asset_lifecycle_status": "QUARANTINED",
        }
