"""Service facade for generation fingerprint verification, cache purge, and recall drift auditing."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from spare_bom_index.core.bom_store import BomStore
from spare_bom_index.drift_verifier.cache_auditor import (
    evaluate_ranking_metrics,
    inspect_cached_entries,
    verify_generation_fingerprint,
)
from spare_bom_index.drift_verifier.contracts import (
    CacheAuditReport,
    DriftAuditReport,
    FingerprintAuditResult,
    QueryEvalCase,
    QueryEvalMetric,
)
from spare_bom_index.multi_field_probe.contracts import HybridQueryRequest
from spare_bom_index.multi_field_probe.service import MultiFieldProbeService


class DriftVerifierService:
    """Verifies active generation digests, auto-purges stale caches, and flags recall degradation."""

    def __init__(
        self,
        store: BomStore,
        policy: Mapping[str, Any],
        probe_service: MultiFieldProbeService | None = None,
    ) -> None:
        self.store = store
        self.policy = dict(policy)
        self.probe_service = probe_service or MultiFieldProbeService(store=store, policy=policy)

    def audit_fingerprint(self) -> FingerprintAuditResult:
        """Verify that lock_state and active generation snapshot digests match recomputed hashes."""
        lock_state = self.store.get_lock_state()
        generation = (
            self.store.get_generation(lock_state.active_generation_id)
            if lock_state.active_generation_id
            else None
        )
        tombstones = [t.canonical_drawing for t in self.store.list_active_tombstones()]
        return verify_generation_fingerprint(lock_state, generation, tombstones)

    def audit_cache(self, auto_purge: bool = True) -> CacheAuditReport:
        """Inspect persisted retrieval cache rows and purge any stale or leaking entries."""
        lock_state = self.store.get_lock_state()
        revoked = {t.canonical_drawing for t in self.store.list_active_tombstones()}
        entries = self.store.list_cached_queries()
        inspections = inspect_cached_entries(entries, lock_state, revoked)

        fresh = sum(1 for i in inspections if i.status == "FRESH")
        leaked = sum(1 for i in inspections if i.status == "ANNULLED_LEAKAGE")
        stale = len(inspections) - fresh

        purged = 0
        if auto_purge and stale > 0:
            purged = self.store.purge_stale_cache(
                lock_state.active_generation_id,
                lock_state.active_digest,
                lock_state.policy_digest,
            )

        return CacheAuditReport(
            total_entries_inspected=len(inspections),
            fresh_entries=fresh,
            stale_entries=stale,
            leaked_entries=leaked,
            purged_entries=purged,
            inspections=tuple(inspections),
        )

    def run_drift_audit(
        self,
        eval_cases: Sequence[QueryEvalCase] = (),
        *,
        baseline_recall_at_k: float | None = None,
        auto_purge_before_eval: bool = False,
    ) -> DriftAuditReport:
        """Run full generation verification: fingerprint + cache freshness + post-change retrieval audit."""
        fp_result = self.audit_fingerprint()
        cache_report = self.audit_cache(auto_purge=auto_purge_before_eval)
        revoked = {t.canonical_drawing for t in self.store.list_active_tombstones()}

        metrics: list[QueryEvalMetric] = []
        recall_values: list[float] = []
        ndcg_values: list[float] = []
        total_leakage = 0

        for case in eval_cases:
            req = HybridQueryRequest(
                query_text=case.query_text,
                attributes=dict(case.attributes),
                top_k=case.top_k,
                use_cache=True,
            )
            resp = self.probe_service.search(req)
            retrieved_ids = [h.part_id for h in resp.hits]
            returned_drawings = {h.canonical_drawing_code for h in resp.hits}
            expected_excl = set(case.expected_excluded_drawings) | revoked
            leaked = tuple(sorted(returned_drawings & expected_excl))
            total_leakage += len(leaked)

            m_status, rec, mrr, ndcg = evaluate_ranking_metrics(
                retrieved_ids,
                case.relevant_part_ids,
                case.top_k,
            )
            if rec is not None:
                recall_values.append(rec)
            if ndcg is not None:
                ndcg_values.append(ndcg)

            metrics.append(
                QueryEvalMetric(
                    query_id=case.query_id,
                    search_status_code=resp.status_code,
                    metric_status=m_status,
                    recall_at_k=rec,
                    mrr=mrr,
                    ndcg_at_k=ndcg,
                    stale_cache_rejected=resp.stale_cache_rejected,
                    excluded_drawings_leaked=leaked,
                    hit_count=len(resp.hits),
                )
            )

        mean_recall = (sum(recall_values) / len(recall_values)) if recall_values else None
        mean_ndcg = (sum(ndcg_values) / len(ndcg_values)) if ndcg_values else None

        thresholds = self.policy.get("drift_thresholds", {})
        max_drop = float(thresholds.get("max_recall_drop", 0.15))
        require_zero_leak = bool(thresholds.get("require_zero_annulled_leakage", True))

        recall_drop: float | None = None
        recall_degraded = False
        if baseline_recall_at_k is not None and mean_recall is not None:
            recall_drop = baseline_recall_at_k - mean_recall
            recall_degraded = recall_drop > max_drop

        overall_passed = (
            fp_result.digest_valid
            and not recall_degraded
            and (total_leakage == 0 if require_zero_leak else True)
        )

        return DriftAuditReport(
            overall_passed=overall_passed,
            fingerprint=fp_result,
            cache_audit=cache_report,
            query_metrics=tuple(metrics),
            mean_recall_at_k=mean_recall,
            mean_ndcg_at_k=mean_ndcg,
            baseline_recall_at_k=baseline_recall_at_k,
            recall_drop=recall_drop,
            recall_degraded=recall_degraded,
            annulled_leakage_count=total_leakage,
        )
