"""End-to-end integration tests for CLI, HTTP dispatch, cross-module SQLite propagation, and dirty inputs."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from spare_bom_index.cli import main as cli_main
from spare_bom_index.server import DepotEngineRuntime, dispatch_request

PROJECT_ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = PROJECT_ROOT / "configs" / "depot_policy.json"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestEndToEndWorkflow(unittest.TestCase):
    """End-to-end verification across all 7 modules, CLI subcommands, and HTTP dispatcher."""

    def test_cli_demo_subcommand_completes_with_verified_certificate(self) -> None:
        """CLI demo runs publish, incremental update, annulment, cache audit, and proof ledger."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["--policy", str(POLICY_PATH), "demo"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["scenario"], "depot_bom_lifecycle_demo")
        self.assertTrue(data["drift_audit_passed"])
        self.assertEqual(data["annulled_leakage_count"], 0)
        self.assertGreaterEqual(data["stale_cache_detected"], 1)
        self.assertTrue(data["ledger_chain_valid"])
        self.assertEqual(data["proof_certificate"]["audit_verdict"], "VERIFIED_ACTIVE")

    def test_cli_degraded_subcommand_handles_all_dirty_traps_safely(self) -> None:
        """CLI degraded exercises TRAP-20/22/26/31/43/45/50/54 and exits cleanly."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["--policy", str(POLICY_PATH), "degraded"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["offset_recovery_ok"])
        self.assertTrue(data["alias_order_invariant"])
        self.assertTrue(data["cycle_rejected"])
        self.assertTrue(data["stale_lock_rejected"])
        self.assertTrue(data["softmax_finite"])
        self.assertTrue(data["fusion_scale_invariant"])
        self.assertEqual(data["empty_query_status"], "EMPTY_HIT_NO_MATCH")
        self.assertEqual(data["empty_relevant_metric_status"], "EMPTY_RELEVANT_SET")
        self.assertTrue(data["post_annul_stale_cache_rejected"])

    def test_cli_stateful_commit_search_annul_rollback_cycle(self) -> None:
        """Stateful CLI subcommands propagate lock_version, tombstones, and rollback via SQLite."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db = str(Path(tmp_dir) / "cli_state.sqlite3")
            out1 = io.StringIO()
            with redirect_stdout(out1):
                c1 = cli_main(
                    [
                        "--db",
                        db,
                        "--policy",
                        str(POLICY_PATH),
                        "commit",
                        "--file",
                        str(SAMPLE_DIR / "crh_bogie_baseline_bom.json"),
                    ]
                )
            self.assertEqual(c1, 0)
            gen1 = json.loads(out1.getvalue())["commit"]["generation_id"]

            out2 = io.StringIO()
            with redirect_stdout(out2):
                c2 = cli_main(
                    [
                        "--db",
                        db,
                        "--policy",
                        str(POLICY_PATH),
                        "commit",
                        "--file",
                        str(SAMPLE_DIR / "depot_incremental_delta.json"),
                    ]
                )
            self.assertEqual(c2, 0)
            self.assertEqual(json.loads(out2.getvalue())["commit"]["new_lock_version"], 2)

            out_s = io.StringIO()
            with redirect_stdout(out_s):
                cs = cli_main(
                    [
                        "--db",
                        db,
                        "--policy",
                        str(POLICY_PATH),
                        "search",
                        "--query",
                        "CRH380A 盘形制动夹钳",
                        "--attr",
                        "vehicle_series=CRH380A",
                    ]
                )
            self.assertEqual(cs, 0)
            self.assertEqual(json.loads(out_s.getvalue())["hits"][0]["canonical_drawing_code"], "CRH380A-BR11-02")

            out_a = io.StringIO()
            with redirect_stdout(out_a):
                ca = cli_main(
                    [
                        "--db",
                        db,
                        "--policy",
                        str(POLICY_PATH),
                        "annul",
                        "--order-id",
                        "ANNUL-CLI-01",
                        "--drawing",
                        "CRH380A-BR11-02",
                    ]
                )
            self.assertEqual(ca, 0)
            self.assertEqual(json.loads(out_a.getvalue())["annulment"]["new_lock_version"], 3)

            out_rb = io.StringIO()
            with redirect_stdout(out_rb):
                crb = cli_main(
                    [
                        "--db",
                        db,
                        "--policy",
                        str(POLICY_PATH),
                        "rollback",
                        "--target-generation",
                        gen1,
                    ]
                )
            self.assertEqual(crb, 0)
            rb_data = json.loads(out_rb.getvalue())["rollback"]
            self.assertEqual(rb_data["target_generation_id"], gen1)
            self.assertEqual(rb_data["new_lock_version"], 4)

    def test_http_dispatch_routes_and_cross_module_propagation(self) -> None:
        """HTTP dispatcher handles healthz, routes, commit, search, annul, audit, rollback, and manifests."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime = DepotEngineRuntime(Path(tmp_dir) / "http.sqlite3", POLICY_PATH)

            st, health = dispatch_request(runtime, "GET", "/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health["status"], "ok")

            st, routes = dispatch_request(runtime, "GET", "/routes")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(routes["routes"]), 8)

            base_payload = json.loads((SAMPLE_DIR / "crh_bogie_baseline_bom.json").read_text(encoding="utf-8"))
            inc_payload = json.loads((SAMPLE_DIR / "depot_incremental_delta.json").read_text(encoding="utf-8"))
            annul_payload = json.loads((SAMPLE_DIR / "drawing_annulment_orders.json").read_text(encoding="utf-8"))

            st, c1 = dispatch_request(runtime, "POST", "/api/commit", base_payload)
            self.assertEqual(st, 200)
            gen1_id = c1["commit"]["generation_id"]

            st, _ = dispatch_request(runtime, "POST", "/api/commit", inc_payload)
            self.assertEqual(st, 200)

            # Warm search cache
            st, pre = dispatch_request(
                runtime,
                "POST",
                "/api/search",
                {"query_text": "CRH380A 盘形制动夹钳", "attributes": {"vehicle_series": "CRH380A"}},
            )
            self.assertEqual(st, 200)
            self.assertEqual(pre["hits"][0]["canonical_drawing_code"], "CRH380A-BR11-02")

            # Annulment propagates via SQLite to search, drift_verifier, and depot_manifest
            st, annul_out = dispatch_request(runtime, "POST", "/api/annul", annul_payload)
            self.assertEqual(st, 200)
            self.assertEqual(annul_out["annulment"]["new_lock_version"], 3)

            st, audit_out = dispatch_request(
                runtime,
                "POST",
                "/api/audit",
                {"eval_cases": annul_payload["verification_queries"]},
            )
            self.assertEqual(st, 200)
            self.assertTrue(audit_out["audit"]["overall_passed"])
            self.assertEqual(audit_out["audit"]["annulled_leakage_count"], 0)

            # Rollback to baseline generation
            st, rb_out = dispatch_request(
                runtime,
                "POST",
                "/api/rollback",
                {"target_generation_id": gen1_id},
            )
            self.assertEqual(st, 200)
            self.assertEqual(rb_out["rollback"]["target_generation_id"], gen1_id)

            st, state = dispatch_request(runtime, "GET", "/api/state")
            self.assertEqual(st, 200)
            self.assertEqual(state["proof_certificate"]["audit_verdict"], "VERIFIED_ACTIVE")

            st, manifests = dispatch_request(runtime, "GET", "/api/manifests")
            self.assertEqual(st, 200)
            self.assertTrue(manifests["verification"]["chain_valid"])
            self.assertEqual(manifests["verification"]["entry_count"], 5)

    def test_http_dispatch_returns_409_lock_conflict_422_cycle_and_404_missing_route(self) -> None:
        """HTTP dispatcher maps TRAP-26 to 409, TRAP-20 to 422, and unknown paths to 404."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime = DepotEngineRuntime(Path(tmp_dir) / "err.sqlite3", POLICY_PATH)
            base_payload = json.loads((SAMPLE_DIR / "crh_bogie_baseline_bom.json").read_text(encoding="utf-8"))
            dirty = json.loads((SAMPLE_DIR / "degraded_dirty_payload.json").read_text(encoding="utf-8"))

            st, _ = dispatch_request(runtime, "POST", "/api/commit", base_payload)
            self.assertEqual(st, 200)

            # 409 Conflict on stale optimistic lock
            stale_req = dict(base_payload, expected_version=0)
            st, conflict = dispatch_request(runtime, "POST", "/api/commit", stale_req)
            self.assertEqual(st, 409)
            self.assertEqual(conflict["error"], "OPTIMISTIC_LOCK_CONFLICT")

            # 422 Unprocessable Entity on cyclic substitution edges
            cycle_req = dict(base_payload, substitutions=dirty["cyclic_substitutions"], expected_version=1)
            st, cyc = dispatch_request(runtime, "POST", "/api/commit", cycle_req)
            self.assertEqual(st, 422)
            self.assertEqual(cyc["error"], "SUBSTITUTION_CYCLE_DETECTED")
            self.assertTrue(len(cyc["cycle_paths"]) >= 1)

            # 404 Not Found
            st, nf = dispatch_request(runtime, "GET", "/api/does-not-exist")
            self.assertEqual(st, 404)
            self.assertEqual(nf["error"], "ROUTE_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
