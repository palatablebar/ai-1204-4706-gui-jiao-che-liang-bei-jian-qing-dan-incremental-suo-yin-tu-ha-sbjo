"""M5 multi_field_probe: active-generation hybrid BM25F + attribute cosine search with RRF/quantile fusion."""

from spare_bom_index.multi_field_probe.contracts import (
    HybridQueryRequest,
    HybridSearchResponse,
    SearchHitItem,
)
from spare_bom_index.multi_field_probe.service import MultiFieldProbeService

__all__ = [
    "HybridQueryRequest",
    "HybridSearchResponse",
    "MultiFieldProbeService",
    "SearchHitItem",
]
