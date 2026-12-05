"""Impact scanner and safe rollback target selector for revoked rail spare drawing numbers."""

from __future__ import annotations

from typing import Any, Mapping, Sequence, Set

from spare_bom_index.core.bom_store import GenerationRecord
from spare_bom_index.drawing_annulment.contracts import AffectedPartImpact, SafeRollbackPlan


def scan_affected_parts(
    generation_payload: Mapping[str, Any],
    revoked_drawings: Set[str],
    substitution_edges: Sequence[Mapping[str, str]],
) -> tuple[list[AffectedPartImpact], dict[str, list[str]], int]:
    """Identify all parts referencing revoked drawings and check for non-revoked replacements."""
    documents: Mapping[str, Any] = generation_payload.get("documents", {})
    sub_map: dict[str, list[str]] = {}
    for edge in substitution_edges:
        src = str(edge.get("source_drawing", "")).strip().upper()
        dst = str(edge.get("replacement_drawing", "")).strip().upper()
        if src and dst:
            sub_map.setdefault(src, []).append(dst)
    for k in sub_map:
        sub_map[k].sort()

    def _find_viable_replacement(start: str) -> str | None:
        curr = start
        visited = {curr}
        while curr in sub_map:
            candidates = sub_map[curr]
            nxt = next((c for c in candidates if c not in visited), None)
            if nxt is None:
                return None
            visited.add(nxt)
            if nxt not in revoked_drawings:
                return nxt
            curr = nxt
        return None

    impacts: list[AffectedPartImpact] = []
    by_drawing: dict[str, list[str]] = {d: [] for d in sorted(revoked_drawings)}
    surviving = 0

    for part_id, doc in sorted(documents.items()):
        canon = str(doc.get("canonical_drawing_code", "")).strip().upper()
        aliases = {str(a).strip().upper() for a in doc.get("vendor_aliases", [])}
        matched_code = None
        if canon in revoked_drawings:
            matched_code = canon
        else:
            overlap = sorted(aliases & revoked_drawings)
            if overlap:
                matched_code = overlap[0]

        if matched_code is not None:
            replacement = _find_viable_replacement(canon)
            impacts.append(
                AffectedPartImpact(
                    part_id=part_id,
                    canonical_drawing=canon,
                    part_name=str(doc.get("part_name", "")),
                    subsystem=str(doc.get("subsystem", "")),
                    viable_replacement_drawing=replacement,
                )
            )
            by_drawing.setdefault(matched_code, []).append(part_id)
        else:
            surviving += 1

    return impacts, by_drawing, surviving


def compute_safe_rollback_plan(
    generations: Sequence[GenerationRecord],
    current_generation_id: str | None,
    all_revoked_drawings: Set[str],
) -> SafeRollbackPlan:
    """Rank historical generations to choose the cleanest rollback target with minimal revoked exposure."""
    if not generations or not current_generation_id:
        return SafeRollbackPlan(
            current_generation_id=current_generation_id,
            recommended_generation_id=None,
            candidate_evaluated=0,
            surviving_parts_in_current=0,
            surviving_parts_in_target=0,
            eliminated_revoked_parts=0,
            rationale="无可用历史世代记录。",
        )

    by_id = {g.generation_id: g for g in generations}
    current = by_id.get(current_generation_id)
    if current is None:
        return SafeRollbackPlan(
            current_generation_id=current_generation_id,
            recommended_generation_id=None,
            candidate_evaluated=0,
            surviving_parts_in_current=0,
            surviving_parts_in_target=0,
            eliminated_revoked_parts=0,
            rationale="当前激活世代元数据缺失。",
        )

    def _stats(gen: GenerationRecord) -> tuple[int, int]:
        docs = gen.payload.get("documents", {})
        revoked_cnt = 0
        surviving_cnt = 0
        for doc in docs.values():
            canon = str(doc.get("canonical_drawing_code", "")).strip().upper()
            if canon in all_revoked_drawings:
                revoked_cnt += 1
            else:
                surviving_cnt += 1
        return surviving_cnt, revoked_cnt

    cur_surviving, cur_revoked = _stats(current)
    candidates = [g for g in generations if g.generation_id != current_generation_id]
    if not candidates:
        return SafeRollbackPlan(
            current_generation_id=current_generation_id,
            recommended_generation_id=None,
            candidate_evaluated=0,
            surviving_parts_in_current=cur_surviving,
            surviving_parts_in_target=cur_surviving,
            eliminated_revoked_parts=0,
            rationale="仅存在单一基线世代，无更早历史世代可回滚，建议保留当前世代并启用墓碑过滤。",
        )

    best_gen: GenerationRecord | None = None
    best_score: tuple[int, int, int] | None = None
    best_surviving = 0
    best_revoked = 0

    for cand in candidates:
        c_surviving, c_revoked = _stats(cand)
        # Prefer generations with: (1) non-empty surviving catalog, (2) fewer revoked parts,
        # (3) more surviving parts, (4) newer lock_version.
        has_parts = 1 if c_surviving > 0 else 0
        score = (has_parts, -c_revoked, c_surviving, cand.lock_version)
        if best_score is None or score > best_score:
            best_score = score
            best_gen = cand
            best_surviving = c_surviving
            best_revoked = c_revoked

    assert best_gen is not None
    eliminated = max(0, cur_revoked - best_revoked)
    if best_surviving == 0 and cur_surviving == 0:
        rationale = (
            f"全部历史世代均受废止图号波及，推荐保守回退至 {best_gen.generation_id} 并维持空命中安全防护。"
        )
    elif eliminated > 0:
        rationale = (
            f"历史世代 {best_gen.generation_id} 可减少 {eliminated} 条废止备件暴露并保留 {best_surviving} 条有效备件。"
        )
    else:
        rationale = (
            f"备选回滚世代 {best_gen.generation_id} 保留 {best_surviving} 条有效备件（废止暴露 {best_revoked} 条）。"
        )

    return SafeRollbackPlan(
        current_generation_id=current_generation_id,
        recommended_generation_id=best_gen.generation_id,
        candidate_evaluated=len(candidates),
        surviving_parts_in_current=cur_surviving,
        surviving_parts_in_target=best_surviving,
        eliminated_revoked_parts=eliminated,
        rationale=rationale,
    )
