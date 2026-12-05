"""Unit tests for M4 drawing_annulment."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore, OptimisticLockConflictError, load_policy
from spare_bom_index.depot_manifest import DepotManifestService
from spare_bom_index.drawing_annulment import (
    AnnulmentOrderRequest,
    DrawingAnnulmentService,
    build_ancestor_chain,
    classify_rollback_tombstones,
    is_ancestor_of_current,
)
from spare_bom_index.drift_verifier import DriftVerifierService
from spare_bom_index.generation_lock import GenerationLockService, SubstitutionEdge
from spare_bom_index.multi_field_probe import HybridQueryRequest, MultiFieldProbeService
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


class TestAncestorScopedRollback(unittest.TestCase):
    """TRAP coverage: rollback targets must stay on the legal ancestor chain and retain in-scope tombstones."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "scoped_rollback.sqlite3"
        self.store = BomStore(self.db_path)
        self.policy = load_policy()
        self.normalizer = BomNormalizerService(store=self.store)
        self.builder = PostingBuilderService(self.policy, normalizer=self.normalizer)
        self.lock_svc = GenerationLockService(self.store)
        self.annul_svc = DrawingAnnulmentService(
            self.store, normalizer=self.normalizer, generation_lock=self.lock_svc
        )
        self.manifest = DepotManifestService(self.store)
        self.drift = DriftVerifierService(self.store, self.policy)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _commit(self, parts, expected_version: int):
        norm, alias = self.normalizer.normalize_parts(parts, include_persisted_aliases=True)
        active = self.lock_svc.get_active_generation()
        base = IndexSnapshotPayload.from_dict(active.payload) if active is not None else None
        snap, _ = self.builder.build_incremental_snapshot(
            norm, base_snapshot=base, alias_to_canonical=alias.alias_to_canonical
        )
        return self.lock_svc.commit_generation(
            changeset_id=f"CS-{expected_version + 1}",
            depot_id="D1",
            operator="op",
            description=f"g{expected_version + 1}",
            snapshot=snap,
            expected_version=expected_version,
            alias_map=alias.alias_to_canonical,
        )

    def _seed_three_generations(self):
        g1 = self._commit(
            [
                RawBomPartInput(
                    part_id="P1", drawing_no="CRH380A-BG01-01", part_name="轴承",
                    spec_text="x", subsystem="s", attributes={"vehicle_series": "CRH380A"},
                ),
                RawBomPartInput(
                    part_id="P2", drawing_no="CRH380A-BR11-02", part_name="夹钳",
                    spec_text="x", subsystem="s",
                    vendor_aliases=("KNB-CAL-1102",),
                    attributes={"vehicle_series": "CRH380A"},
                ),
            ],
            0,
        )
        g2 = self._commit(
            [
                RawBomPartInput(
                    part_id="P3", drawing_no="CR400AF-BR12-09", part_name="旧闸片",
                    spec_text="x", subsystem="s", attributes={"vehicle_series": "CR400AF"},
                )
            ],
            1,
        )
        g3 = self._commit(
            [
                RawBomPartInput(
                    part_id="P4", drawing_no="CR400AF-BR12-10", part_name="新闸片",
                    spec_text="x", subsystem="s", attributes={"vehicle_series": "CR400AF"},
                )
            ],
            2,
        )
        return g1, g2, g3

    def test_ancestor_chain_helpers_walk_parent_links(self) -> None:
        g1, g2, g3 = self._seed_three_generations()
        gens = self.store.list_generations()
        chain = build_ancestor_chain(gens, g3.generation_id)
        self.assertEqual(chain, [g3.generation_id, g2.generation_id, g1.generation_id])
        self.assertTrue(is_ancestor_of_current(gens, g3.generation_id, g1.generation_id))
        self.assertTrue(is_ancestor_of_current(gens, g3.generation_id, g2.generation_id))
        self.assertFalse(is_ancestor_of_current(gens, g3.generation_id, g3.generation_id))
        self.assertFalse(is_ancestor_of_current(gens, g1.generation_id, g2.generation_id))

    def test_plan_only_considers_strict_ancestor_generations(self) -> None:
        g1, g2, g3 = self._seed_three_generations()
        receipt = self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-SCOPE-1", issuer="chief", reason="r",
                revoked_drawings=("CR400AF-BR12-09",), expected_version=3,
            )
        )
        plan = receipt.rollback_plan
        self.assertEqual(plan.ancestor_chain, (g3.generation_id, g2.generation_id, g1.generation_id))
        self.assertEqual(plan.candidate_evaluated, 2)
        self.assertIn(plan.recommended_generation_id, {g1.generation_id, g2.generation_id})

    def test_rollback_retains_in_scope_tombstone_and_releases_high_generation_only_one(self) -> None:
        g1, _g2, _g3 = self._seed_three_generations()
        self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-SCOPE-2", issuer="chief", reason="r",
                revoked_drawings=("CRH380A-BR11-02", "CR400AF-BR12-09"),
                expected_version=3,
            )
        )
        rb = self.annul_svc.execute_rollback(target_generation_id=g1.generation_id, expected_version=4)

        self.assertTrue(rb.rolled_back)
        self.assertTrue(rb.ancestor_chain_valid)
        # Baseline hazard present in G1 must remain sealed after rolling back.
        self.assertEqual(rb.retained_tombstones, ("CRH380A-BR11-02",))
        # G2-only new-part tombstone is released because its drawing does not exist in G1.
        self.assertEqual(rb.released_tombstones, ("CR400AF-BR12-09",))
        active = {t.canonical_drawing for t in self.store.list_active_tombstones()}
        self.assertEqual(active, {"CRH380A-BR11-02"})
        self.assertEqual(rb.target_generation_id, g1.generation_id)
        self.assertEqual(rb.surviving_part_count, 1)
        self.assertTrue(rb.proof_verified)
        self.assertEqual(rb.expected_active_digest, rb.new_active_digest)

    def test_rollback_rejects_non_ancestor_target_and_keeps_original_generation(self) -> None:
        g1, g2, g3 = self._seed_three_generations()
        self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-SCOPE-3", issuer="chief", reason="r",
                revoked_drawings=("CRH380A-BR11-01",), expected_version=3,
            )
        )
        # Roll back to G1 first; then G2/G3 become descendants and are illegal targets.
        rb_down = self.annul_svc.execute_rollback(target_generation_id=g1.generation_id, expected_version=4)
        self.assertTrue(rb_down.rolled_back)

        for illegal in (g2.generation_id, g3.generation_id):
            noop = self.annul_svc.execute_rollback(target_generation_id=illegal, expected_version=5)
            self.assertFalse(noop.rolled_back, msg=illegal)
            self.assertFalse(noop.ancestor_chain_valid)
            self.assertEqual(noop.target_generation_id, g1.generation_id)
            self.assertEqual(noop.new_lock_version, 5)
            self.assertEqual(self.store.get_lock_state().active_generation_id, g1.generation_id)
            self.assertEqual(self.store.get_lock_state().lock_version, 5)

    def test_rollback_unknown_generation_raises_value_error(self) -> None:
        self._seed_three_generations()
        with self.assertRaises(ValueError):
            self.annul_svc.execute_rollback(
                target_generation_id="GEN-DOES-NOT-EXIST", expected_version=3
            )

    def test_broken_parent_chain_blocks_rollback(self) -> None:
        g1, _g2, g3 = self._seed_three_generations()
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "UPDATE generations SET parent_generation_id = 'GEN-GHOST' WHERE generation_id = ?",
                (g3.generation_id,),
            )
            conn.commit()
        finally:
            conn.close()

        plan = self.annul_svc.plan_safe_rollback()
        self.assertIsNone(plan.recommended_generation_id)
        self.assertEqual(plan.ancestor_chain, (g3.generation_id,))
        rb = self.annul_svc.execute_rollback(target_generation_id=g1.generation_id, expected_version=3)
        self.assertFalse(rb.rolled_back)
        self.assertFalse(rb.ancestor_chain_valid)
        self.assertEqual(self.store.get_lock_state().active_generation_id, g3.generation_id)

    def test_proof_certificate_and_fingerprint_reproduce_after_scoped_rollback(self) -> None:
        g1, _g2, _g3 = self._seed_three_generations()
        annul_receipt = self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-SCOPE-4", issuer="chief", reason="r",
                revoked_drawings=("CRH380A-BR11-02", "CR400AF-BR12-09"),
                expected_version=3,
            )
        )
        second = self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-SCOPE-4B", issuer="chief", reason="r",
                revoked_drawings=("CRH380A-BG01-01",), expected_version=4,
            )
        )
        self.manifest.record_annulment(annul_receipt)
        self.manifest.record_annulment(second)
        rb = self.annul_svc.execute_rollback(target_generation_id=g1.generation_id, expected_version=5)
        self.manifest.record_rollback(rb)
        self.assertTrue(rb.proof_verified)

        cert = self.manifest.issue_proof_certificate()
        self.assertEqual(cert.audit_verdict, "VERIFIED_ALL_ANNULLED")
        self.assertEqual(cert.revoked_drawings, ("CRH380A-BG01-01", "CRH380A-BR11-02"))
        self.assertEqual(cert.surviving_doc_count, 0)

        fingerprint = self.drift.audit_fingerprint()
        self.assertTrue(fingerprint.digest_valid)
        self.assertEqual(fingerprint.status_code, "VERIFIED")
        ledger = self.manifest.verify_ledger()
        self.assertTrue(ledger.chain_valid)

    def test_classify_rollback_tombstones_matches_alias_and_canonical_codes(self) -> None:
        g1, _g2, _g3 = self._seed_three_generations()
        target = self.store.get_generation(g1.generation_id)
        retained, released = classify_rollback_tombstones(
            target, ["KNB-CAL-1102", "CRH380A-BR11-02", "CR400AF-BR12-09"]
        )
        # Both the alias and canonical form resolve into the G1 snapshot scope.
        self.assertEqual(retained, ("CRH380A-BR11-02", "KNB-CAL-1102"))
        self.assertEqual(released, ("CR400AF-BR12-09",))

    def test_recommit_after_rollback_keeps_baseline_tombstone_and_reproves_digest(self) -> None:
        g1, _g2, _g3 = self._seed_three_generations()
        self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-SCOPE-5", issuer="chief", reason="r",
                revoked_drawings=("CRH380A-BR11-02", "CR400AF-BR12-09"),
                expected_version=3,
            )
        )
        rb = self.annul_svc.execute_rollback(target_generation_id=g1.generation_id, expected_version=4)
        self.assertTrue(rb.rolled_back)

        g4 = self._commit(
            [
                RawBomPartInput(
                    part_id="P5", drawing_no="FXD3-TR22-03", part_name="传感器",
                    spec_text="x", subsystem="s", attributes={"vehicle_series": "FXD3"},
                )
            ],
            5,
        )
        self.assertEqual(g4.parent_generation_id, g1.generation_id)
        active = {t.canonical_drawing for t in self.store.list_active_tombstones()}
        self.assertEqual(active, {"CRH380A-BR11-02"})
        fingerprint = self.drift.audit_fingerprint()
        self.assertTrue(fingerprint.digest_valid)

    def test_retrieval_never_leaks_in_scope_hazard_after_rollback(self) -> None:
        g1, _g2, _g3 = self._seed_three_generations()
        probe = MultiFieldProbeService(self.store, self.policy)
        self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-SCOPE-6", issuer="chief", reason="r",
                revoked_drawings=("CRH380A-BR11-02", "CR400AF-BR12-09"),
                expected_version=3,
            )
        )
        rb = self.annul_svc.execute_rollback(target_generation_id=g1.generation_id, expected_version=4)
        self.assertTrue(rb.rolled_back)

        resp = probe.search(
            HybridQueryRequest(
                query_text="CRH380A 夹钳",
                attributes={"vehicle_series": "CRH380A"},
                top_k=10,
            )
        )
        returned = {h.canonical_drawing_code for h in resp.hits}
        self.assertNotIn("CRH380A-BR11-02", returned)
        self.assertEqual(resp.excluded_annulled_count, 1)
        # The released G2-only tombstone cannot resurrect anything because its drawing is
        # absent from the G1 snapshot anyway.
        self.assertNotIn("CR400AF-BR12-09", returned)


if __name__ == "__main__":
    unittest.main()
