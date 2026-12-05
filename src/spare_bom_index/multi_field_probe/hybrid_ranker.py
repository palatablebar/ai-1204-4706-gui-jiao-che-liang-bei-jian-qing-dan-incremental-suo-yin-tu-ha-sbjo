"""BM25F scoring, sparse cosine similarity, scale-invariant RRF/quantile fusion, and stable Softmax."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence, Set

from spare_bom_index.posting_builder.contracts import IndexSnapshotPayload, SparseFeatureVector


def stable_logsumexp(scores: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) without overflow or underflow for arbitrary finite floats."""
    if not scores:
        return float("-inf")
    finite_scores = [float(s) for s in scores if math.isfinite(float(s))]
    if not finite_scores:
        return float("-inf")
    peak = max(finite_scores)
    acc = 0.0
    for val in finite_scores:
        diff = val - peak
        if diff > -745.0:
            acc += math.exp(diff)
    if acc <= 0.0:
        return peak
    return peak + math.log(acc)


def stable_softmax(scores: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute numerically stable Softmax probabilities with zero NaN/Inf on extreme logits."""
    if not scores:
        return []
    temp = float(temperature)
    if temp <= 0.0 or not math.isfinite(temp):
        raise ValueError(f"Softmax temperature must be a finite positive number, got {temperature}")

    scaled = [float(s) / temp for s in scores]
    peak = max(scaled)
    exps: list[float] = []
    for val in scaled:
        diff = val - peak
        if diff <= -745.0:
            exps.append(0.0)
        else:
            exps.append(math.exp(diff))
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        uniform = 1.0 / len(scores)
        return [uniform for _ in scores]
    return [e / denom for e in exps]


def score_bm25f_candidates(
    snapshot: IndexSnapshotPayload,
    query_terms: Sequence[str],
    allowed_part_ids: Set[str],
    bm25f_config: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, list[str]]]:
    """Score active BOM documents with multi-field BM25F."""
    if not query_terms or not allowed_part_ids:
        return {}, {}

    k1 = float(bm25f_config.get("k1", 1.4))
    field_weights: Mapping[str, float] = bm25f_config.get("field_weights", {})
    field_b: Mapping[str, float] = bm25f_config.get("field_b", {})
    avg_lens = snapshot.avg_field_lengths

    unique_terms = sorted({t.lower() for t in query_terms if t.strip()})
    scores: dict[str, float] = {}
    matched: dict[str, set[str]] = {}

    for term in unique_terms:
        posting = snapshot.postings.get(term)
        if not posting:
            continue
        idf = float(snapshot.idf.get(term, 0.0))
        if idf <= 0.0:
            continue
        for part_id, field_tfs in posting.items():
            if part_id not in allowed_part_ids:
                continue
            doc = snapshot.documents.get(part_id)
            if doc is None:
                continue
            pseudo_tf = 0.0
            for fld, tf in field_tfs.items():
                weight = float(field_weights.get(fld, 1.0))
                b_val = float(field_b.get(fld, 0.5))
                avg_len = max(float(avg_lens.get(fld, 1.0)), 1.0)
                doc_len = float(doc.field_lengths.get(fld, 0))
                norm_factor = (1.0 - b_val) + b_val * (doc_len / avg_len)
                if norm_factor <= 0.0:
                    norm_factor = 1.0
                pseudo_tf += weight * (float(tf) / norm_factor)
            if pseudo_tf > 0.0:
                term_score = idf * (pseudo_tf * (k1 + 1.0)) / (pseudo_tf + k1)
                scores[part_id] = scores.get(part_id, 0.0) + term_score
                matched.setdefault(part_id, set()).add(term)

    return scores, {pid: sorted(terms) for pid, terms in matched.items()}


def score_attribute_cosine(
    snapshot: IndexSnapshotPayload,
    query_vector: SparseFeatureVector,
    allowed_part_ids: Set[str],
) -> dict[str, float]:
    """Compute exact cosine similarity between L2-normalized query and document attribute vectors."""
    if not query_vector.weights or not allowed_part_ids:
        return {}

    scores: dict[str, float] = {}
    q_weights = query_vector.weights
    for part_id in sorted(allowed_part_ids):
        doc = snapshot.documents.get(part_id)
        if doc is None or not doc.attribute_vector.weights:
            continue
        d_weights = doc.attribute_vector.weights
        dot = 0.0
        for feat, q_val in q_weights.items():
            d_val = d_weights.get(feat)
            if d_val is not None:
                dot += q_val * d_val
        if dot > 0.0:
            scores[part_id] = min(1.0, max(0.0, dot))
    return scores


def _rank_channel(channel_scores: Mapping[str, float]) -> dict[str, int]:
    """Rank positive-scoring documents in a channel with deterministic tie-breaking by part_id."""
    ordered = sorted(
        ((pid, float(sc)) for pid, sc in channel_scores.items() if float(sc) > 0.0),
        key=lambda item: (-item[1], item[0]),
    )
    return {pid: idx + 1 for idx, (pid, _) in enumerate(ordered)}


def fuse_heterogeneous_scores(
    bm25_scores: Mapping[str, float],
    cosine_scores: Mapping[str, float],
    *,
    method: str = "rrf",
    lexical_weight: float = 0.62,
    attribute_weight: float = 0.38,
    rrf_k: float = 40.0,
) -> list[tuple[str, float]]:
    """Fuse unbounded BM25F and [0,1] cosine scores via scale-invariant RRF or quantile CDF."""
    candidate_ids = sorted(
        {pid for pid, v in bm25_scores.items() if v > 0.0}
        | {pid for pid, v in cosine_scores.items() if v > 0.0}
    )
    if not candidate_ids:
        return []

    lex_ranks = _rank_channel(bm25_scores)
    attr_ranks = _rank_channel(cosine_scores)
    mode = method.strip().lower()
    fused: dict[str, float] = {}

    if mode == "quantile":
        n_lex = len(lex_ranks)
        n_attr = len(attr_ranks)
        for pid in candidate_ids:
            q_lex = ((n_lex - lex_ranks[pid] + 1) / n_lex) if pid in lex_ranks and n_lex > 0 else 0.0
            q_attr = ((n_attr - attr_ranks[pid] + 1) / n_attr) if pid in attr_ranks and n_attr > 0 else 0.0
            fused[pid] = lexical_weight * q_lex + attribute_weight * q_attr
    elif mode == "rrf":
        k_val = max(1.0, float(rrf_k))
        for pid in candidate_ids:
            s_lex = (lexical_weight / (k_val + lex_ranks[pid])) if pid in lex_ranks else 0.0
            s_attr = (attribute_weight / (k_val + attr_ranks[pid])) if pid in attr_ranks else 0.0
            fused[pid] = s_lex + s_attr
    else:
        raise ValueError(f"Unsupported fusion method: {method!r} (expected 'rrf' or 'quantile')")

    return sorted(fused.items(), key=lambda item: (-item[1], item[0]))
