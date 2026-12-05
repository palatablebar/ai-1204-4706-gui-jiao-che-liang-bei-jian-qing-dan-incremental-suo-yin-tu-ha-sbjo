"""Service facade for depot BOM lifecycle manifests and verifiable generation proof certificates."""

from __future__ import annotations

import hashlib
from typing import Any

from spare_bom_index.core.bom_store import BomStore
from spare_bom_index.depot_manifest.contracts import (
    GenerationProofCertificate,
    LedgerVerificationResult,
    ManifestRecord,
)
from spare_bom_index.depot_manifest.proof_ledger import (
    build_generation_certificate,
    render_certificate_text,
    verify_manifest_chain,
)
from spare_bom_index.drawing_annulment.contracts import (
    AnnulmentOrderReceipt,
    RollbackExecutionReceipt,
)
from spare_bom_index.drift_verifier.contracts import DriftAuditReport
from spare_bom_index.generation_lock.contracts import GenerationCommitReceipt


class DepotManifestService:
    """Maintains hash-chained operational ledgers and issues verifiable generation proof certificates."""

    def __init__(self, store: BomStore, depot_id: str = "BJ-EMU-DEPOT-01") -> None:
        self.store = store
        self.depot_id = depot_id

    def _next_manifest_id(self, event_type: str, seed: str) -> str:
        existing_count = len(self.store.list_manifests()) + 1
        tag = hashlib.sha1(f"{existing_count}:{event_type}:{seed}".encode("utf-8")).hexdigest()[:8]
        return f"MF-{existing_count:04d}-{event_type}-{tag}"

    def record_publish(self, receipt: GenerationCommitReceipt) -> ManifestRecord:
        """Append a PUBLISH manifest record after committing a BOM generation."""
        summary = {
            "depot_id": self.depot_id,
            "changeset_id": receipt.changeset_id,
            "doc_count": receipt.doc_count,
            "index_digest": receipt.index_digest,
            "substitution_edge_count": receipt.substitution_edge_count,
        }
        raw = self.store.append_manifest_entry(
            manifest_id=self._next_manifest_id("PUBLISH", receipt.generation_id),
            event_type="PUBLISH",
            generation_id=receipt.generation_id,
            previous_generation_id=receipt.parent_generation_id,
            lock_version=receipt.new_lock_version,
            active_digest=receipt.active_digest,
            summary=summary,
        )
        return ManifestRecord.from_dict(raw)

    def record_annulment(self, receipt: AnnulmentOrderReceipt) -> ManifestRecord:
        """Append an ANNUL manifest record after writing drawing annulment tombstones."""
        summary = {
            "depot_id": self.depot_id,
            "order_id": receipt.order_id,
            "canonical_revoked_drawings": list(receipt.canonical_revoked_drawings),
            "affected_part_count": len(receipt.affected_parts),
            "surviving_part_count": receipt.surviving_part_count,
            "recommended_rollback": receipt.rollback_plan.recommended_generation_id,
            "auto_rolled_back_to": receipt.auto_rolled_back_to,
        }
        raw = self.store.append_manifest_entry(
            manifest_id=self._next_manifest_id("ANNUL", receipt.order_id),
            event_type="ANNUL",
            generation_id=receipt.active_generation_id,
            previous_generation_id=receipt.active_generation_id,
            lock_version=receipt.new_lock_version,
            active_digest=receipt.new_active_digest,
            summary=summary,
        )
        return ManifestRecord.from_dict(raw)

    def record_rollback(self, receipt: RollbackExecutionReceipt) -> ManifestRecord:
        """Append a ROLLBACK manifest record after switching back to a safe generation."""
        summary = {
            "depot_id": self.depot_id,
            "rolled_back": receipt.rolled_back,
            "ancestor_chain_valid": receipt.ancestor_chain_valid,
            "stale_cache_purged": receipt.stale_cache_purged,
            "surviving_part_count": receipt.surviving_part_count,
            "retained_tombstones": list(receipt.retained_tombstones),
            "released_tombstones": list(receipt.released_tombstones),
            "proof_verified": receipt.proof_verified,
            "expected_active_digest": receipt.expected_active_digest,
            "rationale": receipt.rationale,
        }
        raw = self.store.append_manifest_entry(
            manifest_id=self._next_manifest_id("ROLLBACK", receipt.target_generation_id),
            event_type="ROLLBACK",
            generation_id=receipt.target_generation_id,
            previous_generation_id=receipt.previous_generation_id,
            lock_version=receipt.new_lock_version,
            active_digest=receipt.new_active_digest,
            summary=summary,
        )
        return ManifestRecord.from_dict(raw)

    def record_drift_audit(self, audit: DriftAuditReport) -> ManifestRecord:
        """Append a DRIFT_AUDIT manifest record summarizing fingerprint and cache audit."""
        summary: dict[str, Any] = {
            "depot_id": self.depot_id,
            "overall_passed": audit.overall_passed,
            "fingerprint_status": audit.fingerprint.status_code,
            "stale_cache_entries": audit.cache_audit.stale_entries,
            "purged_cache_entries": audit.cache_audit.purged_entries,
            "annulled_leakage_count": audit.annulled_leakage_count,
            "recall_degraded": audit.recall_degraded,
        }
        raw = self.store.append_manifest_entry(
            manifest_id=self._next_manifest_id("AUDIT", audit.fingerprint.recorded_active_digest),
            event_type="DRIFT_AUDIT",
            generation_id=audit.fingerprint.generation_id,
            previous_generation_id=audit.fingerprint.generation_id,
            lock_version=audit.fingerprint.lock_version,
            active_digest=audit.fingerprint.recorded_active_digest,
            summary=summary,
        )
        return ManifestRecord.from_dict(raw)

    def list_manifests(self) -> list[ManifestRecord]:
        """Return all hash-chained depot manifests in chronological order."""
        return [ManifestRecord.from_dict(item) for item in self.store.list_manifests()]

    def verify_ledger(self) -> LedgerVerificationResult:
        """Verify hash-chain continuity and proof hashes across all persisted manifests."""
        return verify_manifest_chain(self.list_manifests())

    def issue_proof_certificate(self) -> GenerationProofCertificate:
        """Generate a verifiable generation proof certificate for the currently active generation."""
        lock_state = self.store.get_lock_state()
        generation = (
            self.store.get_generation(lock_state.active_generation_id)
            if lock_state.active_generation_id
            else None
        )
        tombstones = self.store.list_active_tombstones()
        edge_count = (
            len(self.store.list_substitution_edges(lock_state.active_generation_id))
            if lock_state.active_generation_id
            else 0
        )
        ledger_check = self.verify_ledger()
        return build_generation_certificate(
            depot_id=self.depot_id,
            lock_state=lock_state,
            generation=generation,
            tombstones=tombstones,
            substitution_edge_count=edge_count,
            ledger_check=ledger_check,
        )

    def format_certificate(self, cert: GenerationProofCertificate) -> str:
        """Render a generation proof certificate into a readable multi-line audit sheet."""
        return render_certificate_text(cert)
