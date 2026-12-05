"""Unit tests for M6 drift_verifier (covering TRAP-43 and TRAP-54)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore, load_policy
from spare_bom_index.drawing_annulment import AnnulmentOrderRequest, DrawingAnnulmentService
from spare_bom_index.drift_verifier import DriftVerifierService, QueryEvalCase
from spare_bom_index.generation_lock import GenerationLockService
from spare_bom_index.multi_field_probe import HybridQueryRequest, MultiFieldProbeService
from spare_bom_index.posting_builder import IndexSnapshotPayload, PostingBuilderService


class TestDriftVerifier(unittest.TestCase):
    """Tests for generation fingerprint verification, TRAP-54 stale cache invalidation, and recall drift."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "drift_test.sqlite3"
        self.store = BomStore(self.db_path)
        self.policy = load_policy()
        self.normalizer = BomNormalizerService(store=self.store)
        self.builder = PostingBuilderService(self.policy, normalizer=self.normalizer)
        self.lock_svc = GenerationLockService(self.store)
        self.annul_svc = DrawingAnnulmentService(
            self.store, normalizer=self.normalizer, generation_lock=self.lock_svc
        )
        self.probe = MultiFieldProbeService(
            self.store, self.policy, normalizer=self.normalizer, posting_builder=self.builder
        )
        self.verifier = DriftVerifierService(self.store, self.policy, probe_service=self.probe)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _seed_catalog(self):
        parts = [
            RawBomPartInput(
                part_id="SP-1",
                drawing_no="CRH380A-BR11-02",
                part_name="盘形制动夹钳",
                spec_text="额定夹紧力42kN",
                subsystem="制动系统",
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
            ),
            RawBomPartInput(
                part_id="SP-2",
                drawing_no="CR400AF-BR12-10",
                part_name="高寒粉末冶金制动闸片",
                spec_text="摩擦系数0.37 燕尾滑槽",
                subsystem="制动系统",
                attributes={"vehicle_series": "CR400AF", "subsystem_code": "BRAKE"},
            ),
        ]
        norm, alias_rep = self.normalizer.normalize_parts(parts, include_persisted_aliases=False)
        snap, _ = self.builder.build_incremental_snapshot(norm, alias_to_canonical=alias_rep.alias_to_canonical)
        return self.lock_svc.commit_generation(
            changeset_id="CS-DRIFT-1",
            depot_id="D1",
            operator="op",
            description="base",
            snapshot=snap,
            expected_version=0,
            alias_map=alias_rep.alias_to_canonical,
        )

    def test_trap_54_stale_cache_detected_and_recomputed_after_drawing_annulment(self) -> None:
        """TRAP-54: revoking a drawing invalidates warm cache and recomputes with zero leakage."""
        self._seed_catalog()
        req = HybridQueryRequest(
            query_text="CRH380A 盘形制动夹钳",
            attributes={"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
        )
        before = self.probe.search(req)
        self.assertEqual(before.hits[0].canonical_drawing_code, "CRH380A-BR11-02")

        # Annul drawing without manually purging cache first
        self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-54",
                issuer="chief",
                reason="夹钳图号废止",
                revoked_drawings=("CRH380A-BR11-02",),
                expected_version=1,
            ),
            purge_stale_cache=False,
        )

        # Cache auditor detects leaked stale entry before recomputation
        audit = self.verifier.run_drift_audit(
            [
                QueryEvalCase(
                    query_id="Q-ANNUL-CHECK",
                    query_text="CRH380A 盘形制动夹钳",
                    attributes={"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
                    expected_excluded_drawings=("CRH380A-BR11-02",),
                )
            ],
            auto_purge_before_eval=False,
        )
        self.assertEqual(audit.cache_audit.leaked_entries, 1)
        self.assertEqual(audit.cache_audit.stale_entries, 1)
        self.assertTrue(audit.query_metrics[0].stale_cache_rejected)
        self.assertEqual(audit.annulled_leakage_count, 0)
        self.assertTrue(audit.overall_passed)

    def test_trap_54_generation_switch_auto_invalidates_stale_cache(self) -> None:
        """TRAP-54: committing a new generation triggers stale cache rejection and recomputation."""
        self._seed_catalog()
        q = HybridQueryRequest(query_text="制动闸片", attributes={"subsystem_code": "BRAKE"})
        r_old = self.probe.search(q)
        self.assertEqual(r_old.cache_status, "MISS")

        # Commit generation 2 with a new brake pad part
        delta = [
            RawBomPartInput(
                part_id="SP-3",
                drawing_no="CR400AF-BR12-11",
                part_name="新一代制动闸片总成",
                spec_text="高寒低磨耗 制动闸片",
                subsystem="制动系统",
                attributes={"vehicle_series": "CR400AF", "subsystem_code": "BRAKE"},
            )
        ]
        n2, a2 = self.normalizer.normalize_parts(delta, include_persisted_aliases=True)
        base_snap = IndexSnapshotPayload.from_dict(self.lock_svc.get_active_generation().payload)
        s2, _ = self.builder.build_incremental_snapshot(n2, base_snapshot=base_snap, alias_to_canonical=a2.alias_to_canonical)
        self.lock_svc.commit_generation(
            changeset_id="CS-DRIFT-2",
            depot_id="D1",
            operator="op",
            description="gen2",
            snapshot=s2,
            expected_version=1,
            alias_map=a2.alias_to_canonical,
        )

        r_new = self.probe.search(q)
        self.assertTrue(r_new.stale_cache_rejected)
        self.assertEqual(r_new.cache_status, "STALE_RECOMPUTED")
        self.assertIn("SP-3", [h.part_id for h in r_new.hits])

    def test_trap_43_empty_relevant_set_metrics_avoid_zero_division(self) -> None:
        """TRAP-43: evaluating a query with an empty relevant_part_ids set returns explicit status."""
        self._seed_catalog()
        audit = self.verifier.run_drift_audit(
            [
                QueryEvalCase(
                    query_id="Q-EMPTY-REL",
                    query_text="制动闸片",
                    relevant_part_ids=(),
                )
            ]
        )
        self.assertEqual(audit.query_metrics[0].metric_status, "EMPTY_RELEVANT_SET")
        self.assertIsNone(audit.query_metrics[0].recall_at_k)
        self.assertIsNone(audit.query_metrics[0].ndcg_at_k)
        self.assertTrue(audit.overall_passed)

    def test_fingerprint_audit_detects_tampered_active_digest(self) -> None:
        """Corrupting lock_state.active_digest is flagged as ACTIVE_DIGEST_DRIFT by audit_fingerprint."""
        self._seed_catalog()
        ok_fp = self.verifier.audit_fingerprint()
        self.assertTrue(ok_fp.digest_valid)
        self.assertEqual(ok_fp.status_code, "VERIFIED")

        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("UPDATE lock_state SET active_digest = 'deadbeef' WHERE scope = 'active_bom'")
            conn.commit()
        finally:
            conn.close()

        bad_fp = self.verifier.audit_fingerprint()
        self.assertFalse(bad_fp.digest_valid)
        self.assertEqual(bad_fp.status_code, "ACTIVE_DIGEST_DRIFT")

    def test_recall_degradation_flags_drop_beyond_threshold(self) -> None:
        """Recall dropping below baseline minus max_recall_drop sets recall_degraded=True."""
        self._seed_catalog()
        audit = self.verifier.run_drift_audit(
            [
                QueryEvalCase(
                    query_id="Q-MISS-REL",
                    query_text="制动闸片",
                    relevant_part_ids=("SP-NON-EXISTENT",),
                )
            ],
            baseline_recall_at_k=1.0,
        )
        self.assertEqual(audit.mean_recall_at_k, 0.0)
        self.assertEqual(audit.recall_drop, 1.0)
        self.assertTrue(audit.recall_degraded)
        self.assertFalse(audit.overall_passed)


if __name__ == "__main__":
    unittest.main()
