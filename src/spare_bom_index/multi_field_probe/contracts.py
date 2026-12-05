"""Public data contracts for hybrid spare BOM retrieval requests and ranked hit payloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class HybridQueryRequest:
    """Query specification combining free-text drawing/spec terms with structured attributes."""

    query_text: str
    attributes: dict[str, str] = field(default_factory=dict)
    top_k: int = 10
    fusion_method: str = "rrf"
    use_cache: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HybridQueryRequest":
        return cls(
            query_text=str(raw.get("query_text", "")),
            attributes={str(k): str(v) for k, v in (raw.get("attributes") or {}).items()},
            top_k=max(1, int(raw.get("top_k", 10))),
            fusion_method=str(raw.get("fusion_method", "rrf")).strip().lower(),
            use_cache=bool(raw.get("use_cache", True)),
        )


@dataclass(frozen=True)
class SearchHitItem:
    """One ranked spare part hit with multi-channel scores and calibrated posterior probability."""

    rank: int
    part_id: str
    canonical_drawing_code: str
    raw_drawing_no: str
    part_name: str
    subsystem: str
    bm25f_score: float
    attribute_cosine: float
    fused_score: float
    posterior_prob: float
    matched_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "part_id": self.part_id,
            "canonical_drawing_code": self.canonical_drawing_code,
            "raw_drawing_no": self.raw_drawing_no,
            "part_name": self.part_name,
            "subsystem": self.subsystem,
            "bm25f_score": round(self.bm25f_score, 6),
            "attribute_cosine": round(self.attribute_cosine, 6),
            "fused_score": round(self.fused_score, 6),
            "posterior_prob": round(self.posterior_prob, 8),
            "matched_terms": list(self.matched_terms),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SearchHitItem":
        return cls(
            rank=int(data["rank"]),
            part_id=str(data["part_id"]),
            canonical_drawing_code=str(data["canonical_drawing_code"]),
            raw_drawing_no=str(data["raw_drawing_no"]),
            part_name=str(data["part_name"]),
            subsystem=str(data["subsystem"]),
            bm25f_score=float(data["bm25f_score"]),
            attribute_cosine=float(data["attribute_cosine"]),
            fused_score=float(data["fused_score"]),
            posterior_prob=float(data["posterior_prob"]),
            matched_terms=tuple(str(t) for t in data.get("matched_terms", [])),
        )


@dataclass(frozen=True)
class HybridSearchResponse:
    """Complete generation-bound search response with explicit empty-hit and cache status."""

    status_code: str
    generation_id: str | None
    lock_version: int
    active_digest: str
    fusion_method: str
    query_fingerprint: str
    normalized_query: str
    total_active_docs: int
    excluded_annulled_count: int
    candidate_count: int
    posterior_sum: float
    cache_status: str
    stale_cache_rejected: bool
    hits: tuple[SearchHitItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "generation_id": self.generation_id,
            "lock_version": self.lock_version,
            "active_digest": self.active_digest,
            "fusion_method": self.fusion_method,
            "query_fingerprint": self.query_fingerprint,
            "normalized_query": self.normalized_query,
            "total_active_docs": self.total_active_docs,
            "excluded_annulled_count": self.excluded_annulled_count,
            "candidate_count": self.candidate_count,
            "posterior_sum": round(self.posterior_sum, 8),
            "cache_status": self.cache_status,
            "stale_cache_rejected": self.stale_cache_rejected,
            "hits": [h.to_dict() for h in self.hits],
        }

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        cache_status: str,
        stale_cache_rejected: bool,
    ) -> "HybridSearchResponse":
        return cls(
            status_code=str(data["status_code"]),
            generation_id=data.get("generation_id"),
            lock_version=int(data["lock_version"]),
            active_digest=str(data["active_digest"]),
            fusion_method=str(data["fusion_method"]),
            query_fingerprint=str(data["query_fingerprint"]),
            normalized_query=str(data["normalized_query"]),
            total_active_docs=int(data["total_active_docs"]),
            excluded_annulled_count=int(data["excluded_annulled_count"]),
            candidate_count=int(data["candidate_count"]),
            posterior_sum=float(data["posterior_sum"]),
            cache_status=cache_status,
            stale_cache_rejected=stale_cache_rejected,
            hits=tuple(SearchHitItem.from_dict(h) for h in data.get("hits", [])),
        )
