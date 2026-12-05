"""Public data contracts for engineering drawing annulment and safe generation rollback."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AnnulmentOrderRequest:
    """Engineering directive revoking one or more rail spare drawing codes."""

    order_id: str
    issuer: str
    reason: str
    revoked_drawings: tuple[str, ...]
    expected_version: int
    prefer_rollback_on_empty: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any], expected_version: int) -> "AnnulmentOrderRequest":
        return cls(
            order_id=str(raw["order_id"]).strip(),
            issuer=str(raw.get("issuer", "depot_engineer")).strip(),
            reason=str(raw.get("reason", "")).strip(),
            revoked_drawings=tuple(str(d) for d in raw.get("revoked_drawings", [])),
            expected_version=expected_version,
            prefer_rollback_on_empty=bool(raw.get("prefer_rollback_on_empty", False)),
        )


@dataclass(frozen=True)
class AffectedPartImpact:
    """Impact assessment for one spare part referencing a revoked drawing code."""

    part_id: str
    canonical_drawing: str
    part_name: str
    subsystem: str
    viable_replacement_drawing: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "part_id": self.part_id,
            "canonical_drawing": self.canonical_drawing,
            "part_name": self.part_name,
            "subsystem": self.subsystem,
            "viable_replacement_drawing": self.viable_replacement_drawing,
        }


@dataclass(frozen=True)
class SafeRollbackPlan:
    """Computed safe generation rollback target when revocations destabilize the active catalog."""

    current_generation_id: str | None
    recommended_generation_id: str | None
    candidate_evaluated: int
    surviving_parts_in_current: int
    surviving_parts_in_target: int
    eliminated_revoked_parts: int
    rationale: str
    ancestor_chain_valid: bool = True
    ancestor_chain: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_generation_id": self.current_generation_id,
            "recommended_generation_id": self.recommended_generation_id,
            "candidate_evaluated": self.candidate_evaluated,
            "surviving_parts_in_current": self.surviving_parts_in_current,
            "surviving_parts_in_target": self.surviving_parts_in_target,
            "eliminated_revoked_parts": self.eliminated_revoked_parts,
            "ancestor_chain_valid": self.ancestor_chain_valid,
            "ancestor_chain": list(self.ancestor_chain),
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class AnnulmentOrderReceipt:
    """Structured result emitted after scanning impacted parts and writing durable tombstones."""

    order_id: str
    active_generation_id: str
    previous_lock_version: int
    new_lock_version: int
    new_active_digest: str
    canonical_revoked_drawings: tuple[str, ...]
    tombstone_ids: tuple[str, ...]
    affected_parts: tuple[AffectedPartImpact, ...]
    surviving_part_count: int
    rollback_plan: SafeRollbackPlan
    auto_rolled_back_to: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "active_generation_id": self.active_generation_id,
            "previous_lock_version": self.previous_lock_version,
            "new_lock_version": self.new_lock_version,
            "new_active_digest": self.new_active_digest,
            "canonical_revoked_drawings": list(self.canonical_revoked_drawings),
            "tombstone_ids": list(self.tombstone_ids),
            "affected_parts": [p.to_dict() for p in self.affected_parts],
            "surviving_part_count": self.surviving_part_count,
            "rollback_plan": self.rollback_plan.to_dict(),
            "auto_rolled_back_to": self.auto_rolled_back_to,
        }


@dataclass(frozen=True)
class RollbackExecutionReceipt:
    """Receipt returned after executing a verified generation rollback.

    When ancestor validation fails the entry refuses to switch pointers: ``rolled_back``
    stays False, target/previous generation both point at the still-active generation,
    ``new_lock_version`` equals ``previous_lock_version`` and no tombstone is released.
    """

    previous_generation_id: str | None
    target_generation_id: str
    previous_lock_version: int
    new_lock_version: int
    new_active_digest: str
    stale_cache_purged: int
    surviving_part_count: int
    rationale: str = field(default="")
    rolled_back: bool = True
    ancestor_chain_valid: bool = True
    retained_tombstones: tuple[str, ...] = ()
    released_tombstones: tuple[str, ...] = ()
    expected_active_digest: str = ""
    proof_verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_generation_id": self.previous_generation_id,
            "target_generation_id": self.target_generation_id,
            "previous_lock_version": self.previous_lock_version,
            "new_lock_version": self.new_lock_version,
            "new_active_digest": self.new_active_digest,
            "stale_cache_purged": self.stale_cache_purged,
            "surviving_part_count": self.surviving_part_count,
            "rationale": self.rationale,
            "rolled_back": self.rolled_back,
            "ancestor_chain_valid": self.ancestor_chain_valid,
            "retained_tombstones": list(self.retained_tombstones),
            "released_tombstones": list(self.released_tombstones),
            "expected_active_digest": self.expected_active_digest,
            "proof_verified": self.proof_verified,
        }
