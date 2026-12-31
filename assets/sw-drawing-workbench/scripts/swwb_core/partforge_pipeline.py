"""PartForge -> STEP -> SolidWorks-native SLDPRT generation pipeline."""
from __future__ import absolute_import

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

from .errors import ErrorCategory, WorkbenchError
from .store import utc_now


_NAME = re.compile(r'^[^<>:"/\\|?*\x00-\x1f]{1,100}$')


def _within(root, path):
    try:
        return os.path.commonpath([os.path.realpath(root), os.path.realpath(path)]) == os.path.realpath(root)
    except ValueError:
        return False


class PartForgeGenerationService:
    """Generate through PartForge in isolation, convert in SW, then index UNVERIFIED."""

    def __init__(self, library, reuse_service, python_executable=None,
                 forge_worker=None, convert_worker=None, timeout_seconds=600):
        self.library = library
        self.store = library.store
        self.reuse_service = reuse_service
        self.python_executable = python_executable or sys.executable
        scripts = os.path.dirname(os.path.dirname(__file__))
        self.forge_worker = os.path.realpath(forge_worker or os.path.join(
            scripts, "partforge_generation_worker.py"))
        self.convert_worker = os.path.realpath(convert_worker or os.path.join(
            scripts, "solidworks_step_to_part_worker.py"))
        self.timeout_seconds = max(30, int(timeout_seconds))

    def _run(self, worker, request_path, code, stage):
        if not os.path.isfile(worker):
            raise WorkbenchError(code + "_WORKER_MISSING",
                                 stage + " worker is missing",
                                 category=ErrorCategory.DEPENDENCY)
        try:
            result = subprocess.run(
                [self.python_executable, worker, request_path],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, universal_newlines=True,
                timeout=self.timeout_seconds, check=False,
            )
        except subprocess.TimeoutExpired:
            raise WorkbenchError(code + "_TIMEOUT", stage + " timed out",
                                 category=ErrorCategory.DEPENDENCY)
        if result.returncode != 0:
            raise WorkbenchError(code + "_FAILED", stage + " worker failed",
                                 category=ErrorCategory.VALIDATION,
                                 details={"returncode": result.returncode,
                                          "stderr": (result.stderr or "")[-4000:]})
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise WorkbenchError(code + "_OUTPUT_INVALID",
                                 stage + " worker returned invalid JSON",
                                 category=ErrorCategory.VALIDATION)

    def generate(self, archetype, spec="", parameters=None, name=None,
                 category="Unclassified", output_dir=None, actor="partforge-generator"):
        if os.name != "nt":
            raise WorkbenchError("SOLIDWORKS_GEOMETRY_WINDOWS_REQUIRED",
                                 "Native SLDPRT generation requires Windows and SolidWorks 2024",
                                 category=ErrorCategory.DEPENDENCY)
        if not isinstance(output_dir, str) or not os.path.isdir(output_dir):
            raise WorkbenchError("PARTFORGE_OUTPUT_DIR_INVALID",
                                 "Output directory must already exist",
                                 category=ErrorCategory.INPUT)
        output_dir = os.path.realpath(output_dir)
        if not any(_within(root, output_dir) for root in self.library.allowed_roots):
            raise WorkbenchError("PARTFORGE_OUTPUT_PATH_FORBIDDEN",
                                 "Output directory must be inside an explicitly allowed library root",
                                 category=ErrorCategory.SECURITY)
        display_name = str(name or archetype).strip()
        if not _NAME.match(display_name):
            raise WorkbenchError("PARTFORGE_OUTPUT_NAME_INVALID",
                                 "Output name must be a plain filename",
                                 category=ErrorCategory.INPUT)
        base_name = display_name[:-7] if display_name.lower().endswith(".sldprt") else display_name
        output_path = os.path.join(output_dir, base_name + ".SLDPRT")
        if os.path.exists(output_path):
            raise WorkbenchError("PARTFORGE_OUTPUT_EXISTS",
                                 "Refusing to overwrite an existing SLDPRT",
                                 category=ErrorCategory.SECURITY)
        if not isinstance(parameters or {}, dict):
            raise WorkbenchError("PARTFORGE_PARAMETERS_INVALID",
                                 "PartForge parameters must be an object",
                                 category=ErrorCategory.INPUT)

        stage_dir = tempfile.mkdtemp(prefix=".swwb-partforge-", dir=output_dir)
        step_path = os.path.join(stage_dir, "generated.step")
        forge_request = os.path.join(stage_dir, "forge-request.json")
        convert_request = os.path.join(stage_dir, "convert-request.json")
        try:
            with open(forge_request, "w", encoding="utf-8") as handle:
                json.dump({"archetype": archetype, "spec": spec or "",
                           "parameters": dict(parameters or {}),
                           "name": display_name, "step_path": step_path},
                          handle, ensure_ascii=False)
            forge_result = self._run(self.forge_worker, forge_request,
                                     "PARTFORGE_GENERATION", "PartForge")
            if forge_result.get("status") != "PARTFORGE_STEP_GENERATED":
                raise WorkbenchError("PARTFORGE_GENERATION_UNCONFIRMED",
                                     "PartForge did not confirm STEP generation",
                                     category=ErrorCategory.VALIDATION)
            if not os.path.isfile(step_path) or os.path.getsize(step_path) <= 0:
                raise WorkbenchError("PARTFORGE_STEP_MISSING",
                                     "PartForge STEP output is missing",
                                     category=ErrorCategory.IO)
            with open(convert_request, "w", encoding="utf-8") as handle:
                json.dump({"step_path": step_path, "output_path": output_path},
                          handle, ensure_ascii=False)
            convert_result = self._run(self.convert_worker, convert_request,
                                       "SOLIDWORKS_STEP_CONVERSION", "SolidWorks STEP conversion")
            if convert_result.get("status") != "STEP_CONVERTED_TO_NATIVE_SLDPRT":
                raise WorkbenchError("SOLIDWORKS_STEP_CONVERSION_UNCONFIRMED",
                                     "SolidWorks did not confirm native SLDPRT conversion",
                                     category=ErrorCategory.VALIDATION)
            manifest = {
                "generation_method": "PARTFORGE_BUILD123D_TO_SOLIDWORKS_SLDPRT",
                "archetype": forge_result.get("archetype"),
                "spec": spec or "",
                "parameters": forge_result.get("parameters") or dict(parameters or {}),
                "partforge_manifest": forge_result.get("partforge_manifest") or {},
                "solidworks_conversion": convert_result,
                "created_at": utc_now(),
                "standard_verified": bool(forge_result.get("standard_verified")),
                "verification_state": "GENERATED_NOT_ENGINEERING_VERIFIED",
                "native_history_note": "STEP import preserves editable B-rep geometry but not PartForge feature history.",
            }
            registration = self.reuse_service.register_generated_part(
                base_name, category, output_path, manifest,
                geometry_profile=convert_result.get("geometry_profile"),
                interface_profile=convert_result.get("interface_profile"),
                actor=actor,
            )
            return {
                "status": "REGISTERED_UNVERIFIED",
                "output_path": output_path,
                "partforge": forge_result,
                "solidworks": convert_result,
                "registration": registration,
                "engineering_verification": "NOT_PERFORMED",
            }
        except Exception:
            if os.path.isfile(output_path):
                try:
                    os.remove(output_path)
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
