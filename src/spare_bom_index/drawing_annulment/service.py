"""Service facade for drawing annulment tombstones and safe generation rollback execution."""

from __future__ import annotations

from spare_bom_index.bom_normalizer.service import BomNormalizerService
from spare_bom_index.core.bom_store import BomStore
from spare_bom_index.depot_manifest import verify_rollback_proof
from spare_bom_index.drawing_annulment.annulment_planner import (
    compute_safe_rollback_plan,
    is_ancestor_of_current,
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
            if rb.rolled_back:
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

    def _surviving_part_count(self, generation_id: str, active_revoked: set[str]) -> int:
        target_gen = self.store.get_generation(generation_id)
        if target_gen is None:
            return 0
        surviving = 0
        for doc in target_gen.payload.get("documents", {}).values():
            codes = {str(doc.get("canonical_drawing_code", "")).strip().upper()}
            codes.update(str(a).strip().upper() for a in doc.get("vendor_aliases", []))
            if not (codes & active_revoked):
                surviving += 1
        return surviving

    def execute_rollback(
        self,
        *,
        target_generation_id: str | None = None,
        expected_version: int,
        deactivate_newer_tombstones: bool = False,
    ) -> RollbackExecutionReceipt:
        """Roll back under strict ancestor-chain validation with scoped tombstone retention.

        Safety rules enforced at this single rollback entry:
          * the target must lie on the current generation's verified ancestor chain;
          * ancestor validation failure keeps the original generation and lock version;
          * hazard tombstones whose drawings exist inside the target snapshot stay active;
          * only high-generation-only tombstones (drawings absent from the target) are released;
          * the post-rollback active digest must be reproducible from the real stored snapshot.

        ``deactivate_newer_tombstones`` is retained for API compatibility but no longer drives
        a blanket unseal: tombstone scoping is always applied deterministically.
        """
        del deactivate_newer_tombstones  # legacy flag; scoped retention is now mandatory

        state = self.store.get_lock_state()
        current_generation_id = state.active_generation_id
        plan = self.plan_safe_rollback()
        chosen = target_generation_id or plan.recommended_generation_id
        if not chosen:
            raise ValueError("No valid rollback target generation available")
        if not current_generation_id:
            raise ValueError("No active generation exists to roll back")

        generations = self.store.list_generations()
        if all(g.generation_id != chosen for g in generations):
            raise ValueError(f"Target generation does not exist: {chosen}")
        if chosen != current_generation_id and not is_ancestor_of_current(
            generations, current_generation_id, chosen
        ):
            # Ancestor validation failed: keep the original generation, version, and tombstones.
            active_revoked = {t.canonical_drawing for t in self.store.list_active_tombstones()}
            surviving = self._surviving_part_count(current_generation_id, active_revoked)
            rationale = (
                f"回滚目标 {chosen} 不在当前世代 {current_generation_id} 的合法祖先链上，"
                "拒绝切换并保留原版分代。"
            )
            return RollbackExecutionReceipt(
                previous_generation_id=current_generation_id,
                target_generation_id=current_generation_id,
                previous_lock_version=expected_version,
                new_lock_version=expected_version,
                new_active_digest=state.active_digest,
                stale_cache_purged=0,
                surviving_part_count=surviving,
                rationale=rationale,
                rolled_back=False,
                ancestor_chain_valid=False,
                retained_tombstones=tuple(sorted(active_revoked)),
                released_tombstones=(),
                expected_active_digest=state.active_digest,
                proof_verified=True,
            )

        result = self.store.rollback_active_generation_scoped(
            target_generation_id=chosen,
            expected_version=expected_version,
            mark_previous_status="ROLLED_BACK",
        )

        target_gen = self.store.get_generation(chosen)
        active_tombstones = self.store.list_active_tombstones()
        active_revoked = {t.canonical_drawing for t in active_tombstones}
        surviving = self._surviving_part_count(chosen, active_revoked)

        proof_ok, expected_digest = verify_rollback_proof(
            generation=target_gen,
            recorded_active_digest=result.active_digest,
            active_tombstone_drawings=sorted(active_revoked),
            retained_tombstones=result.retained_tombstones,
        )
        if not proof_ok:
            raise RuntimeError(f"Rollback proof acceptance failed: {expected_digest}")

        if not result.switched:
            # Transaction-level guard also refused the switch; surface a safe no-op receipt.
            rationale = (
                f"祖先链事务校验未通过，保留原版分代 {current_generation_id}。"
            )
            return RollbackExecutionReceipt(
                previous_generation_id=result.previous_generation_id,
                target_generation_id=result.active_generation_id,
                previous_lock_version=result.previous_lock_version,
                new_lock_version=result.new_lock_version,
                new_active_digest=result.active_digest,
                stale_cache_purged=0,
                surviving_part_count=surviving,
                rationale=rationale,
                rolled_back=False,
                ancestor_chain_valid=False,
                retained_tombstones=result.retained_tombstones,
                released_tombstones=result.released_tombstones,
                expected_active_digest=expected_digest,
                proof_verified=proof_ok,
            )

        rationale = plan.rationale or (
            f"已回滚至祖先世代 {chosen}，保留 {len(result.retained_tombstones)} 条作用域内隐患墓碑，"
            f"释放 {len(result.released_tombstones)} 条高代专属墓碑。"
        )
        return RollbackExecutionReceipt(
            previous_generation_id=result.previous_generation_id,
            target_generation_id=result.active_generation_id,
            previous_lock_version=result.previous_lock_version,
            new_lock_version=result.new_lock_version,
            new_active_digest=result.active_digest,
            stale_cache_purged=result.stale_cache_purged,
            surviving_part_count=surviving,
            rationale=rationale,
            rolled_back=True,
            ancestor_chain_valid=True,
            retained_tombstones=result.retained_tombstones,
            released_tombstones=result.released_tombstones,
            expected_active_digest=expected_digest,
            proof_verified=proof_ok,
        )
