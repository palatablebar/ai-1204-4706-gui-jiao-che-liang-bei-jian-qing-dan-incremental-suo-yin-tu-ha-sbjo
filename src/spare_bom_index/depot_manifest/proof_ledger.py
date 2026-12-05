"""Hash-chain verifier and auditable generation proof certificate builder."""

from __future__ import annotations

from typing import Sequence

from spare_bom_index.core.bom_store import (
    ActiveLockState,
    GenerationRecord,
    TombstoneRecord,
    compute_json_digest,
    utc_now_iso,
)
from spare_bom_index.depot_manifest.contracts import (
    GenerationProofCertificate,
    LedgerVerificationResult,
    ManifestRecord,
)


def recompute_generation_active_digest(
    generation: GenerationRecord,
    active_tombstone_drawings: Sequence[str],
) -> str:
    """Reproduce the effective active digest from the real immutable generation snapshot.

    The digest material is exactly the canonical form persisted by every state-changing
    transaction (commit / annulment / rollback), so any independent caller can rebuild it
    solely from the stored snapshot plus the currently active tombstones.
    """
    tombstones_sorted = sorted(set(active_tombstone_drawings))
    return compute_json_digest(
        {
            "generation_id": generation.generation_id,
            "index_digest": generation.index_digest,
            "policy_digest": generation.policy_digest,
            "tombstones": tombstones_sorted,
        }
    )


def verify_rollback_proof(
    *,
    generation: GenerationRecord | None,
    recorded_active_digest: str,
    active_tombstone_drawings: Sequence[str],
    retained_tombstones: Sequence[str],
) -> tuple[bool, str]:
    """Accept a rollback only when its proof is reproducible and no in-scope tombstone leaked.

    Checks performed by the rollback entry:
      1. the recorded active digest must equal the digest recomputed from the real snapshot;
      2. every retained tombstone must still be part of the active tombstone set;
      3. no active tombstone may reference a drawing physically present in the snapshot
         (hazard drawings inside the target generation must remain sealed after rollback).
    """
    if generation is None:
        return False, "目标世代快照缺失，无法复算分代证明。"

    active_set = set(active_tombstone_drawings)
    missing_retained = sorted(set(retained_tombstones) - active_set)
    if missing_retained:
        return False, f"目标分代隐患墓碑在回滚后失效: {missing_retained}"

    scoped_codes: set[str] = set()
    for doc in generation.payload.get("documents", {}).values():
        for key in ("canonical_drawing_code", "normalized_drawing_code"):
            code = str(doc.get(key, "")).strip().upper()
            if code:
                scoped_codes.add(code)
        for alias in doc.get("vendor_aliases", []):
            code = str(alias).strip().upper()
            if code:
                scoped_codes.add(code)
    leaked = sorted(active_set - set(retained_tombstones))
    in_scope_leaks = sorted(d for d in leaked if d in scoped_codes)
    if in_scope_leaks:
        return False, f"目标分代内隐患墓碑被解封: {in_scope_leaks}"

    expected_digest = recompute_generation_active_digest(generation, list(active_set))
    if expected_digest != recorded_active_digest:
        return False, "生效摘要无法由真实快照摘要复现，分代证明验收失败。"
    return True, expected_digest


def verify_manifest_chain(records: Sequence[ManifestRecord]) -> LedgerVerificationResult:
    """Recompute every manifest proof_hash from GENESIS to verify zero ledger tampering."""
    if not records:
        return LedgerVerificationResult(
            chain_valid=True,
            entry_count=0,
            broken_at_index=None,
            broken_manifest_id=None,
            latest_proof_hash="GENESIS",
            reason="台账为空，尚未写入事件。",
        )

    expected_prev = "GENESIS"
    for idx, rec in enumerate(records):
        if rec.prev_proof_hash != expected_prev:
            return LedgerVerificationResult(
                chain_valid=False,
                entry_count=len(records),
                broken_at_index=idx,
                broken_manifest_id=rec.manifest_id,
                latest_proof_hash=records[-1].proof_hash,
                reason=f"索引 {idx} ({rec.manifest_id}) 的前驱哈希链断裂。",
            )
        proof_payload = {
            "manifest_id": rec.manifest_id,
            "event_type": rec.event_type,
            "generation_id": rec.generation_id,
            "previous_generation_id": rec.previous_generation_id,
            "lock_version": rec.lock_version,
            "active_digest": rec.active_digest,
            "prev_proof_hash": rec.prev_proof_hash,
            "summary": rec.summary,
        }
        recomputed = compute_json_digest(proof_payload)
        if recomputed != rec.proof_hash:
            return LedgerVerificationResult(
                chain_valid=False,
                entry_count=len(records),
                broken_at_index=idx,
                broken_manifest_id=rec.manifest_id,
                latest_proof_hash=records[-1].proof_hash,
                reason=f"索引 {idx} ({rec.manifest_id}) 的证明哈希重算不一致。",
            )
        expected_prev = rec.proof_hash

    return LedgerVerificationResult(
        chain_valid=True,
        entry_count=len(records),
        broken_at_index=None,
        broken_manifest_id=None,
        latest_proof_hash=records[-1].proof_hash,
        reason=f"全部 {len(records)} 条车辆段台账哈希链核验通过。",
    )


def build_generation_certificate(
    *,
    depot_id: str,
    lock_state: ActiveLockState,
    generation: GenerationRecord | None,
    tombstones: Sequence[TombstoneRecord],
    substitution_edge_count: int,
    ledger_check: LedgerVerificationResult,
) -> GenerationProofCertificate:
    """Assemble an independently verifiable depot generation proof certificate."""
    revoked_sorted = tuple(sorted({t.canonical_drawing for t in tombstones if t.active}))
    revoked_set = set(revoked_sorted)

    doc_count = generation.doc_count if generation is not None else 0
    surviving = 0
    index_digest = generation.index_digest if generation is not None else ""
    if generation is not None:
        for doc in generation.payload.get("documents", {}).values():
            if str(doc.get("canonical_drawing_code", "")).upper() not in revoked_set:
                surviving += 1

    expected_active_digest = ""
    digest_matches = False
    if generation is not None:
        expected_active_digest = compute_json_digest(
            {
                "generation_id": generation.generation_id,
                "index_digest": generation.index_digest,
                "policy_digest": generation.policy_digest,
                "tombstones": list(revoked_sorted),
            }
        )
        digest_matches = expected_active_digest == lock_state.active_digest

    if generation is None:
        verdict = "EMPTY_CATALOG"
    elif ledger_check.chain_valid and digest_matches:
        verdict = "VERIFIED_ACTIVE" if surviving > 0 else "VERIFIED_ALL_ANNULLED"
    else:
        verdict = "INTEGRITY_ALERT"

    issued_at = utc_now_iso()
    cert_body = {
        "depot_id": depot_id,
        "generation_id": lock_state.active_generation_id,
        "lock_version": lock_state.lock_version,
        "index_digest": index_digest,
        "active_digest": lock_state.active_digest,
        "doc_count": doc_count,
        "surviving_doc_count": surviving,
        "revoked_drawings": list(revoked_sorted),
        "substitution_edge_count": substitution_edge_count,
        "ledger_chain_valid": ledger_check.chain_valid,
        "ledger_entry_count": ledger_check.entry_count,
        "latest_proof_hash": ledger_check.latest_proof_hash,
        "audit_verdict": verdict,
    }
    cert_digest = compute_json_digest(cert_body)

    return GenerationProofCertificate(
        depot_id=depot_id,
        generation_id=lock_state.active_generation_id,
        lock_version=lock_state.lock_version,
        index_digest=index_digest,
        active_digest=lock_state.active_digest,
        doc_count=doc_count,
        surviving_doc_count=surviving,
        revoked_drawings=revoked_sorted,
        substitution_edge_count=substitution_edge_count,
        ledger_chain_valid=ledger_check.chain_valid,
        ledger_entry_count=ledger_check.entry_count,
        latest_proof_hash=ledger_check.latest_proof_hash,
        certificate_digest=cert_digest,
        audit_verdict=verdict,
        issued_at=issued_at,
    )


def render_certificate_text(cert: GenerationProofCertificate) -> str:
    """Format a compact plain-text proof summary suitable for depot CLI audit logs."""
    revoked_label = ", ".join(cert.revoked_drawings) if cert.revoked_drawings else "无"
    lines = [
        f"车辆段编号: {cert.depot_id}",
        f"激活世代: {cert.generation_id or 'NONE'} (锁版本 v{cert.lock_version})",
        f"核验结论: {cert.audit_verdict}",
        f"备件统计: 总量 {cert.doc_count} / 有效 {cert.surviving_doc_count} / 替代边 {cert.substitution_edge_count}",
        f"废止图号: {revoked_label}",
        f"索引摘要: {cert.index_digest[:16]}...",
        f"生效摘要: {cert.active_digest[:16]}...",
        f"台账链状态: {'有效' if cert.ledger_chain_valid else '异常'} ({cert.ledger_entry_count} 条)",
        f"证明单摘要: {cert.certificate_digest[:16]}...",
    ]
    return "\n".join(lines)
