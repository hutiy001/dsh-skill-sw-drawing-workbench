"""Small, dependency-free module execution contract for incremental migration."""

from __future__ import annotations

import hashlib
import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from .errors import ErrorCategory, WorkbenchError
from .version import API_VERSION, SCHEMA_VERSION


class ExecutionStatus(str, Enum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    PARTIAL = "PARTIAL"
    CANCELLED = "CANCELLED"


def stable_fingerprint(value):
    """Return a deterministic SHA-256 fingerprint for JSON-compatible data."""
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


@dataclass
class ModuleContext:
    project_id: str
    revision_id: str
    run_id: str
    stage_id: str
    workspace_root: str
    baseline_fingerprint: str = ""
    unit_system: str = "MM_N_S_KG"
    coordinate_system_id: str = "CS-WORLD"
    actor: str = "workflow-runtime"
    approval_refs: List[str] = field(default_factory=list)
    artifact_refs: List[str] = field(default_factory=list)
    evidence_refs: List[str] = field(default_factory=list)
    capability_snapshot: Dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def validate(self):
        required = {
            "project_id": self.project_id,
            "revision_id": self.revision_id,
            "run_id": self.run_id,
            "stage_id": self.stage_id,
            "workspace_root": self.workspace_root,
        }
        missing = [key for key, value in required.items()
                   if not isinstance(value, str) or not value.strip()]
        if missing:
            raise WorkbenchError(
                "INPUT_INVALID",
                "Missing required context fields: " + ", ".join(missing),
                category=ErrorCategory.INPUT,
                details={"missing": missing},
            )
        if self.schema_version != SCHEMA_VERSION:
            raise WorkbenchError(
                "SCHEMA_VERSION_UNSUPPORTED",
                "Unsupported context schema version: " + str(self.schema_version),
                category=ErrorCategory.SCHEMA,
                details={"supported": SCHEMA_VERSION},
            )
        return self

    def to_dict(self):
        return {
            "context_schema": "swwb.context.v" + self.schema_version,
            "api_version": API_VERSION,
            "project_id": self.project_id,
            "revision_id": self.revision_id,
            "run_id": self.run_id,
            "stage_id": self.stage_id,
            "baseline_fingerprint": self.baseline_fingerprint,
            "workspace_root": self.workspace_root,
            "unit_system": self.unit_system,
            "coordinate_system_id": self.coordinate_system_id,
            "actor": self.actor,
            "approval_refs": list(self.approval_refs),
            "artifact_refs": list(self.artifact_refs),
            "evidence_refs": list(self.evidence_refs),
            "capability_snapshot": dict(self.capability_snapshot),
        }


@dataclass
class ModuleResult:
    module_id: str
    run_id: str
    status: ExecutionStatus
    input_fingerprint: str = ""
    output_artifacts: List[str] = field(default_factory=list)
    evidence_ids: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    errors: List[Dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0
    result_schema: str = "swwb.module-result.v1"

    def to_dict(self):
        return {
            "result_schema": self.result_schema,
            "module_id": self.module_id,
            "run_id": self.run_id,
            "status": self.status.value,
            "input_fingerprint": self.input_fingerprint,
            "output_artifacts": list(self.output_artifacts),
            "evidence_ids": list(self.evidence_ids),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "duration_ms": int(self.duration_ms),
        }


class WorkbenchModule(ABC):
    """Template-method contract. Implementations must avoid hidden side effects."""

    module_id = "unassigned"
    api_version = API_VERSION

    def validate_input(self, context):
        context.validate()

    def prepare(self, context):
        return None

    @abstractmethod
    def execute(self, context):
        """Return a mapping with optional output_artifacts/evidence_ids/warnings."""
        raise NotImplementedError

    def validate_output(self, context, output):
        if not isinstance(output, dict):
            raise WorkbenchError(
                "OUTPUT_INVALID",
                "Module output must be a mapping",
                category=ErrorCategory.VALIDATION,
                details={"actual_type": type(output).__name__},
            )
        return output

    def collect_evidence(self, context, output):
        return list(output.get("evidence_ids", []))

    def compensate(self, context, error):
        """Best-effort compensation hook; not an ACID rollback guarantee."""
        return None

    def run(self, context):
        started = time.monotonic()
        try:
            self.validate_input(context)
            self.prepare(context)
            output = self.validate_output(context, self.execute(context))
            return ModuleResult(
                module_id=self.module_id,
                run_id=context.run_id,
                status=ExecutionStatus.SUCCEEDED,
                input_fingerprint=stable_fingerprint(context.to_dict()),
                output_artifacts=list(output.get("output_artifacts", [])),
                evidence_ids=self.collect_evidence(context, output),
                warnings=list(output.get("warnings", [])),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except WorkbenchError as exc:
            try:
                self.compensate(context, exc)
            except Exception as compensation_error:
                exc.detail.details["compensation_error"] = str(compensation_error)
            return ModuleResult(
                module_id=self.module_id,
                run_id=getattr(context, "run_id", ""),
                status=ExecutionStatus.BLOCKED if exc.detail.category in (
                    ErrorCategory.INPUT, ErrorCategory.SCHEMA, ErrorCategory.VALIDATION
                ) else ExecutionStatus.FAILED,
                input_fingerprint=stable_fingerprint(context.to_dict())
                if isinstance(context, ModuleContext) else "",
                errors=[exc.to_dict()],
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as exc:
            wrapped = WorkbenchError(
                "MODULE_EXECUTION_FAILED",
                str(exc),
                category=ErrorCategory.EXECUTION,
                retryable=False,
                stage=getattr(context, "stage_id", None),
                details={"exception_type": type(exc).__name__},
            )
            try:
                self.compensate(context, wrapped)
            except Exception as compensation_error:
                wrapped.detail.details["compensation_error"] = str(compensation_error)
            return ModuleResult(
                module_id=self.module_id,
                run_id=getattr(context, "run_id", ""),
                status=ExecutionStatus.FAILED,
                errors=[wrapped.to_dict()],
                duration_ms=int((time.monotonic() - started) * 1000),
            )
