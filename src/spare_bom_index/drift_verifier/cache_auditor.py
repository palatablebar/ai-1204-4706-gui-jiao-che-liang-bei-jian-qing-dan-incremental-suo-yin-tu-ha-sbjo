"""Generation digest verifier, stale cache inspector, and zero-division-safe IR metric evaluator."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence, Set

from spare_bom_index.core.bom_store import ActiveLockState, GenerationRecord, compute_json_digest
from spare_bom_index.drift_verifier.contracts import (
    CacheEntryInspection,
    FingerprintAuditResult,
)


def verify_generation_fingerprint(
    lock_state: ActiveLockState,
    generation: GenerationRecord | None,
    active_tombstone_drawings: Sequence[str],
) -> FingerprintAuditResult:
    """Recompute stored payload and effective active digests to verify zero tamper or split-brain."""
    tombstones_sorted = sorted(set(active_tombstone_drawings))
    if not lock_state.active_generation_id or generation is None:
        return FingerprintAuditResult(
            generation_id=lock_state.active_generation_id,
            lock_version=lock_state.lock_version,
            recorded_active_digest=lock_state.active_digest,
            recomputed_active_digest="",
            recorded_index_digest="",
            recomputed_index_digest="",
            active_tombstone_count=len(tombstones_sorted),
            digest_valid=False,
            status_code="NO_ACTIVE_GENERATION",
        )

    payload = generation.payload
    digest_material = {
        "documents": payload.get("documents", {}),
        "doc_freq": payload.get("doc_freq", {}),
        "avg_field_lengths": payload.get("avg_field_lengths", {}),
        "policy_digest": generation.policy_digest,
    }
    recomputed_index_digest = compute_json_digest(digest_material)
    recomputed_active_digest = compute_json_digest(
        {
            "generation_id": generation.generation_id,
            "index_digest": generation.index_digest,
            "policy_digest": generation.policy_digest,
            "tombstones": tombstones_sorted,
        }
    )

    index_ok = recomputed_index_digest == generation.index_digest
    active_ok = recomputed_active_digest == lock_state.active_digest
    valid = index_ok and active_ok
    if valid:
        status = "VERIFIED"
    elif not index_ok:
        status = "INDEX_PAYLOAD_MISMATCH"
    else:
        status = "ACTIVE_DIGEST_DRIFT"

    return FingerprintAuditResult(
        generation_id=generation.generation_id,
        lock_version=lock_state.lock_version,
        recorded_active_digest=lock_state.active_digest,
        recomputed_active_digest=recomputed_active_digest,
        recorded_index_digest=generation.index_digest,
        recomputed_index_digest=recomputed_index_digest,
        active_tombstone_count=len(tombstones_sorted),
        digest_valid=valid,
        status_code=status,
    )


def inspect_cached_entries(
    cached_entries: Sequence[Mapping[str, Any]],
    lock_state: ActiveLockState,
    revoked_drawings: Set[str],
) -> list[CacheEntryInspection]:
    """Classify each persisted retrieval cache row for staleness or annulled drawing leakage."""
    inspections: list[CacheEntryInspection] = []
    for entry in cached_entries:
        c_gen = str(entry.get("generation_id", ""))
        c_digest = str(entry.get("active_digest", ""))
        c_policy = str(entry.get("policy_digest", ""))
        response = entry.get("response") or {}
        leaked = sorted(
            {
                str(hit.get("canonical_drawing_code", "")).upper()
                for hit in response.get("hits", [])
                if str(hit.get("canonical_drawing_code", "")).upper() in revoked_drawings
            }
        )
        if leaked:
            status = "ANNULLED_LEAKAGE"
        elif c_gen != (lock_state.active_generation_id or ""):
            status = "STALE_GENERATION"
        elif c_digest != lock_state.active_digest or c_policy != lock_state.policy_digest:
            status = "STALE_DIGEST"
        else:
            status = "FRESH"

        inspections.append(
            CacheEntryInspection(
                query_fingerprint=str(entry.get("query_fingerprint", "")),
                cached_generation_id=c_gen,
                cached_active_digest=c_digest,
                status=status,
                leaked_annulled_drawings=tuple(leaked),
            )
        )
    return inspections


def evaluate_ranking_metrics(
    retrieved_part_ids: Sequence[str],
    relevant_part_ids: Sequence[str],
    k: int,
) -> tuple[str, float | None, float | None, float | None]:
    """Compute Recall@K, MRR, and NDCG@K safely without 0/0 crashes on empty relevant sets."""
    relevant_set = {pid for pid in relevant_part_ids if pid}
    if not relevant_set:
        return "EMPTY_RELEVANT_SET", None, None, None

    top_k = list(retrieved_part_ids[: max(1, int(k))])
    if not top_k:
        return "EMPTY_RETRIEVED_SET", 0.0, 0.0, 0.0

    hit_count = 0
    mrr = 0.0
    dcg = 0.0
    for rank, pid in enumerate(top_k, start=1):
        if pid in relevant_set:
            hit_count += 1
            if mrr == 0.0:
                mrr = 1.0 / rank
            dcg += 1.0 / math.log2(rank + 1.0)

    recall = hit_count / len(relevant_set)
    ideal_hits = min(len(relevant_set), len(top_k))
    idcg = sum(1.0 / math.log2(rank + 1.0) for rank in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    return "OK", recall, mrr, ndcg
