"""Unit tests for M5 multi_field_probe (covering TRAP-31, TRAP-43, and TRAP-50)."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore, load_policy
from spare_bom_index.drawing_annulment import AnnulmentOrderRequest, DrawingAnnulmentService
from spare_bom_index.generation_lock import GenerationLockService
from spare_bom_index.multi_field_probe import HybridQueryRequest, MultiFieldProbeService
from spare_bom_index.posting_builder import PostingBuilderService


class TestMultiFieldProbe(unittest.TestCase):
    """Tests for hybrid BM25F + attribute cosine search, RRF/quantile fusion, Softmax, and empty hits."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.store = BomStore(Path(self.tmp_dir.name) / "probe_test.sqlite3")
        self.policy = load_policy()
        self.normalizer = BomNormalizerService(store=self.store)
        self.builder = PostingBuilderService(self.policy, normalizer=self.normalizer)
        self.lock_svc = GenerationLockService(self.store)
        self.annul_svc = DrawingAnnulmentService(
            self.store,
            normalizer=self.normalizer,
            generation_lock=self.lock_svc,
        )
        self.probe = MultiFieldProbeService(
            self.store,
            self.policy,
            normalizer=self.normalizer,
            posting_builder=self.builder,
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _seed_catalog(self) -> None:
        parts = [
            RawBomPartInput(
                part_id="SP-1",
                drawing_no="CRH380A-BG01-01（轴箱圆锥滚子轴承）",
                part_name="轴箱双列圆锥滚子轴承",
                spec_text="内径130mm 速度350km/h",
                subsystem="转向架系统",
                vendor_aliases=("SFK-BG130-OLD",),
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BOGIE", "safety_level": "CLASS_A"},
            ),
            RawBomPartInput(
                part_id="SP-2",
                drawing_no="CRH380A-BR11-02",
                part_name="盘形基础制动夹钳",
                spec_text="夹紧力42kN 带停放制动缸",
                subsystem="制动系统",
                vendor_aliases=("KNB-CAL-1102",),
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BRAKE", "safety_level": "CLASS_A"},
            ),
            RawBomPartInput(
                part_id="SP-3",
                drawing_no="CR400AF-BR12-10",
                part_name="高寒粉末冶金制动闸片",
                spec_text="摩擦系数0.37 燕尾滑槽",
                subsystem="制动系统",
                vendor_aliases=("TY-PAD-4010",),
                attributes={"vehicle_series": "CR400AF", "subsystem_code": "BRAKE", "safety_level": "CLASS_A"},
            ),
        ]
        norm, alias_rep = self.normalizer.normalize_parts(parts, include_persisted_aliases=False)
        snap, _ = self.builder.build_incremental_snapshot(norm, alias_to_canonical=alias_rep.alias_to_canonical)
        self.lock_svc.commit_generation(
            changeset_id="CS-BASE",
            depot_id="D1",
            operator="op",
            description="seed",
            snapshot=snap,
            expected_version=0,
            alias_map=alias_rep.alias_to_canonical,
        )

    def test_trap_31_stable_softmax_and_logsumexp_extreme_logits(self) -> None:
        """TRAP-31: extreme positive and negative logits stay finite and preserve ranking without NaN/Inf."""
        extreme_pos = [15000.0, 14999.0, 14997.5, -12000.0]
        lse, probs = self.probe.calibrate_logits(extreme_pos, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertGreater(probs[0], probs[1])
        self.assertGreater(probs[1], probs[2])
        self.assertEqual(probs[3], 0.0)

        extreme_neg = [-50000.0, -50001.0, -50002.0]
        lse_neg, probs_neg = self.probe.calibrate_logits(extreme_neg, temperature=1.0)
        self.assertTrue(math.isfinite(lse_neg))
        self.assertAlmostEqual(sum(probs_neg), 1.0, places=9)
        self.assertGreater(probs_neg[0], probs_neg[1])

    def test_trap_50_heterogeneous_fusion_scale_invariance_and_anti_naive_counterexample(self) -> None:
        """TRAP-50: constant positive scaling of BM25 or cosine leaves RRF/quantile ranking invariant."""
        # Anti-naive counterexample: SP-A wins cosine strongly (0.95 vs 0.10) while SP-B slightly
        # edges BM25 (12.0 vs 11.2). A naive weighted sum (0.62*BM25 + 0.38*cos) flips when BM25 is scaled.
        bm25 = {"SP-A": 11.2, "SP-B": 12.0, "SP-C": 7.5}
        cosine = {"SP-A": 0.95, "SP-B": 0.10, "SP-C": 0.80}

        for method in ("rrf", "quantile"):
            base_rank = [pid for pid, _ in self.probe.fuse_channels(bm25, cosine, method=method)]
            scaled_bm25 = {k: v * 1000.0 for k, v in bm25.items()}
            scaled_cos = {k: v * 0.001 for k, v in cosine.items()}
            scaled_rank = [pid for pid, _ in self.probe.fuse_channels(scaled_bm25, scaled_cos, method=method)]
            self.assertEqual(base_rank, scaled_rank)
            self.assertEqual(base_rank[0], "SP-A")

        # Demonstrate that naive linear weighted sum fails under 1000x BM25 scaling
        naive_scaled = sorted(
            bm25.keys(),
            key=lambda pid: -(0.62 * (bm25[pid] * 1000.0) + 0.38 * (cosine[pid] * 0.001)),
        )
        self.assertEqual(naive_scaled[0], "SP-B")

    def test_trap_43_empty_hit_and_all_annulled_return_explicit_status_without_zero_division(self) -> None:
        """TRAP-43: zero-match queries and fully-annulled catalogs return explicit status codes safely."""
        # 1. No active generation
        no_gen = self.probe.search(HybridQueryRequest(query_text="轴箱轴承"))
        self.assertEqual(no_gen.status_code, "NO_ACTIVE_GENERATION")
        self.assertEqual(no_gen.hits, ())
        self.assertEqual(no_gen.posterior_sum, 0.0)

        self._seed_catalog()
        # 2. Zero matching documents
        no_match = self.probe.search(
            HybridQueryRequest(query_text="液氦超导磁悬浮阀门", attributes={"vehicle_series": "MAGLEV_999"})
        )
        self.assertEqual(no_match.status_code, "EMPTY_HIT_NO_MATCH")
        self.assertEqual(no_match.hits, ())
        self.assertEqual(no_match.posterior_sum, 0.0)

        # 3. All drawings annulled
        self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-ALL",
                issuer="chief",
                reason="全量撤版演练",
                revoked_drawings=("CRH380A-BG01-01", "CRH380A-BR11-02", "CR400AF-BR12-10"),
                expected_version=1,
            )
        )
        all_annulled = self.probe.search(HybridQueryRequest(query_text="轴箱轴承"))
        self.assertEqual(all_annulled.status_code, "EMPTY_HIT_ALL_ANNULLED")
        self.assertEqual(all_annulled.excluded_annulled_count, 3)
        self.assertEqual(all_annulled.hits, ())
        self.assertEqual(all_annulled.posterior_sum, 0.0)

    def test_hybrid_search_resolves_vendor_alias_and_ranks_exact_part_first(self) -> None:
        """Querying by legacy vendor alias code retrieves the canonical spare part at rank 1."""
        self._seed_catalog()
        resp = self.probe.search(
            HybridQueryRequest(
                query_text="ＳＦＫ－ＢＧ１３０－ＯＬＤ",
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BOGIE"},
                top_k=3,
            )
        )
        self.assertEqual(resp.status_code, "OK")
        self.assertEqual(resp.hits[0].part_id, "SP-1")
        self.assertEqual(resp.hits[0].canonical_drawing_code, "CRH380A-BG01-01")
        self.assertAlmostEqual(resp.posterior_sum, 1.0, places=6)

    def test_search_hits_warm_cache_on_identical_active_generation(self) -> None:
        """Second identical query on unchanged generation hits SQLite retrieval cache cleanly."""
        self._seed_catalog()
        req = HybridQueryRequest(query_text="盘形基础制动夹钳", attributes={"subsystem_code": "BRAKE"})
        first = self.probe.search(req)
        second = self.probe.search(req)
        self.assertEqual(first.cache_status, "MISS")
        self.assertEqual(second.cache_status, "HIT")
        self.assertFalse(second.stale_cache_rejected)
        self.assertEqual([h.part_id for h in first.hits], [h.part_id for h in second.hits])

    def test_quantile_fusion_mode_executes_and_calibrates_posteriors(self) -> None:
        """Quantile fusion mode ranks matching spare parts and produces valid Softmax posteriors."""
        self._seed_catalog()
        resp = self.probe.search(
            HybridQueryRequest(
                query_text="粉末冶金 制动闸片",
                attributes={"vehicle_series": "CR400AF", "subsystem_code": "BRAKE"},
                fusion_method="quantile",
            )
        )
        self.assertEqual(resp.status_code, "OK")
        self.assertEqual(resp.fusion_method, "quantile")
        self.assertEqual(resp.hits[0].part_id, "SP-3")
        self.assertAlmostEqual(resp.posterior_sum, 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
