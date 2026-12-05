"""Unit tests for M1 bom_normalizer (covering TRAP-22 and TRAP-45)."""

from __future__ import annotations

import itertools
import tempfile
import unittest
from pathlib import Path

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore


class TestBomNormalizer(unittest.TestCase):
    """Tests for offset-preserving rail drawing normalization and alias equivalence classes."""

    def setUp(self) -> None:
        self.normalizer = BomNormalizerService()

    def test_trap_45_fullwidth_mixed_script_offset_recovery(self) -> None:
        """TRAP-45: fullwidth hyphens, brackets, and mixed CJK/ASCII specs map exact raw offsets."""
        raw = "　ＣＲＨ３８０Ａ－ＢＧ０１－０１（轴箱双列圆锥滚子轴承／１３０ｍｍ）　"
        res = self.normalizer.normalize_text(raw)

        self.assertEqual(res.drawing_core, "CRH380A-BG01-01")
        self.assertEqual(res.bracket_notes, ("轴箱双列圆锥滚子轴承/130mm",))
        self.assertTrue(len(res.tokens) > 0)

        for tok in res.tokens:
            raw_start, raw_end, raw_slice = self.normalizer.map_span_to_raw(
                res, tok.norm_start, tok.norm_end
            )
            self.assertEqual((raw_start, raw_end), (tok.raw_start, tok.raw_end))
            self.assertEqual(raw_slice, raw[raw_start:raw_end])
            # Re-normalizing the recovered raw slice must match the normalized token text
            renorm = self.normalizer.normalize_text(raw_slice).normalized_text.lower()
            self.assertEqual(renorm, tok.token)

    def test_trap_45_em_dash_and_square_brackets_offsets(self) -> None:
        """TRAP-45: en-dash/em-dash and fullwidth square brackets retain exact char alignment."""
        raw = "ＦＸＤ３—ＴＲ２２–０３【牵引电机PT100传感器（双支）】"
        res = self.normalizer.normalize_text(raw)

        self.assertEqual(res.drawing_core, "FXD3-TR22-03")
        code_tokens = [t for t in res.tokens if t.token == "fxd3-tr22-03"]
        self.assertEqual(len(code_tokens), 1)
        tok = code_tokens[0]
        self.assertEqual(raw[tok.raw_start : tok.raw_end], "ＦＸＤ３—ＴＲ２２–０３")

        cjk_tokens = [t for t in res.tokens if t.token == "牵引"]
        self.assertEqual(len(cjk_tokens), 1)
        self.assertEqual(raw[cjk_tokens[0].raw_start : cjk_tokens[0].raw_end], "牵引")

    def test_trap_22_alias_equivalence_order_invariance(self) -> None:
        """TRAP-22: shuffling and reversing vendor alias pairs produces identical canonical classes."""
        base_pairs = [
            ("SFK-BG130-OLD", "ZXY-380A-01A"),
            ("OEM-LEGACY-99", "SFK-BG130-OLD"),
            ("ZXY-380A-01A", "CRH380A-BG01-01"),
            ("KNB-CAL-1102", "CRH380A-BR11-02"),
        ]
        reference = self.normalizer.merge_aliases(base_pairs, include_persisted=False)
        self.assertEqual(reference.alias_to_canonical["OEM-LEGACY-99"], "CRH380A-BG01-01")
        self.assertEqual(reference.alias_to_canonical["SFK-BG130-OLD"], "CRH380A-BG01-01")
        self.assertEqual(reference.group_count, 2)

        for perm in itertools.permutations(base_pairs):
            flipped = [(b, a) if idx % 2 == 1 else (a, b) for idx, (a, b) in enumerate(perm)]
            candidate = self.normalizer.merge_aliases(flipped, include_persisted=False)
            self.assertEqual(candidate.alias_to_canonical, reference.alias_to_canonical)
            self.assertEqual(candidate.canonical_groups, reference.canonical_groups)

    def test_normalize_parts_assigns_canonical_drawing_and_aliases(self) -> None:
        """Normalizing raw parts merges inline vendor aliases and sorts output deterministically."""
        parts = [
            RawBomPartInput(
                part_id="SP-02",
                drawing_no="SFK-BG130-OLD（旧厂图号）",
                part_name="轴箱轴承",
                spec_text="内径130mm",
                subsystem="转向架",
                vendor_aliases=("ZXY-380A-01A",),
                attributes={"Vehicle_Series": "crh380a"},
            ),
            RawBomPartInput(
                part_id="SP-01",
                drawing_no="ＣＲＨ３８０Ａ－ＢＧ０１－０１",
                part_name="轴箱圆锥滚子轴承",
                spec_text="外径240mm",
                subsystem="转向架",
                vendor_aliases=("SFK-BG130-OLD",),
                attributes={"Vehicle_Series": "CRH380A"},
            ),
        ]
        normalized, report = self.normalizer.normalize_parts(parts, include_persisted_aliases=False)
        self.assertEqual([p.part_id for p in normalized], ["SP-01", "SP-02"])
        self.assertEqual(normalized[0].canonical_drawing_code, "CRH380A-BG01-01")
        self.assertEqual(normalized[1].canonical_drawing_code, "CRH380A-BG01-01")
        self.assertEqual(normalized[1].attributes["vehicle_series"], "CRH380A")
        self.assertEqual(report.group_count, 1)

    def test_resolve_drawing_code_uses_persisted_store_aliases(self) -> None:
        """Alias lookup falls back to SQLite persisted alias equivalences when no map is passed."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            store = BomStore(Path(tmp_dir) / "alias.sqlite3")
            store.save_generation_atomic(
                generation_id="GEN-0001-TEST",
                parent_generation_id=None,
                changeset_id="CS-1",
                depot_id="DEPOT-1",
                operator="tester",
                description="seed",
                expected_version=0,
                index_digest="d1",
                policy_digest="p1",
                doc_count=0,
                payload={"documents": {}},
                substitutions=[],
                alias_map={"OLD-FACTORY-77": "CR400AF-TR21-01"},
            )
            svc = BomNormalizerService(store=store)
            self.assertEqual(svc.resolve_drawing_code("ＯＬＤ－ＦＡＣＴＯＲＹ－７７"), "CR400AF-TR21-01")

    def test_map_span_rejects_out_of_bounds_slice(self) -> None:
        """Invalid normalized offset ranges raise explicit ValueError instead of silent truncation."""
        res = self.normalizer.normalize_text("CRH380A-BG01")
        with self.assertRaises(ValueError):
            self.normalizer.map_span_to_raw(res, 0, len(res.normalized_text) + 5)
        with self.assertRaises(ValueError):
            self.normalizer.map_span_to_raw(res, 4, 2)


if __name__ == "__main__":
    unittest.main()
