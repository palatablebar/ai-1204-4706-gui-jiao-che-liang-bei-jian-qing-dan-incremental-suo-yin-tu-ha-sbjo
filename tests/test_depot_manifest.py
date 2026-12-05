"""Unit tests for M7 depot_manifest."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore, load_policy
from spare_bom_index.depot_manifest import DepotManifestService
from spare_bom_index.drawing_annulment import AnnulmentOrderRequest, DrawingAnnulmentService
from spare_bom_index.drift_verifier import DriftVerifierService
from spare_bom_index.generation_lock import GenerationLockService
from spare_bom_index.posting_builder import IndexSnapshotPayload, PostingBuilderService


class TestDepotManifest(unittest.TestCase):
    """Tests for hash-chained depot lifecycle ledgers and verifiable generation proof certificates."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "manifest_test.sqlite3"
        self.store = BomStore(self.db_path)
        self.policy = load_policy()
        self.normalizer = BomNormalizerService(store=self.store)
        self.builder = PostingBuilderService(self.policy, normalizer=self.normalizer)
        self.lock_svc = GenerationLockService(self.store)
        self.annul_svc = DrawingAnnulmentService(
            self.store, normalizer=self.normalizer, generation_lock=self.lock_svc
        )
        self.verifier = DriftVerifierService(self.store, self.policy)
        self.manifest = DepotManifestService(self.store, depot_id="SH-EMU-DEPOT-02")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _publish_gen(self, part_id: str, drawing_no: str, expected_version: int):
        parts = [
            RawBomPartInput(
                part_id=part_id,
                drawing_no=drawing_no,
                part_name="动车组备件",
                spec_text="标准件",
                subsystem="转向架系统",
                attributes={"vehicle_series": "CR400AF"},
            )
        ]
        norm, alias_rep = self.normalizer.normalize_parts(parts, include_persisted_aliases=True)
        active = self.lock_svc.get_active_generation()
        base = IndexSnapshotPayload.from_dict(active.payload) if active is not None else None
        snap, _ = self.builder.build_incremental_snapshot(
            norm, base_snapshot=base, alias_to_canonical=alias_rep.alias_to_canonical
        )
        receipt = self.lock_svc.commit_generation(
            changeset_id=f"CS-{expected_version + 1}",
            depot_id="SH-EMU-DEPOT-02",
            operator="eng",
            description="publish",
            snapshot=snap,
            expected_version=expected_version,
            alias_map=alias_rep.alias_to_canonical,
        )
        rec = self.manifest.record_publish(receipt)
        return receipt, rec

    def test_empty_ledger_verifies_as_genesis_and_empty_certificate(self) -> None:
        """An uninitialized depot ledger verifies cleanly with EMPTY_CATALOG verdict."""
        check = self.manifest.verify_ledger()
        self.assertTrue(check.chain_valid)
        self.assertEqual(check.entry_count, 0)
        self.assertEqual(check.latest_proof_hash, "GENESIS")

        cert = self.manifest.issue_proof_certificate()
        self.assertEqual(cert.audit_verdict, "EMPTY_CATALOG")
        self.assertEqual(cert.doc_count, 0)

    def test_full_lifecycle_ledger_hash_chain_verification(self) -> None:
        """Recording publish, annul, audit, and rollback maintains an intact SHA-256 hash chain."""
        r1, m1 = self._publish_gen("SP-1", "CR400AF-BG01-01", expected_version=0)
        self.assertEqual(m1.prev_proof_hash, "GENESIS")

        _, m2 = self._publish_gen("SP-2", "CR400AF-BR12-09", expected_version=1)
        self.assertEqual(m2.prev_proof_hash, m1.proof_hash)

        annul = self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-M7",
                issuer="chief",
                reason="废止旧闸片",
                revoked_drawings=("CR400AF-BR12-09",),
                expected_version=2,
            )
        )
        m3 = self.manifest.record_annulment(annul)
        self.assertEqual(m3.prev_proof_hash, m2.proof_hash)

        audit = self.verifier.run_drift_audit()
        m4 = self.manifest.record_drift_audit(audit)
        self.assertEqual(m4.prev_proof_hash, m3.proof_hash)

        rb = self.annul_svc.execute_rollback(target_generation_id=r1.generation_id, expected_version=3)
        m5 = self.manifest.record_rollback(rb)
        self.assertEqual(m5.prev_proof_hash, m4.proof_hash)

        check = self.manifest.verify_ledger()
        self.assertTrue(check.chain_valid)
        self.assertEqual(check.entry_count, 5)
        self.assertEqual(check.latest_proof_hash, m5.proof_hash)

    def test_tampered_manifest_record_breaks_hash_chain_verification(self) -> None:
        """Modifying a stored manifest summary in SQLite is caught by verify_ledger."""
        self._publish_gen("SP-1", "CR400AF-BG01-01", expected_version=0)
        self._publish_gen("SP-2", "CR400AF-BR12-09", expected_version=1)

        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "UPDATE depot_manifests SET summary_json = '{\"tampered\": true}' WHERE rowid = 1"
            )
            conn.commit()
        finally:
            conn.close()

        check = self.manifest.verify_ledger()
        self.assertFalse(check.chain_valid)
        self.assertEqual(check.broken_at_index, 0)

        cert = self.manifest.issue_proof_certificate()
        self.assertEqual(cert.audit_verdict, "INTEGRITY_ALERT")

    def test_certificate_reflects_active_tombstones_and_surviving_docs(self) -> None:
        """Proof certificate accurately reports total docs, surviving docs, and revoked drawings."""
        self._publish_gen("SP-1", "CR400AF-BG01-01", expected_version=0)
        self._publish_gen("SP-2", "CR400AF-BR12-09", expected_version=1)
        annul = self.annul_svc.apply_annulment_order(
            AnnulmentOrderRequest(
                order_id="ANNUL-CERT",
                issuer="chief",
                reason="废止",
                revoked_drawings=("CR400AF-BR12-09",),
                expected_version=2,
            )
        )
        self.manifest.record_annulment(annul)
        cert = self.manifest.issue_proof_certificate()
        self.assertEqual(cert.audit_verdict, "VERIFIED_ACTIVE")
        self.assertEqual(cert.doc_count, 2)
        self.assertEqual(cert.surviving_doc_count, 1)
        self.assertEqual(cert.revoked_drawings, ("CR400AF-BR12-09",))

    def test_format_certificate_renders_depot_fields(self) -> None:
        """Formatted certificate sheet includes depot ID, active generation, and audit verdict."""
        self._publish_gen("SP-1", "CR400AF-BG01-01", expected_version=0)
        cert = self.manifest.issue_proof_certificate()
        rendered = self.manifest.format_certificate(cert)
        self.assertIn("SH-EMU-DEPOT-02", rendered)
        self.assertIn("VERIFIED_ACTIVE", rendered)
        self.assertIn("有效", rendered)


if __name__ == "__main__":
    unittest.main()
