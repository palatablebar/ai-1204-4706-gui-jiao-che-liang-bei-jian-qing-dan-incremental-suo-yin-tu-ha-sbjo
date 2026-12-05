"""Service facade for active-generation hybrid spare BOM search and stale-cache rejection."""

from __future__ import annotations

from typing import Any, Mapping

from spare_bom_index.bom_normalizer.service import BomNormalizerService
from spare_bom_index.core.bom_store import BomStore, compute_json_digest
from spare_bom_index.multi_field_probe.contracts import (
    HybridQueryRequest,
    HybridSearchResponse,
    SearchHitItem,
)
from spare_bom_index.multi_field_probe.hybrid_ranker import (
    fuse_heterogeneous_scores,
    score_attribute_cosine,
    score_bm25f_candidates,
    stable_logsumexp,
    stable_softmax,
)
from spare_bom_index.posting_builder.contracts import IndexSnapshotPayload
from spare_bom_index.posting_builder.service import PostingBuilderService


class MultiFieldProbeService:
    """Executes generation-bound hybrid retrieval with tombstone filtering and cache verification."""

    def __init__(
        self,
        store: BomStore,
        policy: Mapping[str, Any],
        normalizer: BomNormalizerService | None = None,
        posting_builder: PostingBuilderService | None = None,
    ) -> None:
        self.store = store
        self.policy = dict(policy)
        self.normalizer = normalizer or BomNormalizerService(
            store=store,
            prefix_priority=self.policy.get("canonical_prefix_priority", ("CRH", "FXD", "CR400", "BJC", "TB")),
        )
        self.posting_builder = posting_builder or PostingBuilderService(self.policy, normalizer=self.normalizer)

    def calibrate_logits(self, scores: list[float], temperature: float = 1.0) -> tuple[float, list[float]]:
        """Expose numerically stable LogSumExp and Softmax probability calibration."""
        return stable_logsumexp(scores), stable_softmax(scores, temperature=temperature)

    def fuse_channels(
        self,
        bm25_scores: Mapping[str, float],
        cosine_scores: Mapping[str, float],
        *,
        method: str = "rrf",
    ) -> list[tuple[str, float]]:
        """Fuse pre-computed lexical and attribute channel scores via scale-invariant fusion."""
        fusion_cfg = self.policy.get("fusion", {})
        return fuse_heterogeneous_scores(
            bm25_scores,
            cosine_scores,
            method=method,
            lexical_weight=float(fusion_cfg.get("lexical_weight", 0.62)),
            attribute_weight=float(fusion_cfg.get("attribute_weight", 0.38)),
            rrf_k=float(fusion_cfg.get("rrf_k", 40.0)),
        )

    def compute_query_fingerprint(self, request: HybridQueryRequest, normalized_query: str) -> str:
        """Compute deterministic cache key for a normalized query and structured attributes."""
        return compute_json_digest(
            {
                "normalized_query": normalized_query,
                "attributes": {k.strip().lower(): v.strip().upper() for k, v in sorted(request.attributes.items())},
                "top_k": request.top_k,
                "fusion_method": request.fusion_method,
            }
        )

    def search(self, request: HybridQueryRequest) -> HybridSearchResponse:
        """Search the active BOM generation, auto-rejecting stale caches after annulment or switch."""
        lock_state = self.store.get_lock_state()
        norm_res = self.normalizer.normalize_text(request.query_text)
        query_fp = self.compute_query_fingerprint(request, norm_res.normalized_text)

        if not lock_state.active_generation_id:
            return HybridSearchResponse(
                status_code="NO_ACTIVE_GENERATION",
                generation_id=None,
                lock_version=lock_state.lock_version,
                active_digest=lock_state.active_digest,
                fusion_method=request.fusion_method,
                query_fingerprint=query_fp,
                normalized_query=norm_res.normalized_text,
                total_active_docs=0,
                excluded_annulled_count=0,
                candidate_count=0,
                posterior_sum=0.0,
                cache_status="BYPASS",
                stale_cache_rejected=False,
                hits=(),
            )

        stale_rejected = False
        if request.use_cache:
            cached = self.store.get_cached_query(query_fp)
            if cached is not None:
                is_fresh = (
                    cached["generation_id"] == lock_state.active_generation_id
                    and cached["active_digest"] == lock_state.active_digest
                    and cached["policy_digest"] == lock_state.policy_digest
                )
                if is_fresh:
                    self.store.increment_cache_hit(query_fp)
                    return HybridSearchResponse.from_dict(
                        cached["response"],
                        cache_status="HIT",
                        stale_cache_rejected=False,
                    )
                stale_rejected = True

        gen_record = self.store.get_generation(lock_state.active_generation_id)
        if gen_record is None:
            return HybridSearchResponse(
                status_code="NO_ACTIVE_GENERATION",
                generation_id=lock_state.active_generation_id,
                lock_version=lock_state.lock_version,
                active_digest=lock_state.active_digest,
                fusion_method=request.fusion_method,
                query_fingerprint=query_fp,
                normalized_query=norm_res.normalized_text,
                total_active_docs=0,
                excluded_annulled_count=0,
                candidate_count=0,
                posterior_sum=0.0,
                cache_status="STALE_RECOMPUTED" if stale_rejected else "MISS",
                stale_cache_rejected=stale_rejected,
                hits=(),
            )

        snapshot = IndexSnapshotPayload.from_dict(gen_record.payload)
        revoked_drawings = {t.canonical_drawing for t in self.store.list_active_tombstones()}
        allowed_part_ids: set[str] = set()
        excluded_annulled = 0
        for pid, doc in snapshot.documents.items():
            if doc.canonical_drawing_code in revoked_drawings:
                excluded_annulled += 1
            else:
                allowed_part_ids.add(pid)

        if not allowed_part_ids:
            response = HybridSearchResponse(
                status_code="EMPTY_HIT_ALL_ANNULLED" if excluded_annulled > 0 else "EMPTY_HIT_NO_DOCS",
                generation_id=lock_state.active_generation_id,
                lock_version=lock_state.lock_version,
                active_digest=lock_state.active_digest,
                fusion_method=request.fusion_method,
                query_fingerprint=query_fp,
                normalized_query=norm_res.normalized_text,
                total_active_docs=0,
                excluded_annulled_count=excluded_annulled,
                candidate_count=0,
                posterior_sum=0.0,
                cache_status="STALE_RECOMPUTED" if stale_rejected else "MISS",
                stale_cache_rejected=stale_rejected,
                hits=(),
            )
            if request.use_cache:
                self.store.put_cached_query(
                    query_fingerprint=query_fp,
                    generation_id=lock_state.active_generation_id,
                    active_digest=lock_state.active_digest,
                    policy_digest=lock_state.policy_digest,
                    response=response.to_dict(),
                )
            return response

        alias_map = self.store.get_alias_map()
        query_terms = [t.token for t in norm_res.tokens]
        if norm_res.drawing_core:
            canon_query = self.normalizer.resolve_drawing_code(norm_res.drawing_core, alias_map=alias_map)
            if canon_query:
                query_terms.append(canon_query.lower())
                for seg in canon_query.lower().split("-"):
                    if seg:
                        query_terms.append(seg)
        else:
            canon_query = ""

        bm25_scores, matched_terms = score_bm25f_candidates(
            snapshot,
            query_terms,
            allowed_part_ids,
            self.policy.get("bm25f", {}),
        )
        query_vec = self.posting_builder.encode_query_attributes(
            request.attributes,
            canonical_drawing_code=canon_query,
        )
        cosine_scores = score_attribute_cosine(snapshot, query_vec, allowed_part_ids)

        fusion_cfg = self.policy.get("fusion", {})
        ranked = fuse_heterogeneous_scores(
            bm25_scores,
            cosine_scores,
            method=request.fusion_method or str(fusion_cfg.get("method", "rrf")),
            lexical_weight=float(fusion_cfg.get("lexical_weight", 0.62)),
            attribute_weight=float(fusion_cfg.get("attribute_weight", 0.38)),
            rrf_k=float(fusion_cfg.get("rrf_k", 40.0)),
        )

        if not ranked:
            response = HybridSearchResponse(
                status_code="EMPTY_HIT_NO_MATCH",
                generation_id=lock_state.active_generation_id,
                lock_version=lock_state.lock_version,
                active_digest=lock_state.active_digest,
                fusion_method=request.fusion_method,
                query_fingerprint=query_fp,
                normalized_query=norm_res.normalized_text,
                total_active_docs=len(allowed_part_ids),
                excluded_annulled_count=excluded_annulled,
                candidate_count=0,
                posterior_sum=0.0,
                cache_status="STALE_RECOMPUTED" if stale_rejected else "MISS",
                stale_cache_rejected=stale_rejected,
                hits=(),
            )
            if request.use_cache:
                self.store.put_cached_query(
                    query_fingerprint=query_fp,
                    generation_id=lock_state.active_generation_id,
                    active_digest=lock_state.active_digest,
                    policy_digest=lock_state.policy_digest,
                    response=response.to_dict(),
                )
            return response

        top_pairs = ranked[: request.top_k]
        softmax_temp = float(fusion_cfg.get("softmax_temperature", 1.0))
        probs = stable_softmax([score for _, score in top_pairs], temperature=softmax_temp)

        hit_items: list[SearchHitItem] = []
        for idx, ((part_id, fused_score), prob) in enumerate(zip(top_pairs, probs), start=1):
            doc = snapshot.documents[part_id]
            hit_items.append(
                SearchHitItem(
                    rank=idx,
                    part_id=part_id,
                    canonical_drawing_code=doc.canonical_drawing_code,
                    raw_drawing_no=doc.raw_drawing_no,
                    part_name=doc.part_name,
                    subsystem=doc.subsystem,
                    bm25f_score=bm25_scores.get(part_id, 0.0),
                    attribute_cosine=cosine_scores.get(part_id, 0.0),
                    fused_score=fused_score,
                    posterior_prob=prob,
                    matched_terms=tuple(matched_terms.get(part_id, ())),
                )
            )

        response = HybridSearchResponse(
            status_code="OK",
            generation_id=lock_state.active_generation_id,
            lock_version=lock_state.lock_version,
            active_digest=lock_state.active_digest,
            fusion_method=request.fusion_method,
            query_fingerprint=query_fp,
            normalized_query=norm_res.normalized_text,
            total_active_docs=len(allowed_part_ids),
            excluded_annulled_count=excluded_annulled,
            candidate_count=len(ranked),
            posterior_sum=sum(probs),
            cache_status="STALE_RECOMPUTED" if stale_rejected else "MISS",
            stale_cache_rejected=stale_rejected,
            hits=tuple(hit_items),
        )
        if request.use_cache:
            self.store.put_cached_query(
                query_fingerprint=query_fp,
                generation_id=lock_state.active_generation_id,
                active_digest=lock_state.active_digest,
                policy_digest=lock_state.policy_digest,
                response=response.to_dict(),
            )
        return response
