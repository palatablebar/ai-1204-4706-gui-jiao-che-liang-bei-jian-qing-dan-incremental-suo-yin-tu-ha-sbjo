"""Service facade for BOM drawing normalization, offset recovery, and alias equivalence merging."""

from __future__ import annotations

from typing import Iterable, Sequence

from spare_bom_index.bom_normalizer.contracts import (
    AliasEquivalenceReport,
    NormalizedBomPart,
    NormalizedTextResult,
    RawBomPartInput,
)
from spare_bom_index.bom_normalizer.drawing_codec import (
    AliasEquivalenceSolver,
    canonicalize_code_token,
    map_normalized_span_to_raw,
    normalize_with_offsets,
)
from spare_bom_index.core.bom_store import BomStore


class BomNormalizerService:
    """Coordinates offset-preserving drawing text normalization and alias equivalence classes."""

    def __init__(
        self,
        store: BomStore | None = None,
        prefix_priority: Sequence[str] = ("CRH", "FXD", "CR400", "BJC", "TB"),
    ) -> None:
        self.store = store
        self.prefix_priority = tuple(prefix_priority)

    def normalize_text(self, raw_text: str) -> NormalizedTextResult:
        """Normalize a raw rail spec/drawing string with full character offset mapping."""
        return normalize_with_offsets(raw_text)

    def map_span_to_raw(
        self,
        result: NormalizedTextResult,
        norm_start: int,
        norm_end: int,
    ) -> tuple[int, int, str]:
        """Resolve a normalized character span back to its exact raw substring and bounds."""
        return map_normalized_span_to_raw(result, norm_start, norm_end)

    def merge_aliases(
        self,
        alias_pairs: Iterable[tuple[str, str]],
        standalone_codes: Iterable[str] = (),
        include_persisted: bool = True,
    ) -> AliasEquivalenceReport:
        """Build an order-invariant canonical alias table incorporating persisted aliases if desired."""
        all_pairs: list[tuple[str, str]] = list(alias_pairs)
        all_codes: list[str] = list(standalone_codes)
        if include_persisted and self.store is not None:
            existing = self.store.get_alias_map()
            for alias_code, canonical_code in existing.items():
                all_pairs.append((alias_code, canonical_code))
                all_codes.append(canonical_code)
        solver = AliasEquivalenceSolver(self.prefix_priority)
        return solver.build_report(all_pairs, standalone_codes=all_codes)

    def resolve_drawing_code(self, raw_code: str, alias_map: dict[str, str] | None = None) -> str:
        """Resolve any raw or vendor alias drawing string to its canonical drawing code."""
        code = canonicalize_code_token(raw_code)
        if alias_map and code in alias_map:
            return alias_map[code]
        if self.store is not None:
            persisted = self.store.get_alias_map()
            if code in persisted:
                return persisted[code]
        return code

    def normalize_parts(
        self,
        raw_parts: Sequence[RawBomPartInput],
        alias_pairs: Sequence[tuple[str, str]] = (),
        include_persisted_aliases: bool = True,
    ) -> tuple[list[NormalizedBomPart], AliasEquivalenceReport]:
        """Normalize a batch of rail spare parts and assign canonical drawing representatives."""
        collected_pairs: list[tuple[str, str]] = list(alias_pairs)
        standalone_codes: list[str] = []
        pre_drawing: dict[str, NormalizedTextResult] = {}

        for part in raw_parts:
            d_res = normalize_with_offsets(part.drawing_no)
            pre_drawing[part.part_id] = d_res
            core = d_res.drawing_core
            if core:
                standalone_codes.append(core)
            for alias in part.vendor_aliases:
                alias_core = canonicalize_code_token(alias)
                if alias_core and core:
                    collected_pairs.append((core, alias_core))

        alias_report = self.merge_aliases(
            collected_pairs,
            standalone_codes=standalone_codes,
            include_persisted=include_persisted_aliases,
        )

        normalized_parts: list[NormalizedBomPart] = []
        for part in raw_parts:
            d_res = pre_drawing[part.part_id]
            norm_code = d_res.drawing_core
            canonical = alias_report.alias_to_canonical.get(norm_code, norm_code)
            canonical_aliases = tuple(
                sorted(
                    {
                        canonicalize_code_token(a)
                        for a in part.vendor_aliases
                        if canonicalize_code_token(a)
                    }
                    | set(alias_report.canonical_groups.get(canonical, ()))
                )
            )
            normalized_parts.append(
                NormalizedBomPart(
                    part_id=part.part_id,
                    raw_drawing_no=part.drawing_no,
                    normalized_drawing_code=norm_code,
                    canonical_drawing_code=canonical,
                    drawing_result=d_res,
                    part_name_result=normalize_with_offsets(part.part_name),
                    spec_result=normalize_with_offsets(part.spec_text),
                    subsystem_result=normalize_with_offsets(part.subsystem),
                    vendor_aliases=canonical_aliases,
                    attributes={k.strip().lower(): v.strip().upper() for k, v in part.attributes.items() if k.strip()},
                )
            )

        normalized_parts.sort(key=lambda item: item.part_id)
        return normalized_parts, alias_report
