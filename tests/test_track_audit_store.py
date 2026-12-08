"""Unit tests for track_audit_store subpackage."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from rail_grinder_index.corridor_wal_db import CorridorWalDB
from rail_grinder_index.track_audit_store import AuditChainEntry, TrackAuditStoreService


class TestTrackAuditStore(unittest.TestCase):
    def test_hash_chain_records_and_verifies_integrity(self) -> None:
        store = TrackAuditStoreService(initial_config_hash="cfg-1")
        e1 = store.record_event("BOOTSTRAP", "gen-0", "cfg-1", {"count": 8})
        e2 = store.record_event("GEN_SWITCH", "gen-1", "cfg-2", {"from": "gen-0"})

        self.assertEqual(e2.prev_sha256, e1.entry_sha256)
        verify = store.verify_chain()
        self.assertTrue(verify.valid)
        self.assertEqual(verify.entry_count, 2)
        self.assertIsNone(verify.broken_seq)

    def test_tamper_detection_identifies_broken_sequence(self) -> None:
        store = TrackAuditStoreService(initial_config_hash="cfg-1")
        store.record_event("BOOTSTRAP", "gen-0", "cfg-1", {"k": 1})
        e2 = store.record_event("GEN_SWITCH", "gen-1", "cfg-2", {"k": 2})

        # Simulate direct tampering of entry payload without rehashing
        tampered = AuditChainEntry(
            chain_seq=e2.chain_seq,
            event_kind=e2.event_kind,
            gen_id=e2.gen_id,
            config_hash=e2.config_hash,
            prev_sha256=e2.prev_sha256,
            entry_sha256=e2.entry_sha256,
            detail={"k": 999},
            ts_utc=e2.ts_utc,
        )
        store._entries[1] = tampered
        verify = store.verify_chain()
        self.assertFalse(verify.valid)
        self.assertEqual(verify.broken_seq, 2)

    def test_snapshot_view_config_hash_cache_and_invalidation(self) -> None:
        store = TrackAuditStoreService(initial_config_hash="cfg-a")
        store.record_event("DELTA_INGEST", "gen-1", "cfg-a", {"accepted": 4})

        s1 = store.snapshot_view(config_hash="cfg-a", limit=10)
        s2 = store.snapshot_view(config_hash="cfg-a", limit=10)
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)

        cleared = store.invalidate_cache("cfg-b")
        self.assertEqual(cleared, 1)
        s3 = store.snapshot_view(config_hash="cfg-b", limit=10)
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.config_hash, "cfg-b")

    def test_atomic_temp_fsync_and_os_replace_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            export_path = Path(tmp) / "exports" / "audit.json"
            store = TrackAuditStoreService(initial_config_hash="cfg-exp")
            store.record_event("PUBLISH", "gen-1", "cfg-exp", {"slots": 6})
            res = store.export_json_atomic(export_path, config_hash="cfg-exp")

            self.assertTrue(res.written_to_disk)
            self.assertFalse(res.degraded)
            self.assertEqual(res.status_code, "OK")
            self.assertTrue(export_path.is_file())
            loaded = json.loads(export_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["entry_count"], 1)
            self.assertTrue(loaded["chain_valid"])
            tmp_leftovers = list(export_path.parent.glob(".audit_export_*.tmp"))
            self.assertEqual(tmp_leftovers, [])

    def test_unwritable_blocker_file_export_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("regular file blocking directory creation", encoding="utf-8")

            store = TrackAuditStoreService(initial_config_hash="cfg-deg")
            store.record_event("CATENARY_REVOKE", "gen-1", "cfg-deg", {"order": "CAT-1"})
            res = store.export_json_atomic(blocker / "nested.json", config_hash="cfg-deg")

            self.assertFalse(res.written_to_disk)
            self.assertTrue(res.degraded)
            self.assertEqual(res.status_code, "DEGRADED_UNWRITABLE_PATH")
            self.assertEqual(res.entry_count, 1)
            self.assertEqual(res.payload["entries"][0]["event_kind"], "CATENARY_REVOKE")

    def test_wal_db_persistence_hydrates_audit_chain_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "corridor.sqlite"
            wal1 = CorridorWalDB(db_path=db_path)
            s1 = TrackAuditStoreService(wal_db=wal1, initial_config_hash="cfg-w1")
            s1.record_event("BOOTSTRAP", "gen-0", "cfg-w1", {"n": 2})
            s1.record_event("GEN_SWITCH", "gen-1", "cfg-w2", {"n": 3})
            wal1.close()

            wal2 = CorridorWalDB(db_path=db_path)
            s2 = TrackAuditStoreService(wal_db=wal2, initial_config_hash="cfg-w2")
            verify = s2.verify_chain()
            wal2.close()
            self.assertTrue(verify.valid)
            self.assertEqual(verify.entry_count, 2)
