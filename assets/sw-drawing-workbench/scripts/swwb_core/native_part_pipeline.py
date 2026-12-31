"""Copy-on-write SolidWorks part editing with explicit dimension baselines.

Only a current VERIFIED source revision can be derived. The source file is
hashed before and after the isolated worker; edits are applied to a staged copy.
"""
from __future__ import absolute_import

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

from .errors import ErrorCategory, WorkbenchError
from .store import utc_now


_DIMENSION_NAME = re.compile(r"^[A-Za-z0-9_@.\-]{1,128}$")
_OUTPUT_NAME = re.compile(r'^[^<>:"/\\|?*\x00-\x1f]{1,100}


def _hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _finite(value, field, positive=False):
    if isinstance(value, bool):
        raise WorkbenchError("NATIVE_PART_INPUT_INVALID", field + " must be numeric",
                             category=ErrorCategory.INPUT)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise WorkbenchError("NATIVE_PART_INPUT_INVALID", field + " must be numeric",
                             category=ErrorCategory.INPUT)
    if not math.isfinite(number) or (positive and number <= 0):
        raise WorkbenchError("NATIVE_PART_INPUT_INVALID",
                             field + (" must be finite and positive" if positive else " must be finite"),
                             category=ErrorCategory.INPUT)
    return number


def _within(root, path):
    try:
        return os.path.commonpath([os.path.realpath(root), os.path.realpath(path)]) == os.path.realpath(root)
    except ValueError:
        return False


def validate_dimension_changes(changes):
    if not isinstance(changes, list) or not changes:
        raise WorkbenchError("NATIVE_PART_DIMENSIONS_REQUIRED",
                             "At least one explicit dimension change is required",
                             category=ErrorCategory.INPUT)
    seen = set()
    normalized = []
    for index, item in enumerate(changes):
        if not isinstance(item, dict):
            raise WorkbenchError("NATIVE_PART_INPUT_INVALID",
                                 "Each dimension change must be an object",
                                 category=ErrorCategory.INPUT)
        name = str(item.get("name") or "")
        if not _DIMENSION_NAME.match(name) or name in seen:
            raise WorkbenchError("NATIVE_PART_DIMENSION_NAME_INVALID",
                                 "Dimension names must be unique SolidWorks IDs such as D1@Sketch1",
                                 category=ErrorCategory.INPUT)
        seen.add(name)
        expected = _finite(item.get("expected_current_mm"), name + ".expected_current_mm", True)
        value = _finite(item.get("value_mm"), name + ".value_mm", True)
        minimum = _finite(item.get("min_mm"), name + ".min_mm", True)
        maximum = _finite(item.get("max_mm"), name + ".max_mm", True)
        tolerance = _finite(item.get("baseline_tolerance_mm", 0.01),
                            name + ".baseline_tolerance_mm", True)
        if minimum > maximum or value < minimum or value > maximum:
            raise WorkbenchError("NATIVE_PART_DIMENSION_OUT_OF_RANGE",
                                 "Requested dimension is outside its approved engineering bounds",
                                 category=ErrorCategory.VALIDATION,
                                 details={"name": name, "value_mm": value,
                                          "min_mm": minimum, "max_mm": maximum})
        normalized.append({
            "name": name, "expected_current_mm": expected, "value_mm": value,
            "min_mm": minimum, "max_mm": maximum,
            "baseline_tolerance_mm": tolerance, "unit": "mm",
        })
    return normalized


class NativePartDerivationService:
    """Plan, stage, execute and register a native SLDPRT copy-on-write derivation."""

    def __init__(self, library, reuse_service, worker_path=None,
                 python_executable=None, timeout_seconds=300):
        self.library = library
        self.store = library.store
        self.reuse_service = reuse_service
        self.python_executable = python_executable or sys.executable
        self.timeout_seconds = max(10, int(timeout_seconds))
        self.worker_path = os.path.realpath(worker_path or os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "solidworks_part_edit_worker.py"
        ))

    def plan(self, source_asset_revision_id, source_file_id, output_dir,
             output_name, dimension_changes):
        revision = self.store.get_row("asset_revisions", "asset_revision_id",
                                      source_asset_revision_id)
        if not revision or revision["status"] != "ACTIVE":
            raise WorkbenchError("NATIVE_PART_SOURCE_REVISION_INVALID",
                                 "Source revision must exist and be ACTIVE",
                                 category=ErrorCategory.VALIDATION)
        asset = self.store.get_row("assets", "asset_id", revision["asset_id"])
        if (not asset or asset["current_revision_id"] != source_asset_revision_id
                or asset["lifecycle_status"] != "VERIFIED"):
            raise WorkbenchError("NATIVE_PART_SOURCE_NOT_VERIFIED",
                                 "Copy-on-write editing requires a current VERIFIED source asset",
                                 category=ErrorCategory.VALIDATION)
        row = self.store.connection.execute(
            "SELECT * FROM physical_files WHERE file_id=? AND asset_revision_id=?",
            (source_file_id, source_asset_revision_id),
        ).fetchone()
        if not row or row["status"] != "ACTIVE" or row["format"] != "SLDPRT":
            raise WorkbenchError("NATIVE_PART_SOURCE_FILE_INVALID",
                                 "Source must be an ACTIVE SLDPRT file on the selected revision",
                                 category=ErrorCategory.VALIDATION)
        source_path = self.library._resolve_allowed_file(row["path"])
        source_hash = _hash(source_path)
        if source_hash != row["content_hash"]:
            raise WorkbenchError("NATIVE_PART_SOURCE_HASH_MISMATCH",
                                 "Source changed after indexing; rescan and review before editing",
                                 category=ErrorCategory.SECURITY)
        if not isinstance(output_name, str) or not _OUTPUT_NAME.match(output_name.strip()):
            raise WorkbenchError("NATIVE_PART_OUTPUT_NAME_INVALID",
                                 "Output name must be a plain filename without path separators",
                                 category=ErrorCategory.INPUT)
        name = output_name.strip()
        if not name.lower().endswith(".sldprt"):
            name += ".SLDPRT"
        if not os.path.isdir(output_dir):
            raise WorkbenchError("NATIVE_PART_OUTPUT_DIR_MISSING",
                                 "Output directory must already exist inside a registered model-library root",
                                 category=ErrorCategory.IO)
        output_dir = os.path.realpath(output_dir)
        if not any(_within(root, output_dir) for root in self.library.allowed_roots):
            raise WorkbenchError("NATIVE_PART_OUTPUT_PATH_FORBIDDEN",
                                 "Output directory must be inside an explicitly allowed library root",
                                 category=ErrorCategory.SECURITY)
        output_path = os.path.join(output_dir, name)
        if os.path.exists(output_path):
            raise WorkbenchError("NATIVE_PART_OUTPUT_EXISTS",
                                 "Refusing to overwrite an existing output file",
                                 category=ErrorCategory.SECURITY)
        changes = validate_dimension_changes(dimension_changes)
        return {
            "status": "PLANNED", "source_asset_id": asset["asset_id"],
            "source_asset_revision_id": source_asset_revision_id,
            "source_file_id": source_file_id, "source_path": source_path,
            "source_content_hash": source_hash, "output_path": output_path,
            "output_name": os.path.splitext(name)[0], "dimension_changes": changes,
            "operation": "COPY_ON_WRITE_NAMED_DRIVING_DIMENSION_EDIT",
            "source_modified": False, "requires_solidworks_2024": True,
        }

    def execute(self, source_asset_revision_id, source_file_id, output_dir,
                output_name, dimension_changes, actor="native-part-deriver"):
        plan = self.plan(source_asset_revision_id, source_file_id, output_dir,
                         output_name, dimension_changes)
        if os.name != "nt":
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_WINDOWS_REQUIRED",
                                 "Native SLDPRT editing requires Windows and SolidWorks 2024",
                                 category=ErrorCategory.DEPENDENCY)
        if not os.path.isfile(self.worker_path):
            raise WorkbenchError("NATIVE_PART_WORKER_MISSING",
                                 "SolidWorks native part edit worker is missing",
                                 category=ErrorCategory.DEPENDENCY)
        stage_dir = tempfile.mkdtemp(prefix=".swwb-stage-", dir=output_dir)
        stage_path = os.path.join(stage_dir, "source-copy.sldprt")
        request_path = os.path.join(stage_dir, "request.json")
        try:
            shutil.copy2(plan["source_path"], stage_path)
            request = {
                "input_path": stage_path, "output_path": plan["output_path"],
                "dimensions": plan["dimension_changes"],
            }
            with open(request_path, "w", encoding="utf-8") as handle:
                json.dump(request, handle, ensure_ascii=False)
            try:
                completed = subprocess.run(
                    [self.python_executable, self.worker_path, request_path],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, universal_newlines=True,
                    timeout=self.timeout_seconds, check=False,
                )
            except subprocess.TimeoutExpired:
                raise WorkbenchError("NATIVE_PART_EDIT_TIMEOUT",
                                     "SolidWorks native edit exceeded its time limit",
                                     category=ErrorCategory.DEPENDENCY)
            if completed.returncode != 0:
                raise WorkbenchError("NATIVE_PART_EDIT_FAILED",
                                     "SolidWorks native edit worker failed",
                                     category=ErrorCategory.VALIDATION,
                                     details={"returncode": completed.returncode,
                                              "stderr": (completed.stderr or "")[-4000:]})
            try:
                metrics = json.loads(completed.stdout)
            except ValueError:
                raise WorkbenchError("NATIVE_PART_EDIT_OUTPUT_INVALID",
                                     "SolidWorks worker did not return valid JSON",
                                     category=ErrorCategory.VALIDATION)
            if metrics.get("status") != "EDITED_AND_REBUILT":
                raise WorkbenchError("NATIVE_PART_EDIT_UNCONFIRMED",
                                     "SolidWorks worker did not confirm rebuild and dimension read-back",
                                     category=ErrorCategory.VALIDATION)
            if not os.path.isfile(plan["output_path"]) or os.path.getsize(plan["output_path"]) <= 0:
                raise WorkbenchError("NATIVE_PART_OUTPUT_MISSING",
                                     "SolidWorks did not create the derived SLDPRT",
                                     category=ErrorCategory.IO)
            if _hash(plan["source_path"]) != plan["source_content_hash"]:
                raise WorkbenchError("NATIVE_PART_SOURCE_MODIFIED",
                                     "Source file hash changed during copy-on-write editing",
                                     category=ErrorCategory.SECURITY)
            manifest = {
                "generation_method": "SOLIDWORKS_NATIVE_DIMENSION_EDIT",
                "source_asset_revision_id": source_asset_revision_id,
                "source_file_id": source_file_id,
                "source_content_hash": plan["source_content_hash"],
                "operation": plan["operation"],
                "parameters": {"dimensions": plan["dimension_changes"]},
                "worker_metrics": metrics,
                "created_at": utc_now(),
                "verification_state": "GENERATED_NOT_ENGINEERING_VERIFIED",
            }
            geometry = metrics.get("geometry_profile")
            interfaces = metrics.get("interface_profile")
            registered = self.reuse_service.register_generated_part(
                plan["output_name"], "Derived " + str(
                    self.store.get_row("assets", "asset_id", plan["source_asset_id"])["category"]
                    or "Part"
                ), plan["output_path"], manifest,
                geometry_profile=geometry, interface_profile=interfaces, actor=actor,
            )
            return {
                "status": "REGISTERED_UNVERIFIED", "plan": plan,
                "worker_metrics": metrics, "registration": registered,
                "source_modified": False,
                "verification_state": "GENERATED_NOT_ENGINEERING_VERIFIED",
            }
        except Exception:
            if os.path.isfile(plan["output_path"]):
                try:
                    os.remove(plan["output_path"])
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
)


def _hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _finite(value, field, positive=False):
    if isinstance(value, bool):
        raise WorkbenchError("NATIVE_PART_INPUT_INVALID", field + " must be numeric",
                             category=ErrorCategory.INPUT)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise WorkbenchError("NATIVE_PART_INPUT_INVALID", field + " must be numeric",
                             category=ErrorCategory.INPUT)
    if not math.isfinite(number) or (positive and number <= 0):
        raise WorkbenchError("NATIVE_PART_INPUT_INVALID",
                             field + (" must be finite and positive" if positive else " must be finite"),
                             category=ErrorCategory.INPUT)
    return number


def _within(root, path):
    try:
        return os.path.commonpath([os.path.realpath(root), os.path.realpath(path)]) == os.path.realpath(root)
    except ValueError:
        return False


def validate_dimension_changes(changes):
    if not isinstance(changes, list) or not changes:
        raise WorkbenchError("NATIVE_PART_DIMENSIONS_REQUIRED",
                             "At least one explicit dimension change is required",
                             category=ErrorCategory.INPUT)
    seen = set()
    normalized = []
    for index, item in enumerate(changes):
        if not isinstance(item, dict):
            raise WorkbenchError("NATIVE_PART_INPUT_INVALID",
                                 "Each dimension change must be an object",
                                 category=ErrorCategory.INPUT)
        name = str(item.get("name") or "")
        if not _DIMENSION_NAME.match(name) or name in seen:
            raise WorkbenchError("NATIVE_PART_DIMENSION_NAME_INVALID",
                                 "Dimension names must be unique SolidWorks IDs such as D1@Sketch1",
                                 category=ErrorCategory.INPUT)
        seen.add(name)
        expected = _finite(item.get("expected_current_mm"), name + ".expected_current_mm", True)
        value = _finite(item.get("value_mm"), name + ".value_mm", True)
        minimum = _finite(item.get("min_mm"), name + ".min_mm", True)
        maximum = _finite(item.get("max_mm"), name + ".max_mm", True)
        tolerance = _finite(item.get("baseline_tolerance_mm", 0.01),
                            name + ".baseline_tolerance_mm", True)
        if minimum > maximum or value < minimum or value > maximum:
            raise WorkbenchError("NATIVE_PART_DIMENSION_OUT_OF_RANGE",
                                 "Requested dimension is outside its approved engineering bounds",
                                 category=ErrorCategory.VALIDATION,
                                 details={"name": name, "value_mm": value,
                                          "min_mm": minimum, "max_mm": maximum})
        normalized.append({
            "name": name, "expected_current_mm": expected, "value_mm": value,
            "min_mm": minimum, "max_mm": maximum,
            "baseline_tolerance_mm": tolerance, "unit": "mm",
        })
    return normalized


class NativePartDerivationService:
    """Plan, stage, execute and register a native SLDPRT copy-on-write derivation."""

    def __init__(self, library, reuse_service, worker_path=None,
                 python_executable=None, timeout_seconds=300):
        self.library = library
        self.store = library.store
        self.reuse_service = reuse_service
        self.python_executable = python_executable or sys.executable
        self.timeout_seconds = max(10, int(timeout_seconds))
        self.worker_path = os.path.realpath(worker_path or os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "solidworks_part_edit_worker.py"
        ))

    def plan(self, source_asset_revision_id, source_file_id, output_dir,
             output_name, dimension_changes):
        revision = self.store.get_row("asset_revisions", "asset_revision_id",
                                      source_asset_revision_id)
        if not revision or revision["status"] != "ACTIVE":
            raise WorkbenchError("NATIVE_PART_SOURCE_REVISION_INVALID",
                                 "Source revision must exist and be ACTIVE",
                                 category=ErrorCategory.VALIDATION)
        asset = self.store.get_row("assets", "asset_id", revision["asset_id"])
        if (not asset or asset["current_revision_id"] != source_asset_revision_id
                or asset["lifecycle_status"] != "VERIFIED"):
            raise WorkbenchError("NATIVE_PART_SOURCE_NOT_VERIFIED",
                                 "Copy-on-write editing requires a current VERIFIED source asset",
                                 category=ErrorCategory.VALIDATION)
        row = self.store.connection.execute(
            "SELECT * FROM physical_files WHERE file_id=? AND asset_revision_id=?",
            (source_file_id, source_asset_revision_id),
        ).fetchone()
        if not row or row["status"] != "ACTIVE" or row["format"] != "SLDPRT":
            raise WorkbenchError("NATIVE_PART_SOURCE_FILE_INVALID",
                                 "Source must be an ACTIVE SLDPRT file on the selected revision",
                                 category=ErrorCategory.VALIDATION)
        source_path = self.library._resolve_allowed_file(row["path"])
        source_hash = _hash(source_path)
        if source_hash != row["content_hash"]:
            raise WorkbenchError("NATIVE_PART_SOURCE_HASH_MISMATCH",
                                 "Source changed after indexing; rescan and review before editing",
                                 category=ErrorCategory.SECURITY)
        if not isinstance(output_name, str) or not _OUTPUT_NAME.match(output_name.strip()):
            raise WorkbenchError("NATIVE_PART_OUTPUT_NAME_INVALID",
                                 "Output name must be a plain filename without path separators",
                                 category=ErrorCategory.INPUT)
        name = output_name.strip()
        if not name.lower().endswith(".sldprt"):
            name += ".SLDPRT"
        if not os.path.isdir(output_dir):
            raise WorkbenchError("NATIVE_PART_OUTPUT_DIR_MISSING",
                                 "Output directory must already exist inside a registered model-library root",
                                 category=ErrorCategory.IO)
        output_dir = os.path.realpath(output_dir)
        if not any(_within(root, output_dir) for root in self.library.allowed_roots):
            raise WorkbenchError("NATIVE_PART_OUTPUT_PATH_FORBIDDEN",
                                 "Output directory must be inside an explicitly allowed library root",
                                 category=ErrorCategory.SECURITY)
        output_path = os.path.join(output_dir, name)
        if os.path.exists(output_path):
            raise WorkbenchError("NATIVE_PART_OUTPUT_EXISTS",
                                 "Refusing to overwrite an existing output file",
                                 category=ErrorCategory.SECURITY)
        changes = validate_dimension_changes(dimension_changes)
        return {
            "status": "PLANNED", "source_asset_id": asset["asset_id"],
            "source_asset_revision_id": source_asset_revision_id,
            "source_file_id": source_file_id, "source_path": source_path,
            "source_content_hash": source_hash, "output_path": output_path,
            "output_name": os.path.splitext(name)[0], "dimension_changes": changes,
            "operation": "COPY_ON_WRITE_NAMED_DRIVING_DIMENSION_EDIT",
            "source_modified": False, "requires_solidworks_2024": True,
        }

    def execute(self, source_asset_revision_id, source_file_id, output_dir,
                output_name, dimension_changes, actor="native-part-deriver"):
        plan = self.plan(source_asset_revision_id, source_file_id, output_dir,
                         output_name, dimension_changes)
        if os.name != "nt":
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_WINDOWS_REQUIRED",
                                 "Native SLDPRT editing requires Windows and SolidWorks 2024",
                                 category=ErrorCategory.DEPENDENCY)
        if not os.path.isfile(self.worker_path):
            raise WorkbenchError("NATIVE_PART_WORKER_MISSING",
                                 "SolidWorks native part edit worker is missing",
                                 category=ErrorCategory.DEPENDENCY)
        stage_dir = tempfile.mkdtemp(prefix=".swwb-stage-", dir=plan["output_path"] and output_dir)
        stage_path = os.path.join(stage_dir, "source-copy.sldprt")
        request_path = os.path.join(stage_dir, "request.json")
        try:
            shutil.copy2(plan["source_path"], stage_path)
            request = {
                "input_path": stage_path, "output_path": plan["output_path"],
                "dimensions": plan["dimension_changes"],
            }
            with open(request_path, "w", encoding="utf-8") as handle:
                json.dump(request, handle, ensure_ascii=False)
            try:
                completed = subprocess.run(
                    [self.python_executable, self.worker_path, request_path],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, universal_newlines=True,
                    timeout=self.timeout_seconds, check=False,
                )
            except subprocess.TimeoutExpired:
                raise WorkbenchError("NATIVE_PART_EDIT_TIMEOUT",
                                     "SolidWorks native edit exceeded its time limit",
                                     category=ErrorCategory.DEPENDENCY)
            if completed.returncode != 0:
                raise WorkbenchError("NATIVE_PART_EDIT_FAILED",
                                     "SolidWorks native edit worker failed",
                                     category=ErrorCategory.VALIDATION,
                                     details={"returncode": completed.returncode,
                                              "stderr": (completed.stderr or "")[-4000:]})
            try:
                metrics = json.loads(completed.stdout)
            except ValueError:
                raise WorkbenchError("NATIVE_PART_EDIT_OUTPUT_INVALID",
                                     "SolidWorks worker did not return valid JSON",
                                     category=ErrorCategory.VALIDATION)
            if metrics.get("status") != "EDITED_AND_REBUILT":
                raise WorkbenchError("NATIVE_PART_EDIT_UNCONFIRMED",
                                     "SolidWorks worker did not confirm rebuild and dimension read-back",
                                     category=ErrorCategory.VALIDATION)
            if not os.path.isfile(plan["output_path"]) or os.path.getsize(plan["output_path"]) <= 0:
                raise WorkbenchError("NATIVE_PART_OUTPUT_MISSING",
                                     "SolidWorks did not create the derived SLDPRT",
                                     category=ErrorCategory.IO)
            if _hash(plan["source_path"]) != plan["source_content_hash"]:
                raise WorkbenchError("NATIVE_PART_SOURCE_MODIFIED",
                                     "Source file hash changed during copy-on-write editing",
                                     category=ErrorCategory.SECURITY)
            manifest = {
                "generation_method": "SOLIDWORKS_NATIVE_DIMENSION_EDIT",
                "source_asset_revision_id": source_asset_revision_id,
                "source_file_id": source_file_id,
                "source_content_hash": plan["source_content_hash"],
                "operation": plan["operation"],
                "parameters": {"dimensions": plan["dimension_changes"]},
                "worker_metrics": metrics,
                "created_at": utc_now(),
                "verification_state": "GENERATED_NOT_ENGINEERING_VERIFIED",
            }
            geometry = metrics.get("geometry_profile")
            interfaces = metrics.get("interface_profile")
            registered = self.reuse_service.register_generated_part(
                plan["output_name"], "Derived " + str(
                    self.store.get_row("assets", "asset_id", plan["source_asset_id"])["category"]
                    or "Part"
                ), plan["output_path"], manifest,
                geometry_profile=geometry, interface_profile=interfaces, actor=actor,
            )
            return {
                "status": "REGISTERED_UNVERIFIED", "plan": plan,
                "worker_metrics": metrics, "registration": registered,
                "source_modified": False,
                "verification_state": "GENERATED_NOT_ENGINEERING_VERIFIED",
            }
        except Exception:
            if os.path.isfile(plan["output_path"]):
                try:
                    os.remove(plan["output_path"])
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
