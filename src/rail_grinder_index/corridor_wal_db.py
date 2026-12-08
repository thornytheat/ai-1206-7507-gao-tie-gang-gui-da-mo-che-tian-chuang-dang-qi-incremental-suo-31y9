"""SQLite WAL state persistence and optimistic generation lock store."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class GenerationLockState:
    active_gen_id: str
    gen_version: int
    config_digest: str
    switched_utc: str
    reason_note: str
    degraded_storage: bool = False
    storage_status: str = "OK"


class CorridorWalDB:
    """Manages SQLite WAL generation lock, tombstone ledger, and audit chain."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        initial_gen_id: str = "gen-20261206-00",
        initial_config_digest: str = "init-digest",
    ) -> None:
        self.requested_path = str(db_path)
        self.degraded_storage = False
        self.storage_status = "OK"
        self.degraded_reason = ""
        self._conn = self._open_connection(self.requested_path)
        self._init_schema(initial_gen_id, initial_config_digest)

    def _open_connection(self, requested_path: str) -> sqlite3.Connection:
        if requested_path == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        target = Path(requested_path)
        try:
            for ancestor in [target.parent, *target.parent.parents]:
                if ancestor.exists() and ancestor.is_file():
                    raise OSError(f"Parent path blocked by regular file: {ancestor}")
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=3000;")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.degraded_storage = True
            self.storage_status = "DEGRADED_UNWRITABLE_PATH"
            self.degraded_reason = str(exc)
            mem_conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            mem_conn.row_factory = sqlite3.Row
            return mem_conn

    def _init_schema(self, initial_gen_id: str, initial_config_digest: str) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS corridor_gen_lock (
                lock_slot INTEGER PRIMARY KEY CHECK (lock_slot = 1),
                active_gen_id TEXT NOT NULL,
                gen_version INTEGER NOT NULL,
                config_digest TEXT NOT NULL,
                switched_utc TEXT NOT NULL,
                reason_note TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS corridor_gen_history (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                gen_id TEXT NOT NULL,
                gen_version INTEGER NOT NULL,
                config_digest TEXT NOT NULL,
                action_kind TEXT NOT NULL,
                actor_unit TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                recorded_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS corridor_tombstone_log (
                tombstone_id TEXT PRIMARY KEY,
                corridor_code TEXT NOT NULL,
                outage_start_utc TEXT NOT NULL,
                outage_end_utc TEXT NOT NULL,
                gen_id TEXT NOT NULL,
                active_flag INTEGER NOT NULL,
                reason_note TEXT NOT NULL,
                created_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS corridor_audit_chain (
                chain_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_kind TEXT NOT NULL,
                gen_id TEXT NOT NULL,
                config_digest TEXT NOT NULL,
                prev_sha256 TEXT NOT NULL,
                entry_sha256 TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                ts_utc TEXT NOT NULL
            );
            """
        )
        row = self._conn.execute(
            "SELECT active_gen_id FROM corridor_gen_lock WHERE lock_slot = 1"
        ).fetchone()
        if row is None:
            now = utc_now_iso()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO corridor_gen_lock (
                        lock_slot, active_gen_id, gen_version, config_digest, switched_utc, reason_note
                    ) VALUES (1, ?, 1, ?, ?, ?)
                    """,
                    (initial_gen_id, initial_config_digest, now, "bootstrap"),
                )
                self._conn.execute(
                    """
                    INSERT INTO corridor_gen_history (
                        gen_id, gen_version, config_digest, action_kind, actor_unit, payload_json, recorded_utc
                    ) VALUES (?, 1, ?, 'BOOTSTRAP', 'system', '{}', ?)
                    """,
                    (initial_gen_id, initial_config_digest, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        self._conn.close()

    def current_generation(self) -> GenerationLockState:
        row = self._conn.execute(
            "SELECT active_gen_id, gen_version, config_digest, switched_utc, reason_note "
            "FROM corridor_gen_lock WHERE lock_slot = 1"
        ).fetchone()
        assert row is not None
        return GenerationLockState(
            active_gen_id=str(row["active_gen_id"]),
            gen_version=int(row["gen_version"]),
            config_digest=str(row["config_digest"]),
            switched_utc=str(row["switched_utc"]),
            reason_note=str(row["reason_note"]),
            degraded_storage=self.degraded_storage,
            storage_status=self.storage_status,
        )

    def commit_generation_transition(
        self,
        target_gen_id: str,
        expected_version: int,
        config_digest: str,
        action_kind: str,
        actor_unit: str,
        reason_note: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, GenerationLockState, str]:
        now = utc_now_iso()
        serialized = json.dumps(payload or {}, sort_keys=True, ensure_ascii=False)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if action_kind == "ROLLBACK":
                prior = self._conn.execute(
                    "SELECT seq_id FROM corridor_gen_history WHERE gen_id = ? LIMIT 1",
                    (target_gen_id,),
                ).fetchone()
                if prior is None:
                    self._conn.execute("ROLLBACK")
                    return False, self.current_generation(), "UNKNOWN_TARGET_GENERATION"

            cur = self._conn.execute(
                """
                UPDATE corridor_gen_lock
                SET active_gen_id = ?,
                    gen_version = gen_version + 1,
                    config_digest = ?,
                    switched_utc = ?,
                    reason_note = ?
                WHERE lock_slot = 1 AND gen_version = ?
                """,
                (target_gen_id, config_digest, now, reason_note, int(expected_version)),
            )
            if cur.rowcount != 1:
                self._conn.execute("ROLLBACK")
                return False, self.current_generation(), "STALE_GEN_VERSION_CONFLICT"

            new_ver = int(expected_version) + 1
            self._conn.execute(
                """
                INSERT INTO corridor_gen_history (
                    gen_id, gen_version, config_digest, action_kind, actor_unit, payload_json, recorded_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (target_gen_id, new_ver, config_digest, action_kind, actor_unit, serialized, now),
            )
            self._conn.execute("COMMIT")
            return True, self.current_generation(), "OK"
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def list_generation_history(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT seq_id, gen_id, gen_version, config_digest, action_kind, actor_unit, payload_json, recorded_utc "
            "FROM corridor_gen_history ORDER BY seq_id ASC"
        ).fetchall()
        return [
            {
                "seq_id": int(r["seq_id"]),
                "gen_id": str(r["gen_id"]),
                "gen_version": int(r["gen_version"]),
                "config_digest": str(r["config_digest"]),
                "action_kind": str(r["action_kind"]),
                "actor_unit": str(r["actor_unit"]),
                "payload": json.loads(str(r["payload_json"])),
                "recorded_utc": str(r["recorded_utc"]),
            }
            for r in rows
        ]

    def upsert_tombstone(
        self,
        tombstone_id: str,
        corridor_code: str,
        outage_start_utc: str,
        outage_end_utc: str,
        gen_id: str,
        active_flag: bool,
        reason_note: str,
    ) -> None:
        now = utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                INSERT INTO corridor_tombstone_log (
                    tombstone_id, corridor_code, outage_start_utc, outage_end_utc,
                    gen_id, active_flag, reason_note, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tombstone_id) DO UPDATE SET
                    active_flag = excluded.active_flag,
                    gen_id = excluded.gen_id,
                    reason_note = excluded.reason_note
                """,
                (
                    tombstone_id,
                    corridor_code,
                    outage_start_utc,
                    outage_end_utc,
                    gen_id,
                    1 if active_flag else 0,
                    reason_note,
                    now,
                ),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def append_audit_row(
        self,
        event_kind: str,
        gen_id: str,
        config_digest: str,
        prev_sha256: str,
        entry_sha256: str,
        detail: dict[str, Any],
        ts_utc: str,
    ) -> int:
        detail_json = json.dumps(detail, sort_keys=True, ensure_ascii=False)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = self._conn.execute(
                """
                INSERT INTO corridor_audit_chain (
                    event_kind, gen_id, config_digest, prev_sha256, entry_sha256, detail_json, ts_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (event_kind, gen_id, config_digest, prev_sha256, entry_sha256, detail_json, ts_utc),
            )
            self._conn.execute("COMMIT")
            return int(cur.lastrowid or 0)
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def fetch_audit_rows(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT chain_seq, event_kind, gen_id, config_digest, prev_sha256, entry_sha256, detail_json, ts_utc "
            "FROM corridor_audit_chain ORDER BY chain_seq ASC"
        ).fetchall()
        return [
            {
                "chain_seq": int(r["chain_seq"]),
                "event_kind": str(r["event_kind"]),
                "gen_id": str(r["gen_id"]),
                "config_digest": str(r["config_digest"]),
                "prev_sha256": str(r["prev_sha256"]),
                "entry_sha256": str(r["entry_sha256"]),
                "detail": json.loads(str(r["detail_json"])),
                "ts_utc": str(r["ts_utc"]),
            }
            for r in rows
        ]
