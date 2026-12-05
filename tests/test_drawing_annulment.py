"""Unit tests for M4 drawing_annulment."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore, OptimisticLockConflictError, load_policy
from spare_bom_index.drawing_annulment import AnnulmentOrderRequest, DrawingAnnulmentService
from spare_bom_index.generation_lock import GenerationLockService, SubstitutionEdge
from spare_bom_index.posting_builder import IndexSnapshotPayload, PostingBuilderService


class TestDrawingAnnulment(unittest.TestCase):
    """Tests for drawing revocation impact scanning, tombstone writing, and safe rollback."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.store = BomStore(Path(self.tmp_dir.name) / "annul_test.sqlite3")
        self.policy = load_policy()
        self.normalizer = BomNormalizerService(store=self.store)
        self.builder = PostingBuilderService(self.policy, normalizer=self.normalizer)
        self.lock_svc = GenerationLockService(self.store)
        self.annul_svc = DrawingAnnulmentService(
            self.store,
            normalizer=self.normalizer,
            generation_lock=self.lock_svc,
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _seed_two_generations(self):
        parts_g1 = [
            RawBomPartInput(
                part_id="SP-1",
                drawing_no="CRH380A-BG01-01",
                part_name="轴箱轴承",
                spec_text="130mm",
                subsystem="转向架",
                vendor_aliases=("SFK-OLD-01",),
                attributes={"vehicle_series": "CRH380A"},
            ),
            RawBomPartInput(
                part_id="SP-2",
                drawing_no="CRH380A-BR11-02",
                part_name="制动夹钳",
                spec_text="42kN",
                subsystem="制动",
                vendor_aliases=("KNB-CAL-1102",),
                attributes={"vehicle_series": "CRH380A"},
            ),
        ]
        n1, a1 = self.normalizer.normalize_parts(parts_g1, include_persisted_aliases=False)
        s1, _ = self.builder.build_incremental_snapshot(n1, alias_to_canonical=a1.alias_to_canonical)
        r1 = self.lock_svc.commit_generation(
            changeset_id="CS-G1",
            depot_id="D1",
            operator="op",
            description="g1",
            snapshot=s1,
            expected_version=0,
            substitutions=[SubstitutionEdge("CRH380A-BR11-02", "CRH380A-BR11-03", "replacement")],
            alias_map=a1.alias_to_canonical,
        )

        parts_g2 = [
            RawBomPartInput(
                part_id="SP-3",
                drawing_no="CR400AF-BR12-09",
                part_name="旧版制动闸片",
                spec_text="摩擦系数0.36",
                subsystem="制动",
                attributes={"vehicle_series": "CR400AF"},
            )
        ]
        n2, a2 = self.normalizer.normalize_parts(parts_g2, include_persisted_aliases=True)
        base_snap = IndexSnapshotPayload.from_dict(self.lock_svc.get_active_generation().payload)
        s2, _ = self.builder.build_incremental_snapshot(
            n2, base_snapshot=base_snap, alias_to_canonical=a2.alias_to_canonical
        )
        r2 = self.lock_svc.commit_generation(
            changeset_id="CS-G2",
            depot_id="D1",
            operator="op",
            description="g2",
            snapshot=s2,
            expected_version=1,
            alias_map=a2.alias_to_canonical,
        )
        return r1, r2

    def test_annulment_resolves_vendor_alias_and_writes_tombstone(self) -> None:
        """Annulment via legacy vendor alias resolves to canonical drawing and writes tombstone."""
        self._seed_two_generations()
        req = AnnulmentOrderRequest(
            order_id="ANNUL-01",
            issuer="chief_eng",
            reason="密封槽超差",
            revoked_drawings=("KNB-CAL-1102",),
            expected_version=2,
        )
        receipt = self.annul_svc.apply_annulment_order(req)

        self.assertEqual(receipt.canonical_revoked_drawings, ("CRH380A-BR11-02",))
        self.assertEqual(receipt.new_lock_version, 3)
        self.assertEqual(len(receipt.affected_parts), 1)
        self.assertEqual(receipt.affected_parts[0].part_id, "SP-2")
        self.assertEqual(receipt.affected_parts[0].viable_replacement_drawing, "CRH380A-BR11-03")
        self.assertEqual(receipt.surviving_part_count, 2)

    def test_safe_rollback_plan_selects_generation_with_fewer_revoked_parts(self) -> None:
        """Safe rollback planner recommends G1 when G2 introduces a subsequently revoked drawing."""
        r1, _ = self._seed_two_generations()
        req = AnnulmentOrderRequest(
            order_id="ANNUL-02",
            issuer="chief_eng",
            reason="旧版闸片热裂纹",
            revoked_drawings=("CR400AF-BR12-09",),
            expected_version=2,
        )
        receipt = self.annul_svc.apply_annulment_order(req)

        self.assertEqual(receipt.rollback_plan.recommended_generation_id, r1.generation_id)
        self.assertEqual(receipt.rollback_plan.eliminated_revoked_parts, 1)
        self.assertEqual(receipt.rollback_plan.surviving_parts_in_target, 2)

    def test_execute_rollback_switches_active_generation_and_updates_digest(self) -> None:
        """Executing safe rollback updates lock_state active_generation_id and lock_version."""
        r1, r2 = self._seed_two_generations()
        self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-03",
                issuer="chief_eng",
                reason="回滚验证",
                revoked_drawings=("CR400AF-BR12-09",),
                expected_version=2,
            )
        )
        rb = self.annul_svc.execute_rollback(expected_version=3)
        self.assertEqual(rb.previous_generation_id, r2.generation_id)
        self.assertEqual(rb.target_generation_id, r1.generation_id)
        self.assertEqual(rb.new_lock_version, 4)
        self.assertEqual(rb.surviving_part_count, 2)
        self.assertEqual(self.store.get_lock_state().active_generation_id, r1.generation_id)

    def test_annulment_rejects_stale_lock_version(self) -> None:
        """Annulment respects optimistic locking and refuses stale expected_version."""
        self._seed_two_generations()
        with self.assertRaises(OptimisticLockConflictError):
            self.annul_svc.apply_annulment_order(
                AnnulmentOrderRequest(
                    order_id="ANNUL-STALE",
                    issuer="eng",
                    reason="stale",
                    revoked_drawings=("CRH380A-BR11-02",),
                    expected_version=1,
                )
            )

    def test_annulment_rejects_empty_drawing_list_or_uninitialized_catalog(self) -> None:
        """Missing active generation or empty drawing list raises explicit ValueError."""
        with self.assertRaises(ValueError):
            self.annul_svc.apply_annulment_order(
                AnnulmentOrderRequest(
                    order_id="ANNUL-NO-GEN",
                    issuer="eng",
                    reason="no gen",
                    revoked_drawings=("CRH380A-BR11-02",),
                    expected_version=0,
                )
            )
        self._seed_two_generations()
        with self.assertRaises(ValueError):
            self.annul_svc.apply_annulment_order(
                AnnulmentOrderRequest(
                    order_id="ANNUL-EMPTY",
                    issuer="eng",
                    reason="empty",
                    revoked_drawings=(),
                    expected_version=2,
                )
            )


if __name__ == "__main__":
    unittest.main()
