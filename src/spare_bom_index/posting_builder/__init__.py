"""M2 posting_builder: incremental multi-field BM25F posting builder and sparse attribute encoder."""

from spare_bom_index.posting_builder.contracts import (
    IndexBuildSummary,
    IndexSnapshotPayload,
    IndexedPartDocument,
    SparseFeatureVector,
)
from spare_bom_index.posting_builder.service import PostingBuilderService

__all__ = [
    "IndexBuildSummary",
    "IndexSnapshotPayload",
    "IndexedPartDocument",
    "PostingBuilderService",
    "SparseFeatureVector",
]
