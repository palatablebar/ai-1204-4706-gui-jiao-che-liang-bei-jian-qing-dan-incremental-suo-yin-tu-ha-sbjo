"""Service facade for optimistic-locked BOM generation commits and active pointer switching."""

from __future__ import annotations

from typing import Mapping, Sequence

from spare_bom_index.core.bom_store import ActiveLockState, BomStore, GenerationRecord
from spare_bom_index.generation_lock.contracts import (
    CycleCheckResult,
    GenerationCommitReceipt,
    GenerationSwitchReceipt,
    SubstitutionCycleError,
    SubstitutionEdge,
)
from spare_bom_index.generation_lock.cycle_guard import (
    inspect_substitution_graph,
    merge_substitution_edges,
    resolve_substitution_chain,
)
from spare_bom_index.posting_builder.contracts import IndexSnapshotPayload


class GenerationLockService:
    """Enforces substitution DAG acyclicity and SQLite optimistic CAS locks for BOM generations."""

    def __init__(self, store: BomStore) -> None:
        self.store = store

    def get_lock_state(self) -> ActiveLockState:
        """Read current active generation pointer and lock version."""
        return self.store.get_lock_state()

    def get_active_generation(self) -> GenerationRecord | None:
        """Return the active generation record if one has been committed."""
        state = self.store.get_lock_state()
        if not state.active_generation_id:
            return None
        return self.store.get_generation(state.active_generation_id)

    def check_substitutions(
        self,
        delta_edges: Sequence[SubstitutionEdge],
        include_active_edges: bool = True,
    ) -> CycleCheckResult:
        """Validate substitution edges against the active generation graph for cycles."""
        base_edges: list[SubstitutionEdge] = []
        if include_active_edges:
            state = self.store.get_lock_state()
            if state.active_generation_id:
                raw_edges = self.store.list_substitution_edges(state.active_generation_id)
                base_edges = [SubstitutionEdge.from_dict(e) for e in raw_edges]
        merged = merge_substitution_edges(base_edges, delta_edges)
        return inspect_substitution_graph(merged)

    def resolve_replacement_chain(self, drawing_code: str, generation_id: str | None = None) -> tuple[str, ...]:
        """Trace the verified acyclic substitution chain for a drawing code in a generation."""
        gen_id = generation_id or self.store.get_lock_state().active_generation_id
        if not gen_id:
            return (drawing_code.strip().upper(),)
        edges = [SubstitutionEdge.from_dict(e) for e in self.store.list_substitution_edges(gen_id)]
        return resolve_substitution_chain(drawing_code, edges)

    def commit_generation(
        self,
        *,
        changeset_id: str,
        depot_id: str,
        operator: str,
        description: str,
        snapshot: IndexSnapshotPayload,
        expected_version: int,
        substitutions: Sequence[SubstitutionEdge] = (),
        alias_map: Mapping[str, str] | None = None,
        inherit_parent_substitutions: bool = True,
    ) -> GenerationCommitReceipt:
        """Validate BOM substitution DAG and atomically commit a new generation with CAS lock."""
        current_state = self.store.get_lock_state()
        parent_id = current_state.active_generation_id

        parent_edges: list[SubstitutionEdge] = []
        if inherit_parent_substitutions and parent_id:
            parent_edges = [
                SubstitutionEdge.from_dict(e)
                for e in self.store.list_substitution_edges(parent_id)
            ]

        merged_edges = merge_substitution_edges(parent_edges, substitutions)
        cycle_check = inspect_substitution_graph(merged_edges)
        if not cycle_check.acyclic:
            raise SubstitutionCycleError(cycle_check.cycle_paths)

        gen_id = f"GEN-{expected_version + 1:04d}-{snapshot.index_digest[:8]}"
        record, new_state = self.store.save_generation_atomic(
            generation_id=gen_id,
            parent_generation_id=parent_id,
            changeset_id=changeset_id,
            depot_id=depot_id,
            operator=operator,
            description=description,
            expected_version=expected_version,
            index_digest=snapshot.index_digest,
            policy_digest=snapshot.policy_digest,
            doc_count=len(snapshot.documents),
            payload=snapshot.to_dict(),
            substitutions=[e.to_dict() for e in merged_edges],
            alias_map=dict(alias_map or {}),
        )
        return GenerationCommitReceipt(
            generation_id=record.generation_id,
            parent_generation_id=record.parent_generation_id,
            changeset_id=record.changeset_id,
            previous_lock_version=expected_version,
            new_lock_version=new_state.lock_version,
            index_digest=record.index_digest,
            active_digest=new_state.active_digest,
            doc_count=record.doc_count,
            substitution_edge_count=len(merged_edges),
            created_at=record.created_at,
        )

    def switch_active_generation(
        self,
        *,
        target_generation_id: str,
        expected_version: int,
        mark_previous_status: str = "ROLLED_BACK",
        deactivate_newer_tombstones: bool = False,
        purge_stale_cache: bool = True,
    ) -> GenerationSwitchReceipt:
        """Atomically move the active pointer to a target generation under optimistic lock."""
        prev_state = self.store.get_lock_state()
        new_state = self.store.switch_active_generation_atomic(
            target_generation_id=target_generation_id,
            expected_version=expected_version,
            mark_previous_status=mark_previous_status,
            deactivate_newer_tombstones=deactivate_newer_tombstones,
        )
        purged = 0
        if purge_stale_cache:
            purged = self.store.purge_stale_cache(
                new_state.active_generation_id,
                new_state.active_digest,
                new_state.policy_digest,
            )
        return GenerationSwitchReceipt(
            previous_generation_id=prev_state.active_generation_id,
            active_generation_id=new_state.active_generation_id or target_generation_id,
            previous_lock_version=expected_version,
            new_lock_version=new_state.lock_version,
            active_digest=new_state.active_digest,
            stale_cache_purged=purged,
            updated_at=new_state.updated_at,
        )
