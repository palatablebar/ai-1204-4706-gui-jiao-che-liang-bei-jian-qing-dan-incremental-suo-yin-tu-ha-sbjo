"""Service facade for drawing annulment tombstones and safe generation rollback execution."""

from __future__ import annotations

from spare_bom_index.bom_normalizer.service import BomNormalizerService
from spare_bom_index.core.bom_store import BomStore
from spare_bom_index.drawing_annulment.annulment_planner import (
    compute_safe_rollback_plan,
    scan_affected_parts,
)
from spare_bom_index.drawing_annulment.contracts import (
    AnnulmentOrderReceipt,
    AnnulmentOrderRequest,
    RollbackExecutionReceipt,
    SafeRollbackPlan,
)
from spare_bom_index.generation_lock.service import GenerationLockService


class DrawingAnnulmentService:
    """Processes drawing annulment directives, persists tombstones, and executes safe rollbacks."""

    def __init__(
        self,
        store: BomStore,
        normalizer: BomNormalizerService | None = None,
        generation_lock: GenerationLockService | None = None,
    ) -> None:
        self.store = store
        self.normalizer = normalizer or BomNormalizerService(store=store)
        self.generation_lock = generation_lock or GenerationLockService(store=store)

    def apply_annulment_order(
        self,
        request: AnnulmentOrderRequest,
        purge_stale_cache: bool = False,
    ) -> AnnulmentOrderReceipt:
        """Resolve revoked drawing codes, scan impacted spare parts, write tombstones, and plan rollback."""
        active_gen = self.generation_lock.get_active_generation()
        if active_gen is None:
            raise ValueError("Cannot apply drawing annulment before any BOM generation is committed")

        alias_map = self.store.get_alias_map()
        canonical_revoked = tuple(
            sorted(
                {
                    self.normalizer.resolve_drawing_code(code, alias_map=alias_map)
                    for code in request.revoked_drawings
                    if code and code.strip()
                }
            )
        )
        if not canonical_revoked:
            raise ValueError("Annulment order must include at least one valid drawing code")

        existing_tombstones = {t.canonical_drawing for t in self.store.list_active_tombstones()}
        combined_revoked = existing_tombstones | set(canonical_revoked)

        edges = self.store.list_substitution_edges(active_gen.generation_id)
        impacts, by_drawing, surviving_after = scan_affected_parts(
            active_gen.payload,
            combined_revoked,
            edges,
        )

        tombstone_entries = [
            (drawing_code, by_drawing.get(drawing_code, []))
            for drawing_code in canonical_revoked
        ]
        created_tombstones, new_state = self.store.write_tombstones_atomic(
            order_id=request.order_id,
            expected_version=request.expected_version,
            issuer=request.issuer,
            reason=request.reason,
            entries=tombstone_entries,
        )

        if purge_stale_cache:
            self.store.purge_stale_cache(
                new_state.active_generation_id,
                new_state.active_digest,
                new_state.policy_digest,
            )

        plan = compute_safe_rollback_plan(
            self.store.list_generations(),
            active_gen.generation_id,
            combined_revoked,
        )

        auto_rolled_to: str | None = None
        final_lock_version = new_state.lock_version
        final_digest = new_state.active_digest
        final_active_gen = new_state.active_generation_id or active_gen.generation_id

        if (
            request.prefer_rollback_on_empty
            and surviving_after == 0
            and plan.recommended_generation_id is not None
            and plan.surviving_parts_in_target > 0
        ):
            rb = self.execute_rollback(
                target_generation_id=plan.recommended_generation_id,
                expected_version=new_state.lock_version,
                deactivate_newer_tombstones=False,
            )
            auto_rolled_to = rb.target_generation_id
            final_lock_version = rb.new_lock_version
            final_digest = rb.new_active_digest
            final_active_gen = rb.target_generation_id
            surviving_after = rb.surviving_part_count

        return AnnulmentOrderReceipt(
            order_id=request.order_id,
            active_generation_id=final_active_gen,
            previous_lock_version=request.expected_version,
            new_lock_version=final_lock_version,
            new_active_digest=final_digest,
            canonical_revoked_drawings=canonical_revoked,
            tombstone_ids=tuple(t.tombstone_id for t in created_tombstones),
            affected_parts=tuple(impacts),
            surviving_part_count=surviving_after,
            rollback_plan=plan,
            auto_rolled_back_to=auto_rolled_to,
        )

    def plan_safe_rollback(self) -> SafeRollbackPlan:
        """Compute the safest rollback target generation given currently active tombstones."""
        state = self.store.get_lock_state()
        revoked = {t.canonical_drawing for t in self.store.list_active_tombstones()}
        return compute_safe_rollback_plan(
            self.store.list_generations(),
            state.active_generation_id,
            revoked,
        )

    def execute_rollback(
        self,
        *,
        target_generation_id: str | None = None,
        expected_version: int,
        deactivate_newer_tombstones: bool = False,
    ) -> RollbackExecutionReceipt:
        """Roll back the active generation pointer atomically and verify surviving part counts."""
        plan = self.plan_safe_rollback()
        chosen = target_generation_id or plan.recommended_generation_id
        if not chosen:
            raise ValueError("No valid rollback target generation available")

        switch_receipt = self.generation_lock.switch_active_generation(
            target_generation_id=chosen,
            expected_version=expected_version,
            mark_previous_status="ROLLED_BACK",
            deactivate_newer_tombstones=deactivate_newer_tombstones,
            purge_stale_cache=True,
        )
        target_gen = self.store.get_generation(chosen)
        active_revoked = {t.canonical_drawing for t in self.store.list_active_tombstones()}
        surviving = 0
        if target_gen is not None:
            for doc in target_gen.payload.get("documents", {}).values():
                if str(doc.get("canonical_drawing_code", "")).upper() not in active_revoked:
                    surviving += 1

        return RollbackExecutionReceipt(
            previous_generation_id=switch_receipt.previous_generation_id,
            target_generation_id=switch_receipt.active_generation_id,
            previous_lock_version=switch_receipt.previous_lock_version,
            new_lock_version=switch_receipt.new_lock_version,
            new_active_digest=switch_receipt.active_digest,
            stale_cache_purged=switch_receipt.stale_cache_purged,
            surviving_part_count=surviving,
            rationale=plan.rationale,
        )
