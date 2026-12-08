"""Subpackage for SQLite WAL optimistic generation switching and invalidation broadcast."""

from .contracts import (
    GenerationRollbackCommand,
    GenerationSwitchCommand,
    GenerationTransitionResult,
)
from .service import (
    GrinderGenControllerService,
    PipelineCycleError,
    compute_config_hash,
    validate_stage_dag,
)

__all__ = [
    "GenerationRollbackCommand",
    "GenerationSwitchCommand",
    "GenerationTransitionResult",
    "GrinderGenControllerService",
    "PipelineCycleError",
    "compute_config_hash",
    "validate_stage_dag",
]
