"""M3 generation_lock: optimistic-lock generation commits, BOM substitution cycle guard, and pointer switching."""

from spare_bom_index.generation_lock.contracts import (
    CycleCheckResult,
    GenerationCommitReceipt,
    GenerationSwitchReceipt,
    SubstitutionCycleError,
    SubstitutionEdge,
)
from spare_bom_index.generation_lock.service import GenerationLockService

__all__ = [
    "CycleCheckResult",
    "GenerationCommitReceipt",
    "GenerationLockService",
    "GenerationSwitchReceipt",
    "SubstitutionCycleError",
    "SubstitutionEdge",
]
