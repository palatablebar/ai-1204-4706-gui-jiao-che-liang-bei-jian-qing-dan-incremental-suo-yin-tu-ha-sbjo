"""Public data contracts for generation fingerprint verification, cache audit, and recall drift."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QueryEvalCase:
    """One offline or post-annulment verification query with expected exclusions and relevance."""

    query_id: str
    query_text: str
    attributes: dict[str, str] = field(default_factory=dict)
    relevant_part_ids: tuple[str, ...] = field(default_factory=tuple)
    expected_excluded_drawings: tuple[str, ...] = field(default_factory=tuple)
    top_k: int = 10

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "QueryEvalCase":
        return cls(
            query_id=str(raw.get("query_id", "Q-EVAL")),
            query_text=str(raw.get("query_text", "")),
            attributes={str(k): str(v) for k, v in (raw.get("attributes") or {}).items()},
            relevant_part_ids=tuple(str(p) for p in raw.get("relevant_part_ids", [])),
            expected_excluded_drawings=tuple(str(d).upper() for d in raw.get("expected_excluded_drawings", [])),
            top_k=max(1, int(raw.get("top_k", 10))),
        )


@dataclass(frozen=True)
class FingerprintAuditResult:
    """Integrity audit comparing stored generation payloads and active tombstones against lock_state."""

    generation_id: str | None
    lock_version: int
    recorded_active_digest: str
    recomputed_active_digest: str
    recorded_index_digest: str
    recomputed_index_digest: str
    active_tombstone_count: int
    digest_valid: bool
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "lock_version": self.lock_version,
            "recorded_active_digest": self.recorded_active_digest,
            "recomputed_active_digest": self.recomputed_active_digest,
            "recorded_index_digest": self.recorded_index_digest,
            "recomputed_index_digest": self.recomputed_index_digest,
            "active_tombstone_count": self.active_tombstone_count,
            "digest_valid": self.digest_valid,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class CacheEntryInspection:
    """Freshness classification for one persisted retrieval cache entry."""

    query_fingerprint: str
    cached_generation_id: str
    cached_active_digest: str
    status: str
    leaked_annulled_drawings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_fingerprint": self.query_fingerprint,
            "cached_generation_id": self.cached_generation_id,
            "cached_active_digest": self.cached_active_digest,
            "status": self.status,
            "leaked_annulled_drawings": list(self.leaked_annulled_drawings),
        }


@dataclass(frozen=True)
class CacheAuditReport:
    """Summary of stale cache detection and purge actions after annulment or generation switch."""

    total_entries_inspected: int
    fresh_entries: int
    stale_entries: int
    leaked_entries: int
    purged_entries: int
    inspections: tuple[CacheEntryInspection, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_entries_inspected": self.total_entries_inspected,
            "fresh_entries": self.fresh_entries,
            "stale_entries": self.stale_entries,
            "leaked_entries": self.leaked_entries,
            "purged_entries": self.purged_entries,
            "inspections": [item.to_dict() for item in self.inspections],
        }


@dataclass(frozen=True)
class QueryEvalMetric:
    """Safe per-query IR evaluation metrics with explicit empty-relevant-set handling."""

    query_id: str
    search_status_code: str
    metric_status: str
    recall_at_k: float | None
    mrr: float | None
    ndcg_at_k: float | None
    stale_cache_rejected: bool
    excluded_drawings_leaked: tuple[str, ...]
    hit_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "search_status_code": self.search_status_code,
            "metric_status": self.metric_status,
            "recall_at_k": None if self.recall_at_k is None else round(self.recall_at_k, 6),
            "mrr": None if self.mrr is None else round(self.mrr, 6),
            "ndcg_at_k": None if self.ndcg_at_k is None else round(self.ndcg_at_k, 6),
            "stale_cache_rejected": self.stale_cache_rejected,
            "excluded_drawings_leaked": list(self.excluded_drawings_leaked),
            "hit_count": self.hit_count,
        }


@dataclass(frozen=True)
class DriftAuditReport:
    """End-to-end generation drift audit combining fingerprint, cache freshness, and recall checks."""

    overall_passed: bool
    fingerprint: FingerprintAuditResult
    cache_audit: CacheAuditReport
    query_metrics: tuple[QueryEvalMetric, ...]
    mean_recall_at_k: float | None
    mean_ndcg_at_k: float | None
    baseline_recall_at_k: float | None
    recall_drop: float | None
    recall_degraded: bool
    annulled_leakage_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_passed": self.overall_passed,
            "fingerprint": self.fingerprint.to_dict(),
            "cache_audit": self.cache_audit.to_dict(),
            "query_metrics": [m.to_dict() for m in self.query_metrics],
            "mean_recall_at_k": None if self.mean_recall_at_k is None else round(self.mean_recall_at_k, 6),
            "mean_ndcg_at_k": None if self.mean_ndcg_at_k is None else round(self.mean_ndcg_at_k, 6),
            "baseline_recall_at_k": None if self.baseline_recall_at_k is None else round(self.baseline_recall_at_k, 6),
            "recall_drop": None if self.recall_drop is None else round(self.recall_drop, 6),
            "recall_degraded": self.recall_degraded,
            "annulled_leakage_count": self.annulled_leakage_count,
        }
