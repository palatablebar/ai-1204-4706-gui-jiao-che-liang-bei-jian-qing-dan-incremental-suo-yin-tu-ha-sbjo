"""M7 depot_manifest: hash-chained depot release/annulment/rollback ledger and proof certificates."""

from spare_bom_index.depot_manifest.contracts import (
    GenerationProofCertificate,
    LedgerVerificationResult,
    ManifestRecord,
)
from spare_bom_index.depot_manifest.proof_ledger import (
    recompute_generation_active_digest,
    verify_manifest_chain,
    verify_rollback_proof,
)
from spare_bom_index.depot_manifest.service import DepotManifestService

__all__ = [
    "DepotManifestService",
    "GenerationProofCertificate",
    "LedgerVerificationResult",
    "ManifestRecord",
    "recompute_generation_active_digest",
    "verify_manifest_chain",
    "verify_rollback_proof",
]
