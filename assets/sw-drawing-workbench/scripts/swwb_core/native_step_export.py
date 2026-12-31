"""Native STEP export planning and output-manifest validation."""
from __future__ import absolute_import

import hashlib
import os


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _inside_any_root(path, roots):
    canonical = os.path.realpath(path)
    for root in roots:
        root = os.path.realpath(root)
        try:
            if os.path.commonpath([root, canonical]) == root:
                return True
        except ValueError:
            continue
    return False


class NativeStepExportError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


class NativeStepExportService(object):
    def plan(self, request, allowed_roots):
        if not isinstance(request, dict):
            raise NativeStepExportError("STEP_EXPORT_REQUEST_INVALID", "Request must be an object")
        for key in ("source_revision_id", "source_file_id", "source_path",
                    "source_hash", "configuration", "output_dir", "output_name",
                    "units", "export_options"):
            if request.get(key) is None or request.get(key) == "":
                raise NativeStepExportError("STEP_EXPORT_FIELDS_REQUIRED", "Missing field: " + key)
        if request["units"] != "mm":
            raise NativeStepExportError("STEP_EXPORT_UNITS_UNSUPPORTED", "Only explicit mm export is supported")
        if not os.path.isfile(request["source_path"]) or not os.path.isdir(request["output_dir"]):
            raise NativeStepExportError("STEP_EXPORT_PATH_INVALID", "Source or output directory is missing")
        source_path = os.path.realpath(request["source_path"])
        if not _inside_any_root(source_path, allowed_roots):
            raise NativeStepExportError("STEP_EXPORT_SOURCE_PATH_FORBIDDEN",
                                        "Source file is outside registered library roots")
        if _sha256_file(source_path) != request["source_hash"]:
            raise NativeStepExportError("STEP_EXPORT_SOURCE_HASH_MISMATCH",
                                        "Source file hash does not match the requested baseline")
        output_dir = os.path.realpath(request["output_dir"])
        if not _inside_any_root(output_dir, allowed_roots):
            raise NativeStepExportError("STEP_EXPORT_PATH_FORBIDDEN",
                                        "Output directory is outside registered roots")
        if (request["output_name"] in ("", ".", "..")
                or os.path.basename(request["output_name"]) != request["output_name"]
                or "/" in request["output_name"] or "\\" in request["output_name"]):
            raise NativeStepExportError("STEP_EXPORT_NAME_INVALID", "Output name must be a plain filename")
        if not isinstance(request["export_options"], dict):
            raise NativeStepExportError("STEP_EXPORT_OPTIONS_INVALID",
                                        "export_options must be an explicit object")
        output_path = os.path.realpath(os.path.join(output_dir, request["output_name"]))
        if not _inside_any_root(output_path, allowed_roots):
            raise NativeStepExportError("STEP_EXPORT_PATH_FORBIDDEN",
                                        "Resolved output path is outside registered roots")
        if os.path.exists(output_path):
            raise NativeStepExportError("STEP_EXPORT_OUTPUT_EXISTS", "Refusing to overwrite existing output")
        return {
            "plan_version": "1.0", "source_revision_id": request["source_revision_id"],
            "source_file_id": request["source_file_id"],
            "source_path": source_path,
            "source_hash": request["source_hash"],
            "configuration": request["configuration"], "units": "mm",
            "export_options": dict(request["export_options"]),
            "output_path": output_path, "execution_state": "PLAN_ONLY",
            "machine_validation_state": "MACHINE_VALIDATION_PENDING",
            "overwrite": False,
        }

    def validate_worker_output(self, output_path, source_hash, worker_result):
        if not isinstance(worker_result, dict) or worker_result.get("status") != "STEP_EXPORTED":
            raise NativeStepExportError("STEP_EXPORT_WORKER_UNCONFIRMED",
                                        "Worker did not confirm STEP export")
        if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
            raise NativeStepExportError("STEP_EXPORT_OUTPUT_MISSING", "STEP output is missing or empty")
        with open(output_path, "rb") as handle:
            header = handle.read(4096)
            digest = hashlib.sha256()
            digest.update(header)
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if b"ISO-10303-21" not in header:
            raise NativeStepExportError("STEP_EXPORT_SIGNATURE_INVALID", "STEP Part 21 signature not found")
        return {
            "source_hash": source_hash, "output_hash": "sha256:" + digest.hexdigest(),
            "output_size": os.path.getsize(output_path), "format": "STEP",
            "verification_state": "EXPORT_INTEGRITY_CHECKED_NOT_ENGINEERING_VERIFIED",
            "worker_metadata": dict(worker_result),
        }
