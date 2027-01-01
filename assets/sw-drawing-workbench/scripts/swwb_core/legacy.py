"""Safe subprocess adapter for legacy scripts; preserves their CLI and exit codes."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Optional

from .errors import ErrorCategory, WorkbenchError


@dataclass
class LegacyExecution:
    script: str
    argv: List[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def succeeded(self):
        return self.returncode == 0


class LegacyScriptAdapter:
    """Invoke an existing script without shell interpolation or CLI rewriting."""

    def __init__(self, scripts_root, python_executable=None):
        self.scripts_root = os.path.realpath(os.path.abspath(scripts_root))
        self.python_executable = python_executable or sys.executable

    def resolve_script(self, script):
        candidate = os.path.realpath(os.path.abspath(os.path.join(self.scripts_root, script)))
        try:
            inside = os.path.commonpath([self.scripts_root, candidate]) == self.scripts_root
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(candidate) or not candidate.lower().endswith(".py"):
            raise WorkbenchError(
                "LEGACY_SCRIPT_NOT_ALLOWED",
                "Legacy script must be an existing .py file under scripts_root",
                category=ErrorCategory.SECURITY,
                details={"script": str(script)},
            )
        return candidate

    def run(self, script, argv=None, cwd=None, timeout=None, env=None):
        resolved = self.resolve_script(script)
        working_dir = os.path.abspath(cwd or os.path.dirname(self.scripts_root))
        command = [self.python_executable, resolved] + [str(arg) for arg in (argv or [])]
        try:
            completed = subprocess.run(
                command,
                cwd=working_dir,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkbenchError(
                "LEGACY_SCRIPT_TIMEOUT",
                "Legacy script exceeded its execution timeout",
                category=ErrorCategory.EXECUTION,
                retryable=False,
                details={"script": resolved, "timeout": timeout},
            ) from exc
        return LegacyExecution(
            script=resolved,
            argv=[str(arg) for arg in (argv or [])],
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )
