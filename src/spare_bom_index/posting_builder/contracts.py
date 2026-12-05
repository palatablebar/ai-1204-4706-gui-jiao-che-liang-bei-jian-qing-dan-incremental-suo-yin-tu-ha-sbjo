"""Public data contracts for multi-field BM25F postings and sparse attribute vectors."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SparseFeatureVector:
    """L2-normalized sparse feature vector representing structured spare part attributes."""

    weights: dict[str, float]
    raw_norm: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "weights": {k: round(v, 8) for k, v in sorted(self.weights.items())},
            "raw_norm": round(self.raw_norm, 8),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SparseFeatureVector":
        return cls(
            weights={str(k): float(v) for k, v in (data.get("weights") or {}).items()},
            raw_norm=float(data.get("raw_norm", 0.0)),
        )


@dataclass(frozen=True)
class IndexedPartDocument:
    """Serialized spare part document stored inside an immutable BOM index generation."""

    part_id: str
    raw_drawing_no: str
    normalized_drawing_code: str
    canonical_drawing_code: str
    part_name: str
    spec_text: str
    subsystem: str
    vendor_aliases: tuple[str, ...]
    attributes: dict[str, str]
    field_term_freqs: dict[str, dict[str, int]]
    field_lengths: dict[str, int]
    attribute_vector: SparseFeatureVector

    def to_dict(self) -> dict[str, Any]:
        return {
            "part_id": self.part_id,
            "raw_drawing_no": self.raw_drawing_no,
            "normalized_drawing_code": self.normalized_drawing_code,
            "canonical_drawing_code": self.canonical_drawing_code,
            "part_name": self.part_name,
            "spec_text": self.spec_text,
            "subsystem": self.subsystem,
            "vendor_aliases": list(self.vendor_aliases),
            "attributes": dict(sorted(self.attributes.items())),
            "field_term_freqs": {
                fld: dict(sorted(tf_map.items()))
                for fld, tf_map in sorted(self.field_term_freqs.items())
            },
            "field_lengths": dict(sorted(self.field_lengths.items())),
            "attribute_vector": self.attribute_vector.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IndexedPartDocument":
        return cls(
            part_id=str(data["part_id"]),
            raw_drawing_no=str(data["raw_drawing_no"]),
            normalized_drawing_code=str(data["normalized_drawing_code"]),
            canonical_drawing_code=str(data["canonical_drawing_code"]),
            part_name=str(data.get("part_name", "")),
            spec_text=str(data.get("spec_text", "")),
            subsystem=str(data.get("subsystem", "")),
            vendor_aliases=tuple(str(x) for x in data.get("vendor_aliases", [])),
            attributes={str(k): str(v) for k, v in (data.get("attributes") or {}).items()},
            field_term_freqs={
                str(fld): {str(t): int(c) for t, c in tf_map.items()}
                for fld, tf_map in (data.get("field_term_freqs") or {}).items()
            },
            field_lengths={str(k): int(v) for k, v in (data.get("field_lengths") or {}).items()},
            attribute_vector=SparseFeatureVector.from_dict(data.get("attribute_vector") or {}),
        )


@dataclass(frozen=True)
class IndexSnapshotPayload:
    """Complete immutable hybrid index snapshot serialized inside one SQLite generation."""

    documents: dict[str, IndexedPartDocument]
    postings: dict[str, dict[str, dict[str, int]]]
    doc_freq: dict[str, int]
    idf: dict[str, float]
    avg_field_lengths: dict[str, float]
    drawing_to_parts: dict[str, tuple[str, ...]]
    index_digest: str
    policy_digest: str
    added_part_ids: tuple[str, ...] = field(default_factory=tuple)
    updated_part_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "documents": {pid: doc.to_dict() for pid, doc in sorted(self.documents.items())},
            "postings": {
                term: {pid: dict(sorted(fmap.items())) for pid, fmap in sorted(pdocs.items())}
                for term, pdocs in sorted(self.postings.items())
            },
            "doc_freq": dict(sorted(self.doc_freq.items())),
            "idf": {t: round(val, 8) for t, val in sorted(self.idf.items())},
            "avg_field_lengths": {f: round(val, 6) for f, val in sorted(self.avg_field_lengths.items())},
            "drawing_to_parts": {d: list(pids) for d, pids in sorted(self.drawing_to_parts.items())},
            "index_digest": self.index_digest,
            "policy_digest": self.policy_digest,
            "added_part_ids": list(self.added_part_ids),
            "updated_part_ids": list(self.updated_part_ids),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IndexSnapshotPayload":
        return cls(
            documents={
                str(pid): IndexedPartDocument.from_dict(doc)
                for pid, doc in (data.get("documents") or {}).items()
            },
            postings={
                str(term): {
                    str(pid): {str(fld): int(cnt) for fld, cnt in fmap.items()}
                    for pid, fmap in pdocs.items()
                }
                for term, pdocs in (data.get("postings") or {}).items()
            },
            doc_freq={str(k): int(v) for k, v in (data.get("doc_freq") or {}).items()},
            idf={str(k): float(v) for k, v in (data.get("idf") or {}).items()},
            avg_field_lengths={str(k): float(v) for k, v in (data.get("avg_field_lengths") or {}).items()},
            drawing_to_parts={
                str(d): tuple(str(p) for p in pids)
                for d, pids in (data.get("drawing_to_parts") or {}).items()
            },
            index_digest=str(data.get("index_digest", "")),
            policy_digest=str(data.get("policy_digest", "")),
            added_part_ids=tuple(str(x) for x in data.get("added_part_ids", [])),
            updated_part_ids=tuple(str(x) for x in data.get("updated_part_ids", [])),
        )


@dataclass(frozen=True)
class IndexBuildSummary:
    """Compact summary returned after building or incrementally updating a BOM index snapshot."""

    doc_count: int
    vocab_size: int
    drawing_count: int
    added_count: int
    updated_count: int
    index_digest: str
    policy_digest: str
