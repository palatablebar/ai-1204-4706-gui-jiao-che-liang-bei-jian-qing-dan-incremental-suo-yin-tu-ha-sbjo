"""Public data contracts for depot BOM manifest ledgers and verifiable generation proofs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ManifestRecord:
    """One hash-chained operational record in the depot BOM release and rollback ledger."""

    manifest_id: str
    event_type: str
    generation_id: str | None
    previous_generation_id: str | None
    lock_version: int
    active_digest: str
    prev_proof_hash: str
    proof_hash: str
    summary: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "event_type": self.event_type,
            "generation_id": self.generation_id,
            "previous_generation_id": self.previous_generation_id,
            "lock_version": self.lock_version,
            "active_digest": self.active_digest,
            "prev_proof_hash": self.prev_proof_hash,
            "proof_hash": self.proof_hash,
            "summary": dict(self.summary),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ManifestRecord":
        return cls(
            manifest_id=str(raw["manifest_id"]),
            event_type=str(raw["event_type"]),
            generation_id=raw.get("generation_id"),
            previous_generation_id=raw.get("previous_generation_id"),
            lock_version=int(raw["lock_version"]),
            active_digest=str(raw["active_digest"]),
            prev_proof_hash=str(raw["prev_proof_hash"]),
            proof_hash=str(raw["proof_hash"]),
            summary=dict(raw.get("summary") or {}),
            created_at=str(raw["created_at"]),
        )


@dataclass(frozen=True)
class LedgerVerificationResult:
    """Result of recomputing and checking hash-chain continuity across all depot manifests."""

    chain_valid: bool
    entry_count: int
    broken_at_index: int | None
    broken_manifest_id: str | None
    latest_proof_hash: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "chain_valid": self.chain_valid,
            "entry_count": self.entry_count,
            "broken_at_index": self.broken_at_index,
            "broken_manifest_id": self.broken_manifest_id,
            "latest_proof_hash": self.latest_proof_hash,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class GenerationProofCertificate:
    """Auditable depot proof certificate binding active generation, tombstones, and ledger chain."""

    depot_id: str
    generation_id: str | None
    lock_version: int
    index_digest: str
    active_digest: str
    doc_count: int
    surviving_doc_count: int
    revoked_drawings: tuple[str, ...]
    substitution_edge_count: int
    ledger_chain_valid: bool
    ledger_entry_count: int
    latest_proof_hash: str
    certificate_digest: str
    audit_verdict: str
    issued_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "depot_id": self.depot_id,
            "generation_id": self.generation_id,
            "lock_version": self.lock_version,
            "index_digest": self.index_digest,
            "active_digest": self.active_digest,
            "doc_count": self.doc_count,
            "surviving_doc_count": self.surviving_doc_count,
            "revoked_drawings": list(self.revoked_drawings),
            "substitution_edge_count": self.substitution_edge_count,
            "ledger_chain_valid": self.ledger_chain_valid,
            "ledger_entry_count": self.ledger_entry_count,
            "latest_proof_hash": self.latest_proof_hash,
            "certificate_digest": self.certificate_digest,
            "audit_verdict": self.audit_verdict,
            "issued_at": self.issued_at,
        }
