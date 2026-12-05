"""Command-line interface for BOM changeset commits, drawing annulment, rollback, search, and demos."""

from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from spare_bom_index.core.bom_store import OptimisticLockConflictError
from spare_bom_index.drift_verifier import QueryEvalCase
from spare_bom_index.generation_lock import SubstitutionCycleError, SubstitutionEdge
from spare_bom_index.multi_field_probe import HybridQueryRequest
from spare_bom_index.server import DepotEngineRuntime


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json_file(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run_demo_scenario(policy_path: Path, sample_dir: Path, db_path: Path | None = None) -> dict[str, Any]:
    """Execute the end-to-end rail depot incremental publish, annulment, cache audit, and rollback demo."""
    if db_path is None:
        tmp_dir = tempfile.TemporaryDirectory(prefix="spare_bom_demo_")
        target_db = Path(tmp_dir.name) / "demo_depot.sqlite3"
    else:
        tmp_dir = None
        target_db = db_path

    try:
        runtime = DepotEngineRuntime(db_path=target_db, policy_path=policy_path)
        base_payload = _load_json_file(sample_dir / "crh_bogie_baseline_bom.json")
        inc_payload = _load_json_file(sample_dir / "depot_incremental_delta.json")
        annul_payload = _load_json_file(sample_dir / "drawing_annulment_orders.json")

        base_res = runtime.commit_changeset(base_payload)
        inc_res = runtime.commit_changeset(inc_payload)

        pre_search = runtime.execute_search(
            {
                "query_text": "CRH380A 盘形制动夹钳",
                "attributes": {"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
                "top_k": 5,
            }
        )
        pad_search = runtime.execute_search(
            {
                "query_text": "CR400AF 粉末冶金 闸片",
                "attributes": {"vehicle_series": "CR400AF", "subsystem_code": "BRAKE"},
                "top_k": 5,
            }
        )

        annul_res = runtime.apply_annulment(annul_payload)

        eval_cases = [
            QueryEvalCase.from_dict(item)
            for item in annul_payload.get("verification_queries", [])
        ]
        drift_audit = runtime.drift_verifier.run_drift_audit(eval_cases, auto_purge_before_eval=False)
        runtime.manifest.record_drift_audit(drift_audit)

        post_search = runtime.execute_search(
            {
                "query_text": "CRH380A 盘形制动夹钳",
                "attributes": {"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
                "top_k": 5,
            }
        )

        cert = runtime.manifest.issue_proof_certificate()
        ledger_check = runtime.manifest.verify_ledger()

        return {
            "scenario": "depot_bom_lifecycle_demo",
            "baseline_generation": base_res["commit"]["generation_id"],
            "incremental_generation": inc_res["commit"]["generation_id"],
            "pre_annulment_caliper_hits": len(pre_search["hits"]),
            "pre_annulment_pad_hits": len(pad_search["hits"]),
            "annulment_order_id": annul_res["annulment"]["order_id"],
            "affected_part_count": len(annul_res["annulment"]["affected_parts"]),
            "post_annulment_caliper_status": post_search["status_code"],
            "drift_audit_passed": drift_audit.overall_passed,
            "stale_cache_detected": drift_audit.cache_audit.stale_entries,
            "annulled_leakage_count": drift_audit.annulled_leakage_count,
            "recommended_rollback_target": annul_res["annulment"]["rollback_plan"]["recommended_generation_id"],
            "ledger_chain_valid": ledger_check.chain_valid,
            "ledger_entry_count": ledger_check.entry_count,
            "proof_certificate": cert.to_dict(),
            "certificate_text": runtime.manifest.format_certificate(cert),
        }
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


def run_degraded_scenario(policy_path: Path, sample_dir: Path) -> dict[str, Any]:
    """Exercise dirty/adversarial inputs and verify safe degradation without crashes or leakage."""
    with tempfile.TemporaryDirectory(prefix="spare_bom_degraded_") as tmp_dir:
        runtime = DepotEngineRuntime(db_path=Path(tmp_dir) / "degraded.sqlite3", policy_path=policy_path)
        base_payload = _load_json_file(sample_dir / "crh_bogie_baseline_bom.json")
        dirty = _load_json_file(sample_dir / "degraded_dirty_payload.json")

        # 1. Offset-preserving fullwidth/mixed-script normalization
        sample_raw = dirty["dirty_drawing_samples"][0]
        norm_res = runtime.normalizer.normalize_text(sample_raw)
        first_tok = norm_res.tokens[0]
        raw_start, raw_end, recovered = runtime.normalizer.map_span_to_raw(
            norm_res, first_tok.norm_start, first_tok.norm_end
        )

        # 2. Order-invariant alias equivalence merging
        pairs = [(str(a), str(b)) for a, b in dirty["unordered_alias_pairs"]]
        rep_forward = runtime.normalizer.merge_aliases(pairs, include_persisted=False)
        rep_reversed = runtime.normalizer.merge_aliases(
            [(b, a) for a, b in reversed(pairs)],
            include_persisted=False,
        )

        # Commit baseline generation first
        runtime.commit_changeset(base_payload)

        # 3. Cyclic substitution rejection
        cycle_rejected = False
        cycle_paths: list[list[str]] = []
        try:
            cyclic_payload = dict(base_payload)
            cyclic_payload["changeset_id"] = "CS-DIRTY-CYCLE"
            cyclic_payload["substitutions"] = dirty["cyclic_substitutions"]
            runtime.commit_changeset(cyclic_payload)
        except SubstitutionCycleError as exc:
            cycle_rejected = True
            cycle_paths = [list(p) for p in exc.cycle_paths]

        # 4. Stale optimistic lock rejection
        lock_rejected = False
        lock_detail = ""
        try:
            stale_payload = dict(base_payload)
            stale_payload["changeset_id"] = "CS-STALE-LOCK"
            stale_payload["expected_version"] = int(dirty["stale_lock_expected_version"])
            runtime.commit_changeset(stale_payload)
        except OptimisticLockConflictError as exc:
            lock_rejected = True
            lock_detail = str(exc)

        # 5. Numerically stable Softmax on extreme logits
        lse, probs = runtime.probe.calibrate_logits(dirty["extreme_logits"])
        softmax_finite = math.isfinite(lse) and all(math.isfinite(p) for p in probs)

        # 6. Scale-invariant heterogeneous score fusion
        bm25_raw = {"SP-1": 12.4, "SP-2": 8.9, "SP-3": 14.1}
        cosine_raw = {"SP-1": 0.91, "SP-2": 0.65, "SP-3": 0.42}
        fused_base = runtime.probe.fuse_channels(bm25_raw, cosine_raw, method="rrf")
        fused_scaled = runtime.probe.fuse_channels(
            {k: v * 1000.0 for k, v in bm25_raw.items()},
            {k: v * 0.001 for k, v in cosine_raw.items()},
            method="rrf",
        )
        scale_invariant = [p for p, _ in fused_base] == [p for p, _ in fused_scaled]

        # 7. Empty-hit search & empty-relevant-set evaluation
        empty_resp = runtime.probe.search(HybridQueryRequest.from_dict(dirty["empty_query"]))
        empty_eval = runtime.drift_verifier.run_drift_audit(
            [QueryEvalCase.from_dict(dirty["empty_relevant_eval_case"])]
        )

        # 8. Post-annulment stale cache rejection
        warm = runtime.probe.search(
            HybridQueryRequest(
                query_text="CRH380A 盘形制动夹钳",
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
            )
        )
        runtime.apply_annulment(
            {
                "order_id": "ANNUL-DEGRADED-01",
                "issuer": "safety_guard",
                "reason": "演练图号废止触发陈旧缓存失效",
                "revoked_drawings": ["CRH380A-BR11-02"],
            }
        )
        after_annul = runtime.probe.search(
            HybridQueryRequest(
                query_text="CRH380A 盘形制动夹钳",
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BRAKE"},
            )
        )

        return {
            "scenario": "degraded_dirty_resilience",
            "offset_recovery_ok": recovered == sample_raw[raw_start:raw_end],
            "recovered_raw_slice": recovered,
            "alias_order_invariant": rep_forward.alias_to_canonical == rep_reversed.alias_to_canonical,
            "cycle_rejected": cycle_rejected,
            "detected_cycle_paths": cycle_paths,
            "stale_lock_rejected": lock_rejected,
            "stale_lock_detail": lock_detail,
            "softmax_finite": softmax_finite,
            "softmax_sum": round(sum(probs), 8),
            "fusion_scale_invariant": scale_invariant,
            "empty_query_status": empty_resp.status_code,
            "empty_relevant_metric_status": empty_eval.query_metrics[0].metric_status,
            "warm_cache_hits": len(warm.hits),
            "post_annul_stale_cache_rejected": after_annul.stale_cache_rejected,
            "post_annul_cache_status": after_annul.cache_status,
        }


def _parse_kv_pairs(items: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for entry in items:
        if "=" in entry:
            key, val = entry.split("=", 1)
            if key.strip():
                parsed[key.strip()] = val.strip()
    return parsed


def build_parser() -> argparse.ArgumentParser:
    root = _project_root()
    parser = argparse.ArgumentParser(
        prog="spare_bom_index",
        description="轨交车辆备件清单增量索引与图号废止回滚引擎 CLI",
    )
    parser.add_argument("--db", default=os.environ.get("SPARE_BOM_DB_PATH", str(root / "data/spare_bom_index.sqlite3")))
    parser.add_argument("--policy", default=os.environ.get("SPARE_BOM_POLICY_PATH", str(root / "configs/depot_policy.json")))
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="运行完整增量发布、图号废止、缓存核验与证明单演示")
    sub.add_parser("degraded", help="运行脏数据/环依赖/锁冲突/极端分值退化演练")

    p_commit = sub.add_parser("commit", help="提交基线或增量备件清单 JSON")
    p_commit.add_argument("--file", required=True, help="备件变更集 JSON 文件路径")
    p_commit.add_argument("--expected-version", type=int, default=None, help="乐观锁期望版本号")

    p_annul = sub.add_parser("annul", help="执行图号废止令并写入墓碑")
    p_annul.add_argument("--order-id", required=True, help="废止令编号")
    p_annul.add_argument("--drawing", action="append", required=True, help="待废止图号（可重复）")
    p_annul.add_argument("--issuer", default="depot_engineer", help="签发工程师")
    p_annul.add_argument("--reason", default="技术图号废止", help="废止原因")
    p_annul.add_argument("--expected-version", type=int, default=None, help="乐观锁期望版本号")

    p_rollback = sub.add_parser("rollback", help="回滚至安全历史世代（强制祖先链校验与墓碑作用域收敛）")
    p_rollback.add_argument("--target-generation", default=None, help="目标世代 ID（留空则自动计算，仅限合法祖先）")
    p_rollback.add_argument("--expected-version", type=int, default=None, help="乐观锁期望版本号")
    p_rollback.add_argument(
        "--deactivate-newer-tombstones",
        action="store_true",
        help="兼容保留：墓碑始终按目标快照作用域收敛，此标志不再触发整批解封",
    )

    p_search = sub.add_parser("search", help="在激活世代上执行混合检索")
    p_search.add_argument("--query", required=True, help="图号或规格检索词")
    p_search.add_argument("--attr", action="append", default=[], help="结构属性过滤 key=value")
    p_search.add_argument("--top-k", type=int, default=5)
    p_search.add_argument("--fusion", choices=("rrf", "quantile"), default="rrf")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = _project_root()
    policy_path = Path(args.policy)
    sample_dir = root / "sample_data"

    if args.command == "demo":
        result = run_demo_scenario(policy_path=policy_path, sample_dir=sample_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        result = run_degraded_scenario(policy_path=policy_path, sample_dir=sample_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    runtime = DepotEngineRuntime(db_path=args.db, policy_path=policy_path)

    if args.command == "commit":
        payload = _load_json_file(args.file)
        if args.expected_version is not None:
            payload["expected_version"] = args.expected_version
        result = runtime.commit_changeset(payload)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "annul":
        payload: dict[str, Any] = {
            "order_id": args.order_id,
            "issuer": args.issuer,
            "reason": args.reason,
            "revoked_drawings": args.drawing,
        }
        if args.expected_version is not None:
            payload["expected_version"] = args.expected_version
        result = runtime.apply_annulment(payload)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rollback":
        payload = {
            "target_generation_id": args.target_generation,
            "deactivate_newer_tombstones": bool(args.deactivate_newer_tombstones),
        }
        if args.expected_version is not None:
            payload["expected_version"] = args.expected_version
        result = runtime.apply_rollback(payload)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "search":
        result = runtime.execute_search(
            {
                "query_text": args.query,
                "attributes": _parse_kv_pairs(args.attr),
                "top_k": args.top_k,
                "fusion_method": args.fusion,
            }
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
