"""Unit tests for M3 generation_lock (covering TRAP-20 and TRAP-26)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spare_bom_index.bom_normalizer import BomNormalizerService, RawBomPartInput
from spare_bom_index.core.bom_store import BomStore, OptimisticLockConflictError, load_policy
from spare_bom_index.generation_lock import (
    GenerationLockService,
    SubstitutionCycleError,
    SubstitutionEdge,
)
from spare_bom_index.posting_builder import PostingBuilderService


class TestGenerationLock(unittest.TestCase):
    """Tests for BOM substitution cycle detection, optimistic CAS locking, and pointer switches."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.store = BomStore(Path(self.tmp_dir.name) / "lock_test.sqlite3")
        self.policy = load_policy()
        self.normalizer = BomNormalizerService(store=self.store)
        self.builder = PostingBuilderService(self.policy, normalizer=self.normalizer)
        self.lock_svc = GenerationLockService(self.store)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _build_snapshot(self, part_id: str, drawing_no: str):
        parts = [
            RawBomPartInput(
                part_id=part_id,
                drawing_no=drawing_no,
                part_name="测试转向架备件",
                spec_text="CRH380A 标准规格",
                subsystem="转向架系统",
                attributes={"vehicle_series": "CRH380A", "subsystem_code": "BOGIE"},
            )
        ]
        norm, alias_rep = self.normalizer.normalize_parts(parts, include_persisted_aliases=False)
        snap, _ = self.builder.build_incremental_snapshot(norm, alias_to_canonical=alias_rep.alias_to_canonical)
        return snap, alias_rep.alias_to_canonical

    def test_trap_20_detects_multi_hop_substitution_cycle_and_returns_path(self) -> None:
        """TRAP-20: cyclic BOM substitution graph is rejected with exact cycle path."""
        snap, alias_map = self._build_snapshot("SP-1", "CRH380A-BG09-01")
        cyclic_edges = [
            SubstitutionEdge("CRH380A-BG09-01", "CRH380A-BG09-02", "r1"),
            SubstitutionEdge("CRH380A-BG09-02", "CRH380A-BG09-03", "r2"),
            SubstitutionEdge("CRH380A-BG09-03", "CRH380A-BG09-01", "loop"),
        ]
        with self.assertRaises(SubstitutionCycleError) as ctx:
            self.lock_svc.commit_generation(
                changeset_id="CS-CYCLE",
                depot_id="DEPOT-1",
                operator="tester",
                description="cycle test",
                snapshot=snap,
                expected_version=0,
                substitutions=cyclic_edges,
                alias_map=alias_map,
            )
        self.assertEqual(
            ctx.exception.cycle_paths[0],
            ("CRH380A-BG09-01", "CRH380A-BG09-02", "CRH380A-BG09-03", "CRH380A-BG09-01"),
        )
        # Active generation remains untouched after rejection
        self.assertIsNone(self.lock_svc.get_lock_state().active_generation_id)
        self.assertEqual(self.lock_svc.get_lock_state().lock_version, 0)

    def test_trap_20_detects_cross_generation_cycle_and_self_loop(self) -> None:
        """TRAP-20: self-loops and edges closing a cycle with parent generation edges are blocked."""
        snap1, alias1 = self._build_snapshot("SP-1", "CRH380A-BG02-04")
        self.lock_svc.commit_generation(
            changeset_id="CS-1",
            depot_id="DEPOT-1",
            operator="tester",
            description="base",
            snapshot=snap1,
            expected_version=0,
            substitutions=[SubstitutionEdge("CRH380A-BG02-04", "CRH380A-BG02-04R1", "upgrade")],
            alias_map=alias1,
        )
        snap2, alias2 = self._build_snapshot("SP-2", "CRH380A-BG02-04R1")
        with self.assertRaises(SubstitutionCycleError):
            self.lock_svc.commit_generation(
                changeset_id="CS-2-CROSS-CYCLE",
                depot_id="DEPOT-1",
                operator="tester",
                description="cross-gen cycle",
                snapshot=snap2,
                expected_version=1,
                substitutions=[SubstitutionEdge("CRH380A-BG02-04R1", "CRH380A-BG02-04", "bad back edge")],
                alias_map=alias2,
            )
        self_loop_check = self.lock_svc.check_substitutions(
            [SubstitutionEdge("CRH380A-X1", "CRH380A-X1", "self")],
            include_active_edges=False,
        )
        self.assertFalse(self_loop_check.acyclic)
        self.assertEqual(self_loop_check.cycle_paths[0], ("CRH380A-X1", "CRH380A-X1"))

    def test_trap_26_optimistic_lock_rejects_stale_commit_version(self) -> None:
        """TRAP-26: committing with stale expected_version raises OptimisticLockConflictError."""
        snap1, alias1 = self._build_snapshot("SP-1", "CRH380A-BG01-01")
        r1 = self.lock_svc.commit_generation(
            changeset_id="CS-1",
            depot_id="DEPOT-1",
            operator="eng1",
            description="gen1",
            snapshot=snap1,
            expected_version=0,
            alias_map=alias1,
        )
        self.assertEqual(r1.new_lock_version, 1)

        snap2, alias2 = self._build_snapshot("SP-2", "CRH380A-BG02-04")
        with self.assertRaises(OptimisticLockConflictError) as ctx:
            self.lock_svc.commit_generation(
                changeset_id="CS-STALE",
                depot_id="DEPOT-1",
                operator="eng2",
                description="stale overwrite",
                snapshot=snap2,
                expected_version=0,
                alias_map=alias2,
            )
        self.assertEqual(ctx.exception.expected_version, 0)
        self.assertEqual(ctx.exception.actual_version, 1)
        self.assertEqual(self.lock_svc.get_lock_state().active_generation_id, r1.generation_id)

    def test_trap_26_optimistic_lock_rejects_stale_pointer_switch(self) -> None:
        """TRAP-26: generation pointer switch enforces expected_version CAS."""
        snap1, alias1 = self._build_snapshot("SP-1", "CRH380A-BG01-01")
        r1 = self.lock_svc.commit_generation(
            changeset_id="CS-1",
            depot_id="DEPOT-1",
            operator="eng1",
            description="gen1",
            snapshot=snap1,
            expected_version=0,
            alias_map=alias1,
        )
        snap2, alias2 = self._build_snapshot("SP-2", "CRH380A-BG02-04")
        r2 = self.lock_svc.commit_generation(
            changeset_id="CS-2",
            depot_id="DEPOT-1",
            operator="eng1",
            description="gen2",
            snapshot=snap2,
            expected_version=1,
            alias_map=alias2,
        )
        with self.assertRaises(OptimisticLockConflictError):
            self.lock_svc.switch_active_generation(
                target_generation_id=r1.generation_id,
                expected_version=1,
            )
        sw = self.lock_svc.switch_active_generation(
            target_generation_id=r1.generation_id,
            expected_version=2,
        )
        self.assertEqual(sw.active_generation_id, r1.generation_id)
        self.assertEqual(sw.previous_generation_id, r2.generation_id)
        self.assertEqual(sw.new_lock_version, 3)

    def test_resolve_acyclic_replacement_chain(self) -> None:
        """Acyclic multi-hop substitution chain resolves deterministically to terminal drawing."""
        snap, alias_map = self._build_snapshot("SP-1", "CRH380A-BG02-04")
        self.lock_svc.commit_generation(
            changeset_id="CS-CHAIN",
            depot_id="DEPOT-1",
            operator="eng1",
            description="chain",
            snapshot=snap,
            expected_version=0,
            substitutions=[
                SubstitutionEdge("CRH380A-BG02-04", "CRH380A-BG02-04R1", "step1"),
                SubstitutionEdge("CRH380A-BG02-04R1", "CRH380A-BG02-04R2", "step2"),
            ],
            alias_map=alias_map,
        )
        chain = self.lock_svc.resolve_replacement_chain("CRH380A-BG02-04")
        self.assertEqual(chain, ("CRH380A-BG02-04", "CRH380A-BG02-04R1", "CRH380A-BG02-04R2"))


if __name__ == "__main__":
    unittest.main()
