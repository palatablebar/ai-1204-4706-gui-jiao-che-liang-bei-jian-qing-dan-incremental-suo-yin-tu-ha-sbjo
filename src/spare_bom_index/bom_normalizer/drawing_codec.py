"""Offset-preserving rail drawing normalizer and order-invariant alias equivalence solver."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Sequence

from spare_bom_index.bom_normalizer.contracts import (
    AliasEquivalenceReport,
    NormalizedTextResult,
    TokenSpan,
)

DASH_CHARS = frozenset({"\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212", "\ufe63", "\uff0d"})
OPEN_BRACKETS = {"（": "(", "【": "[", "〔": "[", "［": "[", "｛": "("}
CLOSE_BRACKETS = {"）": ")", "】": "]", "〕": "]", "］": "]", "｝": ")"}
SLASH_CHARS = frozenset({"／", "＼"})

ASCII_CODE_RE = re.compile(r"[A-Za-z0-9]+(?:[-/.][A-Za-z0-9]+)*")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
BRACKET_EXTRACT_RE = re.compile(r"[\(\[]([^\)\]]+)[\)\]]")


def _normalize_single_char(ch: str) -> str:
    """Normalize one character while collapsing dashes, fullwidth forms, and slashes."""
    if ch in DASH_CHARS:
        return "-"
    if ch in OPEN_BRACKETS:
        return OPEN_BRACKETS[ch]
    if ch in CLOSE_BRACKETS:
        return CLOSE_BRACKETS[ch]
    if ch in SLASH_CHARS:
        return "/"
    if ch == "\u3000" or ch.isspace():
        return " "
    return unicodedata.normalize("NFKC", ch)


def normalize_with_offsets(raw_text: str) -> NormalizedTextResult:
    """Normalize mixed CJK/ASCII drawing specs while maintaining exact raw char offsets."""
    norm_chars: list[str] = []
    char_spans: list[tuple[int, int]] = []
    pending_space_start: int | None = None
    pending_space_end: int = 0

    for raw_idx, raw_ch in enumerate(raw_text):
        mapped = _normalize_single_char(raw_ch)
        if not mapped:
            continue
        if mapped.isspace():
            if not norm_chars:
                continue
            if pending_space_start is None:
                pending_space_start = raw_idx
            pending_space_end = raw_idx + 1
            continue

        if pending_space_start is not None:
            norm_chars.append(" ")
            char_spans.append((pending_space_start, pending_space_end))
            pending_space_start = None

        for sub_ch in mapped:
            norm_chars.append(sub_ch)
            char_spans.append((raw_idx, raw_idx + 1))

    normalized = "".join(norm_chars)
    tokens = _tokenize_with_offsets(normalized, char_spans)
    bracket_notes = tuple(m.group(1).strip() for m in BRACKET_EXTRACT_RE.finditer(normalized) if m.group(1).strip())
    core_candidate = BRACKET_EXTRACT_RE.sub(" ", normalized).strip()
    core_match = ASCII_CODE_RE.search(core_candidate)
    drawing_core = core_match.group(0).upper() if core_match else core_candidate.upper()

    return NormalizedTextResult(
        raw_text=raw_text,
        normalized_text=normalized,
        char_spans=tuple(char_spans),
        tokens=tuple(tokens),
        drawing_core=drawing_core,
        bracket_notes=bracket_notes,
    )


def _tokenize_with_offsets(
    normalized: str,
    char_spans: Sequence[tuple[int, int]],
) -> list[TokenSpan]:
    """Extract ASCII codes, hyphenated sub-segments, and CJK unigrams/bigrams with exact offsets."""
    spans: list[TokenSpan] = []

    for match in ASCII_CODE_RE.finditer(normalized):
        start, end = match.start(), match.end()
        raw_start = char_spans[start][0]
        raw_end = char_spans[end - 1][1]
        token_lower = match.group(0).lower()
        spans.append(TokenSpan(token_lower, start, end, raw_start, raw_end, "code"))
        if "-" in token_lower:
            offset = start
            for part in token_lower.split("-"):
                if part:
                    p_end = offset + len(part)
                    spans.append(
                        TokenSpan(
                            part,
                            offset,
                            p_end,
                            char_spans[offset][0],
                            char_spans[p_end - 1][1],
                            "code_part",
                        )
                    )
                offset += len(part) + 1

    for match in CJK_RUN_RE.finditer(normalized):
        run = match.group(0)
        base = match.start()
        for idx, ch in enumerate(run):
            pos = base + idx
            spans.append(
                TokenSpan(
                    ch,
                    pos,
                    pos + 1,
                    char_spans[pos][0],
                    char_spans[pos][1],
                    "cjk_char",
                )
            )
            if idx + 1 < len(run):
                bigram = run[idx : idx + 2]
                spans.append(
                    TokenSpan(
                        bigram,
                        pos,
                        pos + 2,
                        char_spans[pos][0],
                        char_spans[pos + 1][1],
                        "cjk_bigram",
                    )
                )

    spans.sort(key=lambda item: (item.norm_start, item.norm_end, item.token_kind, item.token))
    return spans


def map_normalized_span_to_raw(
    result: NormalizedTextResult,
    norm_start: int,
    norm_end: int,
) -> tuple[int, int, str]:
    """Map a character span [norm_start, norm_end) on normalized_text back to raw_text."""
    if norm_start < 0 or norm_end > len(result.char_spans) or norm_start >= norm_end:
        raise ValueError(
            f"Normalized span [{norm_start}, {norm_end}) out of bounds for length {len(result.char_spans)}"
        )
    raw_start = result.char_spans[norm_start][0]
    raw_end = result.char_spans[norm_end - 1][1]
    return raw_start, raw_end, result.raw_text[raw_start:raw_end]


def canonicalize_code_token(raw_code: str) -> str:
    """Extract and uppercase the canonical drawing code token from a raw drawing or alias string."""
    res = normalize_with_offsets(raw_code)
    return res.drawing_core.strip().upper()


class AliasEquivalenceSolver:
    """Order-invariant Union-Find solver for multi-vendor rail drawing equivalence classes."""

    def __init__(self, prefix_priority: Sequence[str] = ("CRH", "FXD", "CR400", "BJC", "TB")) -> None:
        self.prefix_priority = tuple(p.upper() for p in prefix_priority)
        self._parent: dict[str, str] = {}

    def _ensure(self, code: str) -> str:
        norm = canonicalize_code_token(code)
        if not norm:
            return ""
        if norm not in self._parent:
            self._parent[norm] = norm
        return norm

    def find(self, code: str) -> str:
        norm = self._ensure(code)
        if not norm:
            return ""
        root = norm
        while self._parent[root] != root:
            root = self._parent[root]
        curr = norm
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, left: str, right: str) -> None:
        a = self.find(left)
        b = self.find(right)
        if not a or not b or a == b:
            return
        if self._rank_key(a) <= self._rank_key(b):
            self._parent[b] = a
        else:
            self._parent[a] = b

    def _rank_key(self, code: str) -> tuple[int, int, str]:
        prefix_rank = len(self.prefix_priority)
        for idx, prefix in enumerate(self.prefix_priority):
            if code.startswith(prefix):
                prefix_rank = idx
                break
        return (prefix_rank, len(code), code)

    def build_report(self, pairs: Iterable[tuple[str, str]], standalone_codes: Iterable[str] = ()) -> AliasEquivalenceReport:
        """Merge alias pairs deterministically regardless of pair order or pair orientation."""
        for code in standalone_codes:
            self._ensure(code)
        for left, right in pairs:
            self.union(left, right)

        buckets: dict[str, list[str]] = {}
        for code in sorted(self._parent):
            root = self.find(code)
            buckets.setdefault(root, []).append(code)

        alias_to_canonical: dict[str, str] = {}
        canonical_groups: dict[str, tuple[str, ...]] = {}
        for members in buckets.values():
            members_sorted = sorted(set(members))
            canonical = min(members_sorted, key=self._rank_key)
            canonical_groups[canonical] = tuple(members_sorted)
            for member in members_sorted:
                alias_to_canonical[member] = canonical

        return AliasEquivalenceReport(
            alias_to_canonical=dict(sorted(alias_to_canonical.items())),
            canonical_groups=dict(sorted(canonical_groups.items())),
            total_codes=len(alias_to_canonical),
            group_count=len(canonical_groups),
        )
