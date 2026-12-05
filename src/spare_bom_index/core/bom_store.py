"""SQLite WAL state store shared across BOM index generations, tombstones, cache, and ledgers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    """Return a UTC ISO-8601 timestamp with second precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_json_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over JSON-serializable structures."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load depot indexing/ranking policy JSON or fall back to built-in defaults."""
    default_policy: dict[str, Any] = {
        "depot_id": "BJ-EMU-DEPOT-01",
        "policy_version": "2026.12-r1",
        "bm25f": {
            "k1": 1.4,
            "field_weights": {
                "drawing_no": 3.6,
                "part_name": 2.2,
                "spec_text": 1.6,
                "subsystem": 1.4,
                "vendor_aliases": 2.8,
            },
            "field_b": {
                "drawing_no": 0.35,
                "part_name": 0.65,
                "spec_text": 0.75,
                "subsystem": 0.45,
                "vendor_aliases": 0.30,
            },
        },
        "attribute_weights": {
            "vehicle_series": 2.4,
            "subsystem_code": 2.0,
            "voltage_class": 1.5,
            "material_grade": 1.3,
            "safety_level": 1.8,
            "bogie_position": 1.4,
            "torque_bucket": 1.1,
        },
        "fusion": {
            "method": "rrf",
            "rrf_k": 40.0,
            "lexical_weight": 0.62,
            "attribute_weight": 0.38,
            "softmax_temperature": 1.0,
            "default_top_k": 10,
        },
        "drift_thresholds": {
            "max_recall_drop": 0.15,
            "max_ndcg_drop": 0.12,
            "require_zero_annulled_leakage": True,
        },
        "canonical_prefix_priority": ["CRH", "FXD", "CR400", "BJC", "TB"],
    }
    if policy_path is None:
        return default_policy
    path = Path(policy_path)
    if not path.is_file():
        return default_policy
    loaded = json.loads(path.read_text(encoding="utf-8"))
    merged = dict(default_policy)
    merged.update(loaded)
    return merged


class OptimisticLockConflictError(RuntimeError):
    """Raised when a generation commit or pointer switch uses a stale lock version."""

    def __init__(self, expected_version: int, actual_version: int, message: str = "") -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        detail = message or (
            f"Optimistic lock version mismatch: expected={expected_version}, actual={actual_version}"
        )
        super().__init__(detail)


@dataclass(frozen=True)
class ActiveLockState:
    """Snapshot of the active BOM generation pointer and optimistic lock version."""

    scope: str
    active_generation_id: str | None
    lock_version: int
    active_digest: str
    policy_digest: str
    updated_at: str


@dataclass(frozen=True)
class GenerationRecord:
    """Persisted metadata and snapshot payload for one immutable BOM index generation."""

    generation_id: str
    parent_generation_id: str | None
    changeset_id: str
    depot_id: str
    operator: str
    description: str
    lock_version: int
    index_digest: str
    policy_digest: str
    status: str
    doc_count: int
    payload: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class TombstoneRecord:
    """Drawing annulment tombstone persisted for a revoked canonical drawing code."""

    tombstone_id: str
    order_id: str
    canonical_drawing: str
    affected_part_ids: tuple[str, ...]
    effective_generation_id: str
    issuer: str
    reason: str
    revoked_at: str
    active: bool


@dataclass(frozen=True)
class ScopedRollbackResult:
    """Outcome of an ancestor-verified generation rollback with scoped tombstone retention."""

    previous_generation_id: str | None
    active_generation_id: str
    previous_lock_version: int
    new_lock_version: int
    active_digest: str
    policy_digest: str
    ancestor_chain_valid: bool
    switched: bool
    retained_tombstones: tuple[str, ...]
    released_tombstones: tuple[str, ...]
    stale_cache_purged: int
    updated_at: str


class BomStore:
    """Transactional SQLite WAL store for BOM generations, tombstones, cache, and manifests."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Provide an atomic BEGIN IMMEDIATE SQLite transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lock_state (
                    scope TEXT PRIMARY KEY,
                    active_generation_id TEXT,
                    lock_version INTEGER NOT NULL,
                    active_digest TEXT NOT NULL,
                    policy_digest TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS generations (
                    generation_id TEXT PRIMARY KEY,
                    parent_generation_id TEXT,
                    changeset_id TEXT NOT NULL,
                    depot_id TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    description TEXT NOT NULL,
                    lock_version INTEGER NOT NULL,
                    index_digest TEXT NOT NULL,
                    policy_digest TEXT NOT NULL,
                    status TEXT NOT NULL,
                    doc_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alias_equivalences (
                    alias_code TEXT PRIMARY KEY,
                    canonical_code TEXT NOT NULL,
                    group_hash TEXT NOT NULL,
                    updated_generation_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS substitution_edges (
                    generation_id TEXT NOT NULL,
                    source_drawing TEXT NOT NULL,
                    replacement_drawing TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY (generation_id, source_drawing, replacement_drawing)
                );

                CREATE TABLE IF NOT EXISTS annulment_tombstones (
                    tombstone_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    canonical_drawing TEXT NOT NULL,
                    affected_part_ids_json TEXT NOT NULL,
                    effective_generation_id TEXT NOT NULL,
                    issuer TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    revoked_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS retrieval_cache (
                    query_fingerprint TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL,
                    active_digest TEXT NOT NULL,
                    policy_digest TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS depot_manifests (
                    manifest_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    generation_id TEXT,
                    previous_generation_id TEXT,
                    lock_version INTEGER NOT NULL,
                    active_digest TEXT NOT NULL,
                    prev_proof_hash TEXT NOT NULL,
                    proof_hash TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
        finally:
            conn.close()

        with self.transaction() as tx:
            existing = tx.execute(
                "SELECT scope FROM lock_state WHERE scope = 'active_bom'"
            ).fetchone()
            if existing is None:
                tx.execute(
                    """
                    INSERT INTO lock_state (
                        scope, active_generation_id, lock_version, active_digest, policy_digest, updated_at
                    ) VALUES ('active_bom', NULL, 0, '', '', ?)
                    """,
                    (utc_now_iso(),),
                )

    def get_lock_state(self) -> ActiveLockState:
        """Read current active generation pointer and lock version."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM lock_state WHERE scope = 'active_bom'"
            ).fetchone()
            return ActiveLockState(
                scope=row["scope"],
                active_generation_id=row["active_generation_id"],
                lock_version=int(row["lock_version"]),
                active_digest=row["active_digest"],
                policy_digest=row["policy_digest"],
                updated_at=row["updated_at"],
            )
        finally:
            conn.close()

    def save_generation_atomic(
        self,
        *,
        generation_id: str,
        parent_generation_id: str | None,
        changeset_id: str,
        depot_id: str,
        operator: str,
        description: str,
        expected_version: int,
        index_digest: str,
        policy_digest: str,
        doc_count: int,
        payload: dict[str, Any],
        substitutions: list[dict[str, str]],
        alias_map: dict[str, str],
    ) -> tuple[GenerationRecord, ActiveLockState]:
        """Atomically persist a new generation and advance lock_version via optimistic CAS."""
        now = utc_now_iso()
        new_version = expected_version + 1
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.transaction() as conn:
            cur = conn.execute(
                "SELECT lock_version, active_generation_id FROM lock_state WHERE scope = 'active_bom'"
            ).fetchone()
            actual_version = int(cur["lock_version"])
            if actual_version != expected_version:
                raise OptimisticLockConflictError(expected_version, actual_version)

            active_tombstones = self._active_tombstone_drawings(conn)
            effective_digest = compute_json_digest(
                {
                    "generation_id": generation_id,
                    "index_digest": index_digest,
                    "policy_digest": policy_digest,
                    "tombstones": active_tombstones,
                }
            )

            if cur["active_generation_id"]:
                conn.execute(
                    "UPDATE generations SET status = 'SUPERSEDED' WHERE generation_id = ? AND status = 'ACTIVE'",
                    (cur["active_generation_id"],),
                )

            conn.execute(
                """
                INSERT INTO generations (
                    generation_id, parent_generation_id, changeset_id, depot_id, operator,
                    description, lock_version, index_digest, policy_digest, status,
                    doc_count, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                """,
                (
                    generation_id,
                    parent_generation_id,
                    changeset_id,
                    depot_id,
                    operator,
                    description,
                    new_version,
                    index_digest,
                    policy_digest,
                    doc_count,
                    payload_json,
                    now,
                ),
            )

            for edge in substitutions:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO substitution_edges (
                        generation_id, source_drawing, replacement_drawing, reason
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        generation_id,
                        edge["source_drawing"],
                        edge["replacement_drawing"],
                        edge.get("reason", ""),
                    ),
                )

            for alias_code, canonical_code in sorted(alias_map.items()):
                group_hash = hashlib.sha1(canonical_code.encode("utf-8")).hexdigest()[:12]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO alias_equivalences (
                        alias_code, canonical_code, group_hash, updated_generation_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (alias_code, canonical_code, group_hash, generation_id, now),
                )

            updated = conn.execute(
                """
                UPDATE lock_state
                SET active_generation_id = ?, lock_version = ?, active_digest = ?,
                    policy_digest = ?, updated_at = ?
                WHERE scope = 'active_bom' AND lock_version = ?
                """,
                (generation_id, new_version, effective_digest, policy_digest, now, expected_version),
            )
            if updated.rowcount != 1:
                raise OptimisticLockConflictError(expected_version, actual_version)

        record = GenerationRecord(
            generation_id=generation_id,
            parent_generation_id=parent_generation_id,
            changeset_id=changeset_id,
            depot_id=depot_id,
            operator=operator,
            description=description,
            lock_version=new_version,
            index_digest=index_digest,
            policy_digest=policy_digest,
            status="ACTIVE",
            doc_count=doc_count,
            payload=payload,
            created_at=now,
        )
        lock_state = ActiveLockState(
            scope="active_bom",
            active_generation_id=generation_id,
            lock_version=new_version,
            active_digest=effective_digest,
            policy_digest=policy_digest,
            updated_at=now,
        )
        return record, lock_state

    def switch_active_generation_atomic(
        self,
        *,
        target_generation_id: str,
        expected_version: int,
        mark_previous_status: str = "ROLLED_BACK",
        deactivate_newer_tombstones: bool = False,
    ) -> ActiveLockState:
        """Atomically switch active generation pointer with optimistic lock check."""
        now = utc_now_iso()
        new_version = expected_version + 1
        with self.transaction() as conn:
            cur = conn.execute(
                "SELECT lock_version, active_generation_id FROM lock_state WHERE scope = 'active_bom'"
            ).fetchone()
            actual_version = int(cur["lock_version"])
            if actual_version != expected_version:
                raise OptimisticLockConflictError(expected_version, actual_version)

            target = conn.execute(
                "SELECT generation_id, index_digest, policy_digest, lock_version FROM generations WHERE generation_id = ?",
                (target_generation_id,),
            ).fetchone()
            if target is None:
                raise ValueError(f"Target generation does not exist: {target_generation_id}")

            prev_gen = cur["active_generation_id"]
            if prev_gen and prev_gen != target_generation_id:
                conn.execute(
                    "UPDATE generations SET status = ? WHERE generation_id = ?",
                    (mark_previous_status, prev_gen),
                )
            conn.execute(
                "UPDATE generations SET status = 'ACTIVE' WHERE generation_id = ?",
                (target_generation_id,),
            )

            if deactivate_newer_tombstones:
                target_lock_v = int(target["lock_version"])
                newer_gens = [
                    r["generation_id"]
                    for r in conn.execute(
                        "SELECT generation_id FROM generations WHERE lock_version > ?",
                        (target_lock_v,),
                    ).fetchall()
                ]
                for ng in newer_gens:
                    conn.execute(
                        "UPDATE annulment_tombstones SET active = 0 WHERE effective_generation_id = ?",
                        (ng,),
                    )

            active_tombstones = self._active_tombstone_drawings(conn)
            effective_digest = compute_json_digest(
                {
                    "generation_id": target_generation_id,
                    "index_digest": target["index_digest"],
                    "policy_digest": target["policy_digest"],
                    "tombstones": active_tombstones,
                }
            )
            updated = conn.execute(
                """
                UPDATE lock_state
                SET active_generation_id = ?, lock_version = ?, active_digest = ?,
                    policy_digest = ?, updated_at = ?
                WHERE scope = 'active_bom' AND lock_version = ?
                """,
                (
                    target_generation_id,
                    new_version,
                    effective_digest,
                    target["policy_digest"],
                    now,
                    expected_version,
                ),
            )
            if updated.rowcount != 1:
                raise OptimisticLockConflictError(expected_version, actual_version)

        return ActiveLockState(
            scope="active_bom",
            active_generation_id=target_generation_id,
            lock_version=new_version,
            active_digest=effective_digest,
            policy_digest=target["policy_digest"],
            updated_at=now,
        )

    @staticmethod
    def _generation_row_scoped_drawings(row: sqlite3.Row) -> list[str]:
        """Extract every drawing code physically present in a persisted generation snapshot."""
        payload = json.loads(row["payload_json"])
        scoped: set[str] = set()
        for doc in payload.get("documents", {}).values():
            for key in ("canonical_drawing_code", "normalized_drawing_code"):
                code = str(doc.get(key, "")).strip().upper()
                if code:
                    scoped.add(code)
            for alias in doc.get("vendor_aliases", []):
                code = str(alias).strip().upper()
                if code:
                    scoped.add(code)
        return sorted(scoped)

    def rollback_active_generation_scoped(
        self,
        *,
        target_generation_id: str,
        expected_version: int,
        mark_previous_status: str = "ROLLED_BACK",
    ) -> ScopedRollbackResult:
        """Atomically roll back to a target generation under strict ancestor-chain validation.

        Tombstones whose canonical drawing physically exists inside the target snapshot are
        always retained active — hazard tombstones inside the target generation can never be
        unsealed by a rollback. Only tombstones for drawings absent from the target snapshot
        (high-generation-only revocations) are released, so they cannot over-block the
        rolled-back catalog or distort its substitution ranking.
        """
        now = utc_now_iso()
        new_version = expected_version + 1
        with self.transaction() as conn:
            cur = conn.execute(
                "SELECT lock_version, active_generation_id FROM lock_state WHERE scope = 'active_bom'"
            ).fetchone()
            actual_version = int(cur["lock_version"])
            if actual_version != expected_version:
                raise OptimisticLockConflictError(expected_version, actual_version)

            current_generation_id = cur["active_generation_id"]
            target = conn.execute(
                "SELECT * FROM generations WHERE generation_id = ?",
                (target_generation_id,),
            ).fetchone()
            if target is None:
                raise ValueError(f"Target generation does not exist: {target_generation_id}")

            # Strict ancestor-chain validation walked entirely inside the write transaction.
            ancestor_valid = False
            cursor_id = current_generation_id
            seen: set[str] = set()
            while cursor_id and cursor_id not in seen:
                if cursor_id == target_generation_id:
                    ancestor_valid = True
                    break
                seen.add(cursor_id)
                row = conn.execute(
                    "SELECT parent_generation_id FROM generations WHERE generation_id = ?",
                    (cursor_id,),
                ).fetchone()
                if row is None:
                    break
                cursor_id = row["parent_generation_id"]

            if not ancestor_valid:
                # Refuse the switch: keep the original generation, lock version, and all tombstones.
                state_row = conn.execute(
                    "SELECT * FROM lock_state WHERE scope = 'active_bom'"
                ).fetchone()
                active_drawings = self._active_tombstone_drawings(conn)
                return ScopedRollbackResult(
                    previous_generation_id=current_generation_id,
                    active_generation_id=current_generation_id or target_generation_id,
                    previous_lock_version=expected_version,
                    new_lock_version=expected_version,
                    active_digest=state_row["active_digest"],
                    policy_digest=state_row["policy_digest"],
                    ancestor_chain_valid=False,
                    switched=False,
                    retained_tombstones=tuple(active_drawings),
                    released_tombstones=(),
                    stale_cache_purged=0,
                    updated_at=now,
                )

            prev_gen = current_generation_id
            if prev_gen and prev_gen != target_generation_id:
                conn.execute(
                    "UPDATE generations SET status = ? WHERE generation_id = ?",
                    (mark_previous_status, prev_gen),
                )
            conn.execute(
                "UPDATE generations SET status = 'ACTIVE' WHERE generation_id = ?",
                (target_generation_id,),
            )

            scoped_drawings = set(self._generation_row_scoped_drawings(target))
            active_rows = conn.execute(
                "SELECT DISTINCT canonical_drawing FROM annulment_tombstones WHERE active = 1"
            ).fetchall()
            active_drawings = [r["canonical_drawing"] for r in active_rows]
            retained = sorted(d for d in active_drawings if d in scoped_drawings)
            released = sorted(d for d in active_drawings if d not in scoped_drawings)
            if released:
                conn.executemany(
                    "UPDATE annulment_tombstones SET active = 0 WHERE canonical_drawing = ? AND active = 1",
                    [(d,) for d in released],
                )

            active_tombstones = self._active_tombstone_drawings(conn)
            effective_digest = compute_json_digest(
                {
                    "generation_id": target_generation_id,
                    "index_digest": target["index_digest"],
                    "policy_digest": target["policy_digest"],
                    "tombstones": active_tombstones,
                }
            )
            updated = conn.execute(
                """
                UPDATE lock_state
                SET active_generation_id = ?, lock_version = ?, active_digest = ?,
                    policy_digest = ?, updated_at = ?
                WHERE scope = 'active_bom' AND lock_version = ?
                """,
                (
                    target_generation_id,
                    new_version,
                    effective_digest,
                    target["policy_digest"],
                    now,
                    expected_version,
                ),
            )
            if updated.rowcount != 1:
                raise OptimisticLockConflictError(expected_version, actual_version)

        purged = self.purge_stale_cache(
            target_generation_id,
            effective_digest,
            target["policy_digest"],
        )
        return ScopedRollbackResult(
            previous_generation_id=prev_gen,
            active_generation_id=target_generation_id,
            previous_lock_version=expected_version,
            new_lock_version=new_version,
            active_digest=effective_digest,
            policy_digest=target["policy_digest"],
            ancestor_chain_valid=True,
            switched=True,
            retained_tombstones=tuple(retained),
            released_tombstones=tuple(released),
            stale_cache_purged=purged,
            updated_at=now,
        )

    def write_tombstones_atomic(
        self,
        *,
        order_id: str,
        expected_version: int,
        issuer: str,
        reason: str,
        entries: list[tuple[str, list[str]]],
    ) -> tuple[list[TombstoneRecord], ActiveLockState]:
        """Atomically record drawing annulment tombstones and bump active_digest & lock_version."""
        now = utc_now_iso()
        new_version = expected_version + 1
        created: list[TombstoneRecord] = []
        with self.transaction() as conn:
            cur = conn.execute(
                "SELECT lock_version, active_generation_id, policy_digest FROM lock_state WHERE scope = 'active_bom'"
            ).fetchone()
            actual_version = int(cur["lock_version"])
            if actual_version != expected_version:
                raise OptimisticLockConflictError(expected_version, actual_version)
            active_gen = cur["active_generation_id"]
            if not active_gen:
                raise ValueError("No active generation exists to annul drawings against")

            gen_row = conn.execute(
                "SELECT index_digest, policy_digest FROM generations WHERE generation_id = ?",
                (active_gen,),
            ).fetchone()

            for canonical_drawing, affected_parts in entries:
                tid = f"TMB-{hashlib.sha1(f'{order_id}:{canonical_drawing}'.encode('utf-8')).hexdigest()[:12]}"
                parts_sorted = sorted(set(affected_parts))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO annulment_tombstones (
                        tombstone_id, order_id, canonical_drawing, affected_part_ids_json,
                        effective_generation_id, issuer, reason, revoked_at, active
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        tid,
                        order_id,
                        canonical_drawing,
                        json.dumps(parts_sorted, ensure_ascii=False),
                        active_gen,
                        issuer,
                        reason,
                        now,
                    ),
                )
                created.append(
                    TombstoneRecord(
                        tombstone_id=tid,
                        order_id=order_id,
                        canonical_drawing=canonical_drawing,
                        affected_part_ids=tuple(parts_sorted),
                        effective_generation_id=active_gen,
                        issuer=issuer,
                        reason=reason,
                        revoked_at=now,
                        active=True,
                    )
                )

            active_tombstones = self._active_tombstone_drawings(conn)
            effective_digest = compute_json_digest(
                {
                    "generation_id": active_gen,
                    "index_digest": gen_row["index_digest"],
                    "policy_digest": gen_row["policy_digest"],
                    "tombstones": active_tombstones,
                }
            )
            updated = conn.execute(
                """
                UPDATE lock_state
                SET lock_version = ?, active_digest = ?, updated_at = ?
                WHERE scope = 'active_bom' AND lock_version = ?
                """,
                (new_version, effective_digest, now, expected_version),
            )
            if updated.rowcount != 1:
                raise OptimisticLockConflictError(expected_version, actual_version)

            lock_state = ActiveLockState(
                scope="active_bom",
                active_generation_id=active_gen,
                lock_version=new_version,
                active_digest=effective_digest,
                policy_digest=gen_row["policy_digest"],
                updated_at=now,
            )
        return created, lock_state

    def _active_tombstone_drawings(self, conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT DISTINCT canonical_drawing FROM annulment_tombstones WHERE active = 1 ORDER BY canonical_drawing"
        ).fetchall()
        return [r["canonical_drawing"] for r in rows]

    def get_generation(self, generation_id: str) -> GenerationRecord | None:
        """Fetch one generation snapshot by identifier."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_generation(row)
        finally:
            conn.close()

    def list_generations(self) -> list[GenerationRecord]:
        """List all persisted generations ordered chronologically by lock_version."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM generations ORDER BY lock_version ASC, created_at ASC"
            ).fetchall()
            return [self._row_to_generation(r) for r in rows]
        finally:
            conn.close()

    def _row_to_generation(self, row: sqlite3.Row) -> GenerationRecord:
        return GenerationRecord(
            generation_id=row["generation_id"],
            parent_generation_id=row["parent_generation_id"],
            changeset_id=row["changeset_id"],
            depot_id=row["depot_id"],
            operator=row["operator"],
            description=row["description"],
            lock_version=int(row["lock_version"]),
            index_digest=row["index_digest"],
            policy_digest=row["policy_digest"],
            status=row["status"],
            doc_count=int(row["doc_count"]),
            payload=json.loads(row["payload_json"]),
            created_at=row["created_at"],
        )

    def list_active_tombstones(self) -> list[TombstoneRecord]:
        """Return all currently active drawing annulment tombstones."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM annulment_tombstones WHERE active = 1 ORDER BY canonical_drawing ASC"
            ).fetchall()
            return [
                TombstoneRecord(
                    tombstone_id=r["tombstone_id"],
                    order_id=r["order_id"],
                    canonical_drawing=r["canonical_drawing"],
                    affected_part_ids=tuple(json.loads(r["affected_part_ids_json"])),
                    effective_generation_id=r["effective_generation_id"],
                    issuer=r["issuer"],
                    reason=r["reason"],
                    revoked_at=r["revoked_at"],
                    active=bool(r["active"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def get_alias_map(self) -> dict[str, str]:
        """Load the full persisted alias -> canonical drawing equivalence map."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT alias_code, canonical_code FROM alias_equivalences ORDER BY alias_code ASC"
            ).fetchall()
            return {r["alias_code"]: r["canonical_code"] for r in rows}
        finally:
            conn.close()

    def list_substitution_edges(self, generation_id: str) -> list[dict[str, str]]:
        """List persisted substitution edges for a given generation."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT source_drawing, replacement_drawing, reason
                FROM substitution_edges
                WHERE generation_id = ?
                ORDER BY source_drawing ASC, replacement_drawing ASC
                """,
                (generation_id,),
            ).fetchall()
            return [
                {
                    "source_drawing": r["source_drawing"],
                    "replacement_drawing": r["replacement_drawing"],
                    "reason": r["reason"],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def get_cached_query(self, query_fingerprint: str) -> dict[str, Any] | None:
        """Retrieve a cached query entry regardless of freshness so caller can audit staleness."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM retrieval_cache WHERE query_fingerprint = ?",
                (query_fingerprint,),
            ).fetchone()
            if row is None:
                return None
            return {
                "query_fingerprint": row["query_fingerprint"],
                "generation_id": row["generation_id"],
                "active_digest": row["active_digest"],
                "policy_digest": row["policy_digest"],
                "response": json.loads(row["response_json"]),
                "hit_count": int(row["hit_count"]),
                "created_at": row["created_at"],
            }
        finally:
            conn.close()

    def list_cached_queries(self) -> list[dict[str, Any]]:
        """List all cached query entries for drift/staleness verification."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM retrieval_cache ORDER BY created_at ASC"
            ).fetchall()
            return [
                {
                    "query_fingerprint": r["query_fingerprint"],
                    "generation_id": r["generation_id"],
                    "active_digest": r["active_digest"],
                    "policy_digest": r["policy_digest"],
                    "response": json.loads(r["response_json"]),
                    "hit_count": int(r["hit_count"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def put_cached_query(
        self,
        *,
        query_fingerprint: str,
        generation_id: str,
        active_digest: str,
        policy_digest: str,
        response: dict[str, Any],
    ) -> None:
        """Store or overwrite a retrieval cache entry bound to active generation & digests."""
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO retrieval_cache (
                    query_fingerprint, generation_id, active_digest, policy_digest,
                    response_json, hit_count, created_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    query_fingerprint,
                    generation_id,
                    active_digest,
                    policy_digest,
                    json.dumps(response, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )

    def increment_cache_hit(self, query_fingerprint: str) -> None:
        """Increment hit counter for a verified fresh cache entry."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE retrieval_cache SET hit_count = hit_count + 1 WHERE query_fingerprint = ?",
                (query_fingerprint,),
            )

    def purge_stale_cache(self, active_generation_id: str | None, active_digest: str, policy_digest: str) -> int:
        """Delete cache entries whose generation or digest differs from the active state."""
        with self.transaction() as conn:
            cur = conn.execute(
                """
                DELETE FROM retrieval_cache
                WHERE generation_id != ? OR active_digest != ? OR policy_digest != ?
                """,
                (active_generation_id or "", active_digest, policy_digest),
            )
            return int(cur.rowcount)

    def append_manifest_entry(
        self,
        *,
        manifest_id: str,
        event_type: str,
        generation_id: str | None,
        previous_generation_id: str | None,
        lock_version: int,
        active_digest: str,
        summary: dict[str, Any],
    ) -> dict[str, Any]:
        """Append a hash-chained depot manifest record in SQLite."""
        now = utc_now_iso()
        with self.transaction() as conn:
            prev = conn.execute(
                "SELECT proof_hash FROM depot_manifests ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            prev_hash = prev["proof_hash"] if prev is not None else "GENESIS"
            proof_payload = {
                "manifest_id": manifest_id,
                "event_type": event_type,
                "generation_id": generation_id,
                "previous_generation_id": previous_generation_id,
                "lock_version": lock_version,
                "active_digest": active_digest,
                "prev_proof_hash": prev_hash,
                "summary": summary,
            }
            proof_hash = compute_json_digest(proof_payload)
            conn.execute(
                """
                INSERT INTO depot_manifests (
                    manifest_id, event_type, generation_id, previous_generation_id,
                    lock_version, active_digest, prev_proof_hash, proof_hash,
                    summary_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    manifest_id,
                    event_type,
                    generation_id,
                    previous_generation_id,
                    lock_version,
                    active_digest,
                    prev_hash,
                    proof_hash,
                    json.dumps(summary, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
        return {
            "manifest_id": manifest_id,
            "event_type": event_type,
            "generation_id": generation_id,
            "previous_generation_id": previous_generation_id,
            "lock_version": lock_version,
            "active_digest": active_digest,
            "prev_proof_hash": prev_hash,
            "proof_hash": proof_hash,
            "summary": summary,
            "created_at": now,
        }

    def list_manifests(self) -> list[dict[str, Any]]:
        """Return the entire hash-chained depot manifest ledger in insertion order."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM depot_manifests ORDER BY rowid ASC"
            ).fetchall()
            return [
                {
                    "manifest_id": r["manifest_id"],
                    "event_type": r["event_type"],
                    "generation_id": r["generation_id"],
                    "previous_generation_id": r["previous_generation_id"],
                    "lock_version": int(r["lock_version"]),
                    "active_digest": r["active_digest"],
                    "prev_proof_hash": r["prev_proof_hash"],
                    "proof_hash": r["proof_hash"],
                    "summary": json.loads(r["summary_json"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        finally:
            conn.close()
