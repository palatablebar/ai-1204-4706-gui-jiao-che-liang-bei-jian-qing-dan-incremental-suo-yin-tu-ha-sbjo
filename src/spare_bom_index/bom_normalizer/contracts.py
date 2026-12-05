"""Public data contracts for BOM text normalization and legacy drawing alias merging."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TokenSpan:
    """One normalized token with both normalized-text and exact raw-text character offsets."""

    token: str
    norm_start: int
    norm_end: int
    raw_start: int
    raw_end: int
    token_kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "norm_start": self.norm_start,
            "norm_end": self.norm_end,
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "token_kind": self.token_kind,
        }


@dataclass(frozen=True)
class NormalizedTextResult:
    """Result of offset-preserving normalization for a mixed CJK/ASCII rail specification string."""

    raw_text: str
    normalized_text: str
    char_spans: tuple[tuple[int, int], ...]
    tokens: tuple[TokenSpan, ...]
    drawing_core: str
    bracket_notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_text": self.raw_text,
            "normalized_text": self.normalized_text,
            "drawing_core": self.drawing_core,
            "bracket_notes": list(self.bracket_notes),
            "tokens": [t.to_dict() for t in self.tokens],
        }


@dataclass(frozen=True)
class RawBomPartInput:
    """Raw rail rolling-stock spare part record ingested from depot BOM changesets."""

    part_id: str
    drawing_no: str
    part_name: str
    spec_text: str
    subsystem: str
    vendor_aliases: tuple[str, ...] = field(default_factory=tuple)
    attributes: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RawBomPartInput":
        return cls(
            part_id=str(raw["part_id"]).strip(),
            drawing_no=str(raw["drawing_no"]),
            part_name=str(raw.get("part_name", "")),
            spec_text=str(raw.get("spec_text", "")),
            subsystem=str(raw.get("subsystem", "")),
            vendor_aliases=tuple(str(a) for a in raw.get("vendor_aliases", [])),
            attributes={str(k): str(v) for k, v in (raw.get("attributes") or {}).items()},
        )


@dataclass(frozen=True)
class AliasEquivalenceReport:
    """Order-invariant Union-Find equivalence class table mapping legacy codes to canonical codes."""

    alias_to_canonical: dict[str, str]
    canonical_groups: dict[str, tuple[str, ...]]
    total_codes: int
    group_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias_to_canonical": dict(sorted(self.alias_to_canonical.items())),
            "canonical_groups": {k: list(v) for k, v in sorted(self.canonical_groups.items())},
            "total_codes": self.total_codes,
            "group_count": self.group_count,
        }


@dataclass(frozen=True)
class NormalizedBomPart:
    """Normalized spare part record with canonical drawing number and offset-tracked tokens."""

    part_id: str
    raw_drawing_no: str
    normalized_drawing_code: str
    canonical_drawing_code: str
    drawing_result: NormalizedTextResult
    part_name_result: NormalizedTextResult
    spec_result: NormalizedTextResult
    subsystem_result: NormalizedTextResult
    vendor_aliases: tuple[str, ...]
    attributes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "part_id": self.part_id,
            "raw_drawing_no": self.raw_drawing_no,
            "normalized_drawing_code": self.normalized_drawing_code,
            "canonical_drawing_code": self.canonical_drawing_code,
            "drawing_notes": list(self.drawing_result.bracket_notes),
            "part_name": self.part_name_result.normalized_text,
            "spec_text": self.spec_result.normalized_text,
            "subsystem": self.subsystem_result.normalized_text,
            "vendor_aliases": list(self.vendor_aliases),
            "attributes": dict(sorted(self.attributes.items())),
        }
