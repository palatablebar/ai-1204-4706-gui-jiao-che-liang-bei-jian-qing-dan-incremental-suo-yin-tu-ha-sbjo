"""Service facade for incremental BM25F posting construction and sparse attribute encoding."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from spare_bom_index.bom_normalizer.contracts import NormalizedBomPart
from spare_bom_index.bom_normalizer.service import BomNormalizerService
from spare_bom_index.posting_builder.contracts import (
    IndexBuildSummary,
    IndexSnapshotPayload,
    IndexedPartDocument,
    SparseFeatureVector,
)
from spare_bom_index.posting_builder.inverted_encoder import (
    build_indexed_document,
    compile_snapshot,
    encode_sparse_attributes,
)


class PostingBuilderService:
    """Builds baseline and incremental multi-field hybrid BOM index snapshots."""

    def __init__(
        self,
        policy: Mapping[str, Any],
        normalizer: BomNormalizerService | None = None,
    ) -> None:
        self.policy = dict(policy)
        self.normalizer = normalizer or BomNormalizerService(
            prefix_priority=self.policy.get("canonical_prefix_priority", ("CRH", "FXD", "CR400", "BJC", "TB"))
        )

    def encode_query_attributes(
        self,
        attributes: Mapping[str, str],
        canonical_drawing_code: str = "",
    ) -> SparseFeatureVector:
        """Encode structured query filter attributes into the same normalized vector space."""
        attr_weights = self.policy.get("attribute_weights", {})
        return encode_sparse_attributes(
            attributes,
            attr_weights,
            canonical_drawing_code=canonical_drawing_code,
        )

    def build_incremental_snapshot(
        self,
        normalized_parts: Sequence[NormalizedBomPart],
        base_snapshot: IndexSnapshotPayload | None = None,
        alias_to_canonical: Mapping[str, str] | None = None,
    ) -> tuple[IndexSnapshotPayload, IndexBuildSummary]:
        """Merge normalized spare parts onto an optional base snapshot and recompute BM25F stats."""
        attr_weights = self.policy.get("attribute_weights", {})
        merged_docs: dict[str, IndexedPartDocument] = {}
        if base_snapshot is not None:
            merged_docs.update(base_snapshot.documents)

        added: list[str] = []
        updated: list[str] = []

        if alias_to_canonical:
            refreshed: dict[str, IndexedPartDocument] = {}
            for pid, existing in merged_docs.items():
                new_canon = alias_to_canonical.get(existing.normalized_drawing_code, existing.canonical_drawing_code)
                extra_aliases = [
                    code for code, canon in alias_to_canonical.items() if canon == new_canon
                ]
                combined_aliases = tuple(sorted(set(existing.vendor_aliases) | set(extra_aliases)))
                if new_canon != existing.canonical_drawing_code or combined_aliases != existing.vendor_aliases:
                    alias_tf = dict(existing.field_term_freqs.get("vendor_aliases", {}))
                    for alias in combined_aliases:
                        low = alias.lower()
                        alias_tf[low] = max(alias_tf.get(low, 0), 1)
                        for seg in low.split("-"):
                            if seg:
                                alias_tf[seg] = max(alias_tf.get(seg, 0), 1)
                    new_field_tf = dict(existing.field_term_freqs)
                    new_field_tf["vendor_aliases"] = dict(sorted(alias_tf.items()))
                    new_lengths = {fld: sum(m.values()) for fld, m in new_field_tf.items()}
                    new_vec = encode_sparse_attributes(
                        existing.attributes,
                        attr_weights,
                        canonical_drawing_code=new_canon,
                    )
                    refreshed[pid] = IndexedPartDocument(
                        part_id=existing.part_id,
                        raw_drawing_no=existing.raw_drawing_no,
                        normalized_drawing_code=existing.normalized_drawing_code,
                        canonical_drawing_code=new_canon,
                        part_name=existing.part_name,
                        spec_text=existing.spec_text,
                        subsystem=existing.subsystem,
                        vendor_aliases=combined_aliases,
                        attributes=existing.attributes,
                        field_term_freqs=new_field_tf,
                        field_lengths=new_lengths,
                        attribute_vector=new_vec,
                    )
                    updated.append(pid)
                else:
                    refreshed[pid] = existing
            merged_docs = refreshed

        for part in normalized_parts:
            alias_tokens = list(part.vendor_aliases)
            if part.canonical_drawing_code not in alias_tokens:
                alias_tokens.append(part.canonical_drawing_code)
            doc = build_indexed_document(part, alias_tokens, attr_weights)
            if part.part_id in merged_docs:
                updated.append(part.part_id)
            else:
                added.append(part.part_id)
            merged_docs[part.part_id] = doc

        snapshot = compile_snapshot(
            merged_docs,
            self.policy,
            added_part_ids=added,
            updated_part_ids=updated,
        )
        summary = IndexBuildSummary(
            doc_count=len(snapshot.documents),
            vocab_size=len(snapshot.postings),
            drawing_count=len(snapshot.drawing_to_parts),
            added_count=len(snapshot.added_part_ids),
            updated_count=len(snapshot.updated_part_ids),
            index_digest=snapshot.index_digest,
            policy_digest=snapshot.policy_digest,
        )
        return snapshot, summary
