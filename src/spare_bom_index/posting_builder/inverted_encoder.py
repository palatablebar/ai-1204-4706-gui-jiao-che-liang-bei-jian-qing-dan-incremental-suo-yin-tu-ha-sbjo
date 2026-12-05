"""Multi-field BM25F inverted index builder and sparse structured attribute vector encoder."""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Mapping, Sequence

from spare_bom_index.bom_normalizer.contracts import NormalizedBomPart, NormalizedTextResult
from spare_bom_index.core.bom_store import compute_json_digest
from spare_bom_index.posting_builder.contracts import (
    IndexSnapshotPayload,
    IndexedPartDocument,
    SparseFeatureVector,
)

INDEX_FIELDS = ("drawing_no", "part_name", "spec_text", "subsystem", "vendor_aliases")


def extract_field_term_counts(result: NormalizedTextResult) -> dict[str, int]:
    """Count token frequencies from a normalized text result."""
    counts: Counter[str] = Counter()
    for span in result.tokens:
        if span.token:
            counts[span.token] += 1
    return dict(sorted(counts.items()))


def encode_sparse_attributes(
    attributes: Mapping[str, str],
    attribute_weights: Mapping[str, float],
    canonical_drawing_code: str = "",
) -> SparseFeatureVector:
    """Encode structured rail spare part attributes into an L2-normalized sparse vector."""
    raw_vec: dict[str, float] = {}
    for key, value in sorted(attributes.items()):
        norm_key = str(key).strip().lower()
        norm_val = str(value).strip().upper()
        if not norm_key or not norm_val or norm_val == "NONE":
            continue
        weight = float(attribute_weights.get(norm_key, 1.0))
        if weight <= 0.0:
            continue
        feature = f"{norm_key}={norm_val}"
        raw_vec[feature] = weight

    if canonical_drawing_code:
        prefix = canonical_drawing_code.split("-", 1)[0].strip().upper()
        if prefix:
            raw_vec[f"drawing_prefix={prefix}"] = 0.75

    sq_sum = sum(v * v for v in raw_vec.values())
    norm = math.sqrt(sq_sum)
    if norm <= 0.0:
        return SparseFeatureVector(weights={}, raw_norm=0.0)
    normalized = {k: v / norm for k, v in sorted(raw_vec.items())}
    return SparseFeatureVector(weights=normalized, raw_norm=norm)


def build_indexed_document(
    part: NormalizedBomPart,
    alias_tokens: Sequence[str],
    attribute_weights: Mapping[str, float],
) -> IndexedPartDocument:
    """Convert one normalized spare part into a multi-field document with sparse vector."""
    drawing_tf = extract_field_term_counts(part.drawing_result)
    if part.canonical_drawing_code:
        low_canon = part.canonical_drawing_code.lower()
        drawing_tf[low_canon] = drawing_tf.get(low_canon, 0) + 1
        for seg in low_canon.split("-"):
            if seg:
                drawing_tf[seg] = drawing_tf.get(seg, 0) + 1

    part_name_tf = extract_field_term_counts(part.part_name_result)
    spec_tf = extract_field_term_counts(part.spec_result)
    subsystem_tf = extract_field_term_counts(part.subsystem_result)

    alias_counter: Counter[str] = Counter()
    for tok in alias_tokens:
        clean = tok.strip().lower()
        if clean:
            alias_counter[clean] += 1
            for seg in clean.split("-"):
                if seg:
                    alias_counter[seg] += 1

    field_term_freqs = {
        "drawing_no": dict(sorted(drawing_tf.items())),
        "part_name": dict(sorted(part_name_tf.items())),
        "spec_text": dict(sorted(spec_tf.items())),
        "subsystem": dict(sorted(subsystem_tf.items())),
        "vendor_aliases": dict(sorted(alias_counter.items())),
    }
    field_lengths = {fld: sum(tf_map.values()) for fld, tf_map in field_term_freqs.items()}
    attr_vec = encode_sparse_attributes(
        part.attributes,
        attribute_weights,
        canonical_drawing_code=part.canonical_drawing_code,
    )

    return IndexedPartDocument(
        part_id=part.part_id,
        raw_drawing_no=part.raw_drawing_no,
        normalized_drawing_code=part.normalized_drawing_code,
        canonical_drawing_code=part.canonical_drawing_code,
        part_name=part.part_name_result.normalized_text,
        spec_text=part.spec_result.normalized_text,
        subsystem=part.subsystem_result.normalized_text,
        vendor_aliases=part.vendor_aliases,
        attributes=dict(part.attributes),
        field_term_freqs=field_term_freqs,
        field_lengths=field_lengths,
        attribute_vector=attr_vec,
    )


def compile_snapshot(
    documents: Mapping[str, IndexedPartDocument],
    policy: Mapping[str, Any],
    added_part_ids: Sequence[str] = (),
    updated_part_ids: Sequence[str] = (),
) -> IndexSnapshotPayload:
    """Compile inverted postings, BM25F corpus statistics, and deterministic index digest."""
    postings: dict[str, dict[str, dict[str, int]]] = {}
    doc_freq: dict[str, int] = {}
    field_len_totals: dict[str, int] = {fld: 0 for fld in INDEX_FIELDS}
    drawing_buckets: dict[str, list[str]] = {}

    sorted_docs = dict(sorted(documents.items()))
    doc_count = len(sorted_docs)

    for part_id, doc in sorted_docs.items():
        drawing_buckets.setdefault(doc.canonical_drawing_code, []).append(part_id)
        seen_terms: set[str] = set()
        for fld in INDEX_FIELDS:
            tf_map = doc.field_term_freqs.get(fld, {})
            field_len_totals[fld] += int(doc.field_lengths.get(fld, 0))
            for term, freq in tf_map.items():
                if freq <= 0:
                    continue
                seen_terms.add(term)
                postings.setdefault(term, {}).setdefault(part_id, {})[fld] = int(freq)
        for term in seen_terms:
            doc_freq[term] = doc_freq.get(term, 0) + 1

    idf: dict[str, float] = {}
    for term, df in sorted(doc_freq.items()):
        idf[term] = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5)) if doc_count > 0 else 0.0

    avg_field_lengths = {
        fld: (field_len_totals[fld] / doc_count if doc_count > 0 else 0.0)
        for fld in INDEX_FIELDS
    }
    drawing_to_parts = {
        code: tuple(sorted(set(pids)))
        for code, pids in sorted(drawing_buckets.items())
    }

    policy_digest = compute_json_digest(dict(policy))
    digest_material = {
        "documents": {pid: doc.to_dict() for pid, doc in sorted_docs.items()},
        "doc_freq": dict(sorted(doc_freq.items())),
        "avg_field_lengths": {k: round(v, 6) for k, v in sorted(avg_field_lengths.items())},
        "policy_digest": policy_digest,
    }
    index_digest = compute_json_digest(digest_material)

    return IndexSnapshotPayload(
        documents=sorted_docs,
        postings={
            term: {pid: dict(sorted(fmap.items())) for pid, fmap in sorted(pdocs.items())}
            for term, pdocs in sorted(postings.items())
        },
        doc_freq=dict(sorted(doc_freq.items())),
        idf=idf,
        avg_field_lengths=avg_field_lengths,
        drawing_to_parts=drawing_to_parts,
        index_digest=index_digest,
        policy_digest=policy_digest,
        added_part_ids=tuple(sorted(set(added_part_ids))),
        updated_part_ids=tuple(sorted(set(updated_part_ids))),
    )
