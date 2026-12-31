"""Runtime configuration helpers that do not require PyYAML."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from .errors import ErrorCategory, WorkbenchError
from .version import TARGET_SOLIDWORKS, WORKBENCH_VERSION


@dataclass
class RuntimeConfig:
    workbench_version: str = WORKBENCH_VERSION
    solidworks_version: str = TARGET_SOLIDWORKS
    python_executable: str = "python"
    skill_root: Optional[str] = None
    run_root: Optional[str] = None
    asset_root: Optional[str] = None
    strict_compatibility: bool = True

    @classmethod
    def from_environment(cls, overrides=None, environ=None):
        env = os.environ if environ is None else environ
        values = {
            "python_executable": env.get("DSH_SW_PYTHON", "python"),
            "skill_root": env.get("SKILL_ROOT"),
            "run_root": env.get("DSH_SW_RUN_ROOT"),
            "asset_root": env.get("DSH_SW_ASSET_ROOT"),
        }
        values.update(overrides or {})
        config = cls(**values)
        config.validate()
        return config

    def validate(self):
        if self.solidworks_version != TARGET_SOLIDWORKS and self.strict_compatibility:
            raise WorkbenchError(
                "SOLIDWORKS_VERSION_UNSUPPORTED",
                "This workbench baseline targets SolidWorks " + TARGET_SOLIDWORKS,
                category=ErrorCategory.VALIDATION,
                details={"configured": self.solidworks_version,
                         "supported": TARGET_SOLIDWORKS},
            )
        if not self.python_executable or not str(self.python_executable).strip():
            raise WorkbenchError(
                "PYTHON_EXECUTABLE_INVALID",
                "Python executable must be a non-empty command",
                category=ErrorCategory.INPUT,
            )
        return self

    def to_dict(self):
        return {
            "workbench_version": self.workbench_version,
            "solidworks_version": self.solidworks_version,
            "python_executable": self.python_executable,
            "skill_root": self.skill_root,
            "run_root": self.run_root,
            "asset_root": self.asset_root,
            "strict_compatibility": self.strict_compatibility,
        }
