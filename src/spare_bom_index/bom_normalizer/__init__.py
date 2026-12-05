"""M1 bom_normalizer: offset-preserving drawing text normalization and alias equivalence merging."""

from spare_bom_index.bom_normalizer.contracts import (
    AliasEquivalenceReport,
    NormalizedBomPart,
    NormalizedTextResult,
    RawBomPartInput,
    TokenSpan,
)
from spare_bom_index.bom_normalizer.service import BomNormalizerService

__all__ = [
    "AliasEquivalenceReport",
    "BomNormalizerService",
    "NormalizedBomPart",
    "NormalizedTextResult",
    "RawBomPartInput",
    "TokenSpan",
]
