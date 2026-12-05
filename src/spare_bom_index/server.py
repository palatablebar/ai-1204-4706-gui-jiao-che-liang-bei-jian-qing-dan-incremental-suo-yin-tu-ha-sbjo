"""ThreadingHTTPServer diagnostic API and request dispatcher for the spare BOM index engine."""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore, OptimisticLockConflictError, load_policy
from spare_bom_index.depot_manifest import DepotManifestService
from spare_bom_index.drawing_annulment import AnnulmentOrderRequest, DrawingAnnulmentService
from spare_bom_index.drift_verifier import DriftVerifierService, QueryEvalCase
from spare_bom_index.generation_lock import (
    GenerationLockService,
    SubstitutionCycleError,
    SubstitutionEdge,
)
from spare_bom_index.multi_field_probe import HybridQueryRequest, MultiFieldProbeService
from spare_bom_index.posting_builder import IndexSnapshotPayload, PostingBuilderService

ROUTE_TABLE: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active SQLite WAL state check"},
    {"method": "GET", "path": "/routes", "summary": "List all available diagnostic and mutation endpoints"},
    {"method": "GET", "path": "/api/state", "summary": "Inspect active generation, lock version, tombstones, and proof certificate"},
    {"method": "GET", "path": "/api/generations", "summary": "List committed BOM generations in chronological order"},
    {"method": "GET", "path": "/api/manifests", "summary": "Inspect hash-chained depot manifest ledger and chain verification"},
    {"method": "POST", "path": "/api/commit", "summary": "Normalize parts, build incremental postings, verify DAG, and commit generation"},
    {"method": "POST", "path": "/api/annul", "summary": "Apply formal drawing annulment order, persist tombstones, and plan rollback"},
    {"method": "POST", "path": "/api/rollback", "summary": "Switch active generation pointer back to a verified safe generation"},
    {"method": "POST", "path": "/api/search", "summary": "Run active-generation hybrid BM25F + attribute cosine retrieval"},
    {"method": "POST", "path": "/api/audit", "summary": "Run generation fingerprint, stale-cache, and recall drift audit"},
)


class DepotEngineRuntime:
    """Wires all seven domain services onto one SQLite WAL store and depot policy."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        depot_id: str | None = None,
    ) -> None:
        self.policy = load_policy(policy_path)
        self.depot_id = depot_id or str(self.policy.get("depot_id", "BJ-EMU-DEPOT-01"))
        self.store = BomStore(db_path)
        self.normalizer = BomNormalizerService(
            store=self.store,
            prefix_priority=self.policy.get("canonical_prefix_priority", ("CRH", "FXD", "CR400", "BJC", "TB")),
        )
        self.posting_builder = PostingBuilderService(self.policy, normalizer=self.normalizer)
        self.generation_lock = GenerationLockService(self.store)
        self.annulment = DrawingAnnulmentService(
            self.store,
            normalizer=self.normalizer,
            generation_lock=self.generation_lock,
        )
        self.probe = MultiFieldProbeService(
            self.store,
            self.policy,
            normalizer=self.normalizer,
            posting_builder=self.posting_builder,
        )
        self.drift_verifier = DriftVerifierService(
            self.store,
            self.policy,
            probe_service=self.probe,
        )
        self.manifest = DepotManifestService(self.store, depot_id=self.depot_id)

    def commit_changeset(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run M1 -> M2 -> M3 -> M7 pipeline to commit a baseline or incremental BOM changeset."""
        lock_state = self.generation_lock.get_lock_state()
        expected_version = int(payload.get("expected_version", lock_state.lock_version))
        raw_parts = [RawBomPartInput.from_dict(p) for p in payload.get("parts", [])]
        alias_pairs = [(str(a), str(b)) for a, b in payload.get("alias_pairs", [])]

        normalized_parts, alias_report = self.normalizer.normalize_parts(
            raw_parts,
            alias_pairs=alias_pairs,
            include_persisted_aliases=True,
        )

        active_gen = self.generation_lock.get_active_generation()
        base_snapshot = IndexSnapshotPayload.from_dict(active_gen.payload) if active_gen is not None else None
        snapshot, build_summary = self.posting_builder.build_incremental_snapshot(
            normalized_parts,
            base_snapshot=base_snapshot,
            alias_to_canonical=alias_report.alias_to_canonical,
        )

        raw_subs = payload.get("substitutions", [])
        edges: list[SubstitutionEdge] = []
        for item in raw_subs:
            src = self.normalizer.resolve_drawing_code(
                str(item["source_drawing"]),
                alias_map=alias_report.alias_to_canonical,
            )
            dst = self.normalizer.resolve_drawing_code(
                str(item["replacement_drawing"]),
                alias_map=alias_report.alias_to_canonical,
            )
            edges.append(
                SubstitutionEdge(
                    source_drawing=src,
                    replacement_drawing=dst,
                    reason=str(item.get("reason", "")),
                )
            )

        commit_receipt = self.generation_lock.commit_generation(
            changeset_id=str(payload.get("changeset_id", "CS-MANUAL")),
            depot_id=str(payload.get("depot_id", self.depot_id)),
            operator=str(payload.get("operator", "depot_operator")),
            description=str(payload.get("description", "")),
            snapshot=snapshot,
            expected_version=expected_version,
            substitutions=edges,
            alias_map=alias_report.alias_to_canonical,
            inherit_parent_substitutions=bool(payload.get("inherit_parent_substitutions", True)),
        )
        manifest_entry = self.manifest.record_publish(commit_receipt)
        return {
            "commit": commit_receipt.to_dict(),
            "build_summary": {
                "doc_count": build_summary.doc_count,
                "vocab_size": build_summary.vocab_size,
                "drawing_count": build_summary.drawing_count,
                "added_count": build_summary.added_count,
                "updated_count": build_summary.updated_count,
            },
            "alias_groups": alias_report.group_count,
            "manifest_id": manifest_entry.manifest_id,
        }

    def apply_annulment(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run M4 -> M7 pipeline to apply a formal drawing annulment directive."""
        lock_state = self.generation_lock.get_lock_state()
        expected_version = int(payload.get("expected_version", lock_state.lock_version))
        req = AnnulmentOrderRequest.from_dict(payload, expected_version=expected_version)
        receipt = self.annulment.apply_annulment_order(
            req,
            purge_stale_cache=bool(payload.get("purge_stale_cache", False)),
        )
        manifest_entry = self.manifest.record_annulment(receipt)
        return {
            "annulment": receipt.to_dict(),
            "manifest_id": manifest_entry.manifest_id,
        }

    def apply_rollback(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run M4 -> M3 -> M7 pipeline to roll back to a safe generation."""
        lock_state = self.generation_lock.get_lock_state()
        expected_version = int(payload.get("expected_version", lock_state.lock_version))
        receipt = self.annulment.execute_rollback(
            target_generation_id=payload.get("target_generation_id"),
            expected_version=expected_version,
            deactivate_newer_tombstones=bool(payload.get("deactivate_newer_tombstones", False)),
        )
        manifest_entry = self.manifest.record_rollback(receipt)
        return {
            "rollback": receipt.to_dict(),
            "manifest_id": manifest_entry.manifest_id,
        }

    def execute_search(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run M5 generation-bound hybrid retrieval."""
        req = HybridQueryRequest.from_dict(payload)
        resp = self.probe.search(req)
        return resp.to_dict()

    def execute_audit(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run M6 -> M7 fingerprint, cache staleness, and recall drift audit."""
        cases = [QueryEvalCase.from_dict(c) for c in payload.get("eval_cases", [])]
        baseline_recall = payload.get("baseline_recall_at_k")
        audit = self.drift_verifier.run_drift_audit(
            cases,
            baseline_recall_at_k=None if baseline_recall is None else float(baseline_recall),
            auto_purge_before_eval=bool(payload.get("auto_purge_before_eval", False)),
        )
        manifest_entry = self.manifest.record_drift_audit(audit)
        return {
            "audit": audit.to_dict(),
            "manifest_id": manifest_entry.manifest_id,
        }


def dispatch_request(
    runtime: DepotEngineRuntime,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure-Python HTTP route dispatcher used by both ThreadingHTTPServer and unit tests."""
    verb = method.strip().upper()
    clean_path = urlparse(path).path.rstrip("/") or "/"
    payload = body if isinstance(body, dict) else {}

    try:
        if verb == "GET" and clean_path == "/healthz":
            state = runtime.store.get_lock_state()
            return int(HTTPStatus.OK), {
                "status": "ok",
                "depot_id": runtime.depot_id,
                "active_generation_id": state.active_generation_id,
                "lock_version": state.lock_version,
            }

        if verb == "GET" and clean_path == "/routes":
            return int(HTTPStatus.OK), {"routes": list(ROUTE_TABLE)}

        if verb == "GET" and clean_path == "/api/state":
            state = runtime.store.get_lock_state()
            tombstones = runtime.store.list_active_tombstones()
            cert = runtime.manifest.issue_proof_certificate()
            return int(HTTPStatus.OK), {
                "lock_state": {
                    "active_generation_id": state.active_generation_id,
                    "lock_version": state.lock_version,
                    "active_digest": state.active_digest,
                    "updated_at": state.updated_at,
                },
                "active_tombstones": [
                    {
                        "tombstone_id": t.tombstone_id,
                        "order_id": t.order_id,
                        "canonical_drawing": t.canonical_drawing,
                        "affected_part_ids": list(t.affected_part_ids),
                    }
                    for t in tombstones
                ],
                "proof_certificate": cert.to_dict(),
            }

        if verb == "GET" and clean_path == "/api/generations":
            gens = runtime.store.list_generations()
            return int(HTTPStatus.OK), {
                "generations": [
                    {
                        "generation_id": g.generation_id,
                        "parent_generation_id": g.parent_generation_id,
                        "changeset_id": g.changeset_id,
                        "lock_version": g.lock_version,
                        "status": g.status,
                        "doc_count": g.doc_count,
                        "index_digest": g.index_digest,
                        "created_at": g.created_at,
                    }
                    for g in gens
                ]
            }

        if verb == "GET" and clean_path == "/api/manifests":
            records = runtime.manifest.list_manifests()
            verification = runtime.manifest.verify_ledger()
            return int(HTTPStatus.OK), {
                "verification": verification.to_dict(),
                "manifests": [r.to_dict() for r in records],
            }

        if verb == "POST" and clean_path == "/api/commit":
            return int(HTTPStatus.OK), runtime.commit_changeset(payload)

        if verb == "POST" and clean_path == "/api/annul":
            return int(HTTPStatus.OK), runtime.apply_annulment(payload)

        if verb == "POST" and clean_path == "/api/rollback":
            return int(HTTPStatus.OK), runtime.apply_rollback(payload)

        if verb == "POST" and clean_path == "/api/search":
            return int(HTTPStatus.OK), runtime.execute_search(payload)

        if verb == "POST" and clean_path == "/api/audit":
            return int(HTTPStatus.OK), runtime.execute_audit(payload)

        return int(HTTPStatus.NOT_FOUND), {
            "error": "ROUTE_NOT_FOUND",
            "message": f"Unsupported route: {verb} {clean_path}",
        }
    except OptimisticLockConflictError as exc:
        return int(HTTPStatus.CONFLICT), {
            "error": "OPTIMISTIC_LOCK_CONFLICT",
            "expected_version": exc.expected_version,
            "actual_version": exc.actual_version,
            "message": str(exc),
        }
    except SubstitutionCycleError as exc:
        return int(HTTPStatus.UNPROCESSABLE_ENTITY), {
            "error": "SUBSTITUTION_CYCLE_DETECTED",
            "cycle_paths": [list(p) for p in exc.cycle_paths],
            "message": str(exc),
        }
    except (ValueError, KeyError) as exc:
        return int(HTTPStatus.BAD_REQUEST), {
            "error": "INVALID_REQUEST",
            "message": str(exc),
        }


def make_http_server(
    runtime: DepotEngineRuntime,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to the given DepotEngineRuntime."""

    class SpareBomRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status_code, data = dispatch_request(runtime, "GET", self.path)
            self._send_json(status_code, data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
            except json.JSONDecodeError as exc:
                self._send_json(
                    int(HTTPStatus.BAD_REQUEST),
                    {"error": "INVALID_JSON", "message": str(exc)},
                )
                return
            status_code, data = dispatch_request(runtime, "POST", self.path, body)
            self._send_json(status_code, data)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), SpareBomRequestHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Spare BOM incremental index diagnostic HTTP server")
    parser.add_argument("--host", default=os.environ.get("SPARE_BOM_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SPARE_BOM_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("SPARE_BOM_DB_PATH", "data/spare_bom_index.sqlite3"))
    parser.add_argument("--policy", default=os.environ.get("SPARE_BOM_POLICY_PATH", "configs/depot_policy.json"))
    args = parser.parse_args(argv)

    runtime = DepotEngineRuntime(db_path=args.db, policy_path=args.policy)
    httpd = make_http_server(runtime, host=args.host, port=args.port)
    print(f"spare-bom-index server listening on http://{args.host}:{args.port} (db={args.db})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
