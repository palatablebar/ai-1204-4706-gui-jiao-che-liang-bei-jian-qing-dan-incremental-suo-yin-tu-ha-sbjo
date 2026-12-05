"""Unit tests for M2 posting_builder."""

from __future__ import annotations

import math
import unittest

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import load_policy
from spare_bom_index.posting_builder import IndexSnapshotPayload, PostingBuilderService


class TestPostingBuilder(unittest.TestCase):
    """Tests for multi-field BM25F inverted index construction and sparse attribute encoding."""

    def setUp(self) -> None:
        self.policy = load_policy()
        self.normalizer = BomNormalizerService()
        self.builder = PostingBuilderService(self.policy, normalizer=self.normalizer)

    def _sample_parts(self) -> list[RawBomPartInput]:
        return [
            RawBomPartInput(
                part_id="SP-1",
                drawing_no="CRH380A-BG01-01（轴箱轴承）",
                part_name="轴箱圆锥滚子轴承",
                spec_text="内径130mm 油脂润滑",
                subsystem="转向架系统",
                vendor_aliases=("SFK-BG130",),
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BOGIE", "safety_level": "CLASS_A"},
            ),
            RawBomPartInput(
                part_id="SP-2",
                drawing_no="CR400AF-BR12-09",
                part_name="粉末冶金制动闸片",
                spec_text="摩擦系数0.36 燕尾安装",
                subsystem="制动系统",
                vendor_aliases=("TY-PAD-4009",),
                attributes={"vehicle_series": "CR400AF", "subsystem_code": "BRAKE", "safety_level": "CLASS_A"},
            ),
        ]

    def test_build_baseline_postings_and_bm25f_stats(self) -> None:
        """Building baseline snapshot populates 5-field postings, IDF, and avg field lengths."""
        norm_parts, alias_rep = self.normalizer.normalize_parts(self._sample_parts(), include_persisted_aliases=False)
        snapshot, summary = self.builder.build_incremental_snapshot(
            norm_parts, alias_to_canonical=alias_rep.alias_to_canonical
        )

        self.assertEqual(summary.doc_count, 2)
        self.assertEqual(summary.added_count, 2)
        self.assertEqual(summary.updated_count, 0)
        self.assertIn("crh380a-bg01-01", snapshot.postings)
        self.assertIn("drawing_no", snapshot.postings["crh380a-bg01-01"]["SP-1"])
        self.assertGreater(snapshot.idf["crh380a-bg01-01"], 0.0)
        self.assertGreater(snapshot.avg_field_lengths["part_name"], 0.0)

    def test_sparse_attribute_vector_is_l2_normalized(self) -> None:
        """Encoded sparse attribute vectors have unit L2 norm and include drawing prefix feature."""
        vec = self.builder.encode_query_attributes(
            {"vehicle_series": "CRH380A", "subsystem_code": "BOGIE", "voltage_class": "NONE"},
            canonical_drawing_code="CRH380A-BG01-01",
        )
        self.assertNotIn("voltage_class=NONE", vec.weights)
        self.assertIn("vehicle_series=CRH380A", vec.weights)
        self.assertIn("drawing_prefix=CRH380A", vec.weights)
        norm = math.sqrt(sum(w * w for w in vec.weights.values()))
        self.assertAlmostEqual(norm, 1.0, places=6)

    def test_incremental_snapshot_merges_new_and_updated_parts(self) -> None:
        """Incremental build preserves existing docs, adds new docs, and tracks updates cleanly."""
        base_norm, base_alias = self.normalizer.normalize_parts(self._sample_parts(), include_persisted_aliases=False)
        base_snap, _ = self.builder.build_incremental_snapshot(
            base_norm, alias_to_canonical=base_alias.alias_to_canonical
        )

        delta_raw = [
            RawBomPartInput(
                part_id="SP-3",
                drawing_no="FXD3-TR22-03",
                part_name="牵引电机温度传感器",
                spec_text="PT100双支冗余",
                subsystem="牵引系统",
                vendor_aliases=("ZZD-PT100",),
                attributes={"vehicle_series": "FXD3", "subsystem_code": "TRACTION"},
            )
        ]
        delta_norm, delta_alias = self.normalizer.normalize_parts(
            delta_raw,
            alias_pairs=[("CRH380A-BG01-01", "SKF-OEM-NEW")],
            include_persisted_aliases=False,
        )
        inc_snap, inc_summary = self.builder.build_incremental_snapshot(
            delta_norm,
            base_snapshot=base_snap,
            alias_to_canonical=delta_alias.alias_to_canonical,
        )

        self.assertEqual(inc_summary.doc_count, 3)
        self.assertIn("SP-3", inc_snap.added_part_ids)
        self.assertIn("SP-1", inc_snap.updated_part_ids)
        self.assertIn("SKF-OEM-NEW", inc_snap.documents["SP-1"].vendor_aliases)
        self.assertNotEqual(inc_snap.index_digest, base_snap.index_digest)

    def test_snapshot_roundtrip_serialization_preserves_digest(self) -> None:
        """Serializing and deserializing IndexSnapshotPayload preserves all fields and digest."""
        norm_parts, alias_rep = self.normalizer.normalize_parts(self._sample_parts(), include_persisted_aliases=False)
        snap, _ = self.builder.build_incremental_snapshot(
            norm_parts, alias_to_canonical=alias_rep.alias_to_canonical
        )
        restored = IndexSnapshotPayload.from_dict(snap.to_dict())
        self.assertEqual(restored.index_digest, snap.index_digest)
        self.assertEqual(restored.policy_digest, snap.policy_digest)
        self.assertEqual(set(restored.documents), set(snap.documents))
        self.assertEqual(restored.drawing_to_parts, snap.drawing_to_parts)

    def test_empty_attributes_produce_zero_norm_vector(self) -> None:
        """Documents or queries with no active attributes return an empty sparse vector safely."""
        vec = self.builder.encode_query_attributes({"voltage_class": "NONE"}, canonical_drawing_code="")
        self.assertEqual(vec.weights, {})
        self.assertEqual(vec.raw_norm, 0.0)


if __name__ == "__main__":
    unittest.main()
