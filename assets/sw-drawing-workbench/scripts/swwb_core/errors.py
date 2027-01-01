"""Structured errors shared by V2 modules; no external dependencies."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class ErrorCategory(str, Enum):
    INPUT = "INPUT"
    SCHEMA = "SCHEMA"
    VALIDATION = "VALIDATION"
    DEPENDENCY = "DEPENDENCY"
    EXECUTION = "EXECUTION"
    IO = "IO"
    SECURITY = "SECURITY"
    RECOVERY = "RECOVERY"
    INTERNAL = "INTERNAL"


@dataclass
class ErrorDetail:
    code: str
    category: ErrorCategory
    message: str
    retryable: bool = False
    stage: Optional[str] = None
    artifact_refs: list = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        return {
            "code": self.code,
            "category": self.category.value,
            "message": self.message,
            "retryable": self.retryable,
            "stage": self.stage,
            "artifact_refs": list(self.artifact_refs),
            "details": dict(self.details),
        }


class WorkbenchError(Exception):
    """Expected operational error carrying a machine-readable error detail."""

    def __init__(
        self,
        code,
        message,
        category=ErrorCategory.INTERNAL,
        retryable=False,
        stage=None,
        artifact_refs=None,
        details=None,
    ):
        super().__init__(message)
        self.detail = ErrorDetail(
            code=str(code),
            category=category if isinstance(category, ErrorCategory) else ErrorCategory(category),
            message=str(message),
            retryable=bool(retryable),
            stage=stage,
            artifact_refs=list(artifact_refs or []),
            details=dict(details or {}),
        )

    def to_dict(self):
        return self.detail.to_dict()
