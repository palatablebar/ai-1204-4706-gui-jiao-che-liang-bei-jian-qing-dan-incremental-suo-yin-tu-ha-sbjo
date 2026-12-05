"""Public data contracts for BOM generation optimistic locking and substitution DAG verification."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class SubstitutionCycleError(ValueError):
    """Raised when BOM drawing substitution edges form one or more directed cycles."""

    def __init__(self, cycle_paths: tuple[tuple[str, ...], ...]) -> None:
        self.cycle_paths = cycle_paths
        rendered = "; ".join(" -> ".join(path) for path in cycle_paths)
        super().__init__(f"Cyclic BOM drawing substitution detected: {rendered}")


@dataclass(frozen=True)
class SubstitutionEdge:
    """Directed engineering substitution edge from an older drawing to its replacement."""

    source_drawing: str
    replacement_drawing: str
    reason: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "source_drawing": self.source_drawing,
            "replacement_drawing": self.replacement_drawing,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SubstitutionEdge":
        return cls(
            source_drawing=str(raw["source_drawing"]).strip().upper(),
            replacement_drawing=str(raw["replacement_drawing"]).strip().upper(),
            reason=str(raw.get("reason", "")).strip(),
        )


@dataclass(frozen=True)
class CycleCheckResult:
    """Verification result for the directed BOM drawing substitution graph."""

    acyclic: bool
    cycle_paths: tuple[tuple[str, ...], ...]
    topological_order: tuple[str, ...]
    edge_count: int
    node_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "acyclic": self.acyclic,
            "cycle_paths": [list(p) for p in self.cycle_paths],
            "topological_order": list(self.topological_order),
            "edge_count": self.edge_count,
            "node_count": self.node_count,
        }


@dataclass(frozen=True)
class GenerationCommitReceipt:
    """Receipt returned after an optimistic-locked BOM index generation commit."""

    generation_id: str
    parent_generation_id: str | None
    changeset_id: str
    previous_lock_version: int
    new_lock_version: int
    index_digest: str
    active_digest: str
    doc_count: int
    substitution_edge_count: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "parent_generation_id": self.parent_generation_id,
            "changeset_id": self.changeset_id,
            "previous_lock_version": self.previous_lock_version,
            "new_lock_version": self.new_lock_version,
            "index_digest": self.index_digest,
            "active_digest": self.active_digest,
            "doc_count": self.doc_count,
            "substitution_edge_count": self.substitution_edge_count,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class GenerationSwitchReceipt:
    """Receipt returned after switching or rolling back the active generation pointer."""

    previous_generation_id: str | None
    active_generation_id: str
    previous_lock_version: int
    new_lock_version: int
    active_digest: str
    stale_cache_purged: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_generation_id": self.previous_generation_id,
            "active_generation_id": self.active_generation_id,
            "previous_lock_version": self.previous_lock_version,
            "new_lock_version": self.new_lock_version,
            "active_digest": self.active_digest,
            "stale_cache_purged": self.stale_cache_purged,
            "updated_at": self.updated_at,
        }
