"""SW Workbench V2 core compatibility foundation."""

from .errors import ErrorCategory, WorkbenchError
from .error_codes import ErrorCode, is_known_error_code
from .protocol import ExecutionStatus, ModuleContext, ModuleResult, WorkbenchModule
from .version import API_VERSION, SCHEMA_VERSION, WORKBENCH_VERSION
from .store import WorkbenchStore
from .projects import ProjectManager
from .revisions import RevisionManager
from .artifacts import ArtifactRegistry, sha256_file
from .evidence import EvidenceBus
from .dependencies import DependencyGraph
from .asset_library import AssetLibrary
from .online_catalog import (
    CatalogCandidate, CatalogProvider, CallableCatalogProvider, CatalogSearchService,
)
from .download_manager import CADDownloadManager
from .manufacturer_catalog import ManufacturerFeedProvider
from .step_geometry import CadQuerySTEPBackend, STEPGeometryAnalyzer
from .part_reuse import PartReuseService
from .library_geometry import GeometryFingerprintService, SolidWorksNativePartBackend
from .native_part_pipeline import NativePartDerivationService, validate_dimension_changes
from .partforge_pipeline import PartForgeGenerationService
from .feature_graph import (FeatureGraphError, FeatureGraphValidator, FeatureGraphPlanner, FeatureGraphSerializer)
from .reference_rebind import ReferenceRebindError, ReferenceRebindService
from .engineering_acceptance import EngineeringAcceptanceService
from .fmea import generate_fmea
from .feature_edit_pipeline import FeatureEditPlanError, FeatureEditPlanner
from .native_step_export import NativeStepExportError, NativeStepExportService
from .worker_protocol import WorkerProtocolError, create_worker_request, validate_worker_response
from .design_workflow import DesignWorkflowError, DesignWorkflowPlanner
from .workflow_engine import WorkflowEngine, WorkflowError

__all__ = [
    "API_VERSION",
    "SCHEMA_VERSION",
    "WORKBENCH_VERSION",
    "ErrorCategory",
    "ErrorCode",
    "is_known_error_code",
    "WorkbenchError",
    "ExecutionStatus",
    "ModuleContext",
    "ModuleResult",
    "WorkbenchModule",
    "WorkbenchStore",
    "ProjectManager",
    "RevisionManager",
    "ArtifactRegistry",
    "EvidenceBus",
    "DependencyGraph",
    "AssetLibrary",
    "CatalogCandidate",
    "CatalogProvider",
    "CallableCatalogProvider",
    "CatalogSearchService",
    "CADDownloadManager",
    "ManufacturerFeedProvider",
    "CadQuerySTEPBackend",
    "STEPGeometryAnalyzer",
    "PartReuseService",
    "GeometryFingerprintService",
    "SolidWorksNativePartBackend",
    "NativePartDerivationService",
    "PartForgeGenerationService",
    "FeatureGraphError",
    "FeatureGraphValidator",
    "FeatureGraphPlanner",
    "FeatureGraphSerializer",
    "ReferenceRebindError",
    "ReferenceRebindService",
    "EngineeringAcceptanceService",
    "generate_fmea",
    "FeatureEditPlanError",
    "FeatureEditPlanner",
    "NativeStepExportError",
    "NativeStepExportService",
    "WorkerProtocolError",
    "create_worker_request",
    "validate_worker_response",
    "DesignWorkflowError",
    "DesignWorkflowPlanner",
    "WorkflowEngine",
    "WorkflowError",
    "validate_dimension_changes",
    "sha256_file",
    "WorkerSupervisor",
    "WorkerSupervisorError",
    "WorkflowWorkerAdapter",
]

from .worker_supervisor import WorkerSupervisor, WorkerSupervisorError
from .workflow_dispatcher import WorkflowWorkerAdapter
