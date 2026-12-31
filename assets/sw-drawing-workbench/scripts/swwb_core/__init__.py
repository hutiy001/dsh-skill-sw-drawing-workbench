"""SW Workbench V2 core compatibility foundation."""

from .errors import ErrorCategory, WorkbenchError
from .protocol import ExecutionStatus, ModuleContext, ModuleResult, WorkbenchModule
from .version import API_VERSION, SCHEMA_VERSION, WORKBENCH_VERSION

__all__ = [
    "API_VERSION",
    "SCHEMA_VERSION",
    "WORKBENCH_VERSION",
    "ErrorCategory",
    "WorkbenchError",
    "ExecutionStatus",
    "ModuleContext",
    "ModuleResult",
    "WorkbenchModule",
]
