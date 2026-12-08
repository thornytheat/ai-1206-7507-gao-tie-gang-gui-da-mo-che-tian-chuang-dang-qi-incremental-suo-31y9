"""Unit tests for grinder_gen_controller subpackage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rail_grinder_index.catenary_revoker import CatenaryRevokerService, UtcHalfOpenWindow
from rail_grinder_index.corridor_wal_db import CorridorWalDB
from rail_grinder_index.grinder_delta_ingestor.contracts import SkylightSlotRecord
from rail_grinder_index.grinder_gen_controller import (
    GenerationRollbackCommand,
    GenerationSwitchCommand,
    GrinderGenControllerService,
    PipelineCycleError,
    compute_config_hash,
    validate_stage_dag,
)
from rail_grinder_index.km_corridor_inv_idx import CorridorPostingsQuery, KmCorridorIndexService
from rail_grinder_index.skylight_slot_retriever import (
    SkylightSlotRetrieverService,
    SlotSearchRequest,
)
from rail_grinder_index.track_audit_store import TrackAuditStoreService


def _slot_record(sid: str = "SL-G1") -> SkylightSlotRecord:
    return SkylightSlotRecord(
        slot_id=sid,
        sequence_no=1,
        line_code="JH-HSR",
        start_station="BJN",
        end_station="TJN",
        km_start=10.0,
        km_end=25.0,
        rail_profile="60kg",
        stone_count=48,
        in_tunnel=False,
        grind_passes=4,
        window_start_utc="2026-12-07T00:00:00Z",
        window_end_utc="2026-12-07T02:00:00Z",
        curve_turnout_tags=("turnout_18",),
        base_priority=0.85,
        exposure_position=1,
    )


class TestGrinderGenController(unittest.TestCase):
    def _build_cluster(self, db_path: str | Path = ":memory:"):
        rev = CatenaryRevokerService()
        policy = {"policy_version": "1.0", "rrf_k": 60}
        init_hash = compute_config_hash(policy, "gen-0", 1, rev.tombstone_digest())
        wal = CorridorWalDB(db_path=db_path, initial_gen_id="gen-0", initial_config_digest=init_hash)
        idx = KmCorridorIndexService(initial_config_hash=init_hash)
        idx.append_delta_segment([_slot_record()])
        ret = SkylightSlotRetrieverService(idx, rev, initial_config_hash=init_hash)
        aud = TrackAuditStoreService(wal_db=wal, initial_config_hash=init_hash)
        ctrl = GrinderGenControllerService(
            wal_db=wal,
            index_service=idx,
            retriever_service=ret,
            audit_service=aud,
            revoker_service=rev,
            policy_dict=policy,
        )
        return wal, idx, ret, aud, rev, ctrl

    def test_stale_expected_version_rejected_without_mutation(self) -> None:
        wal, idx, ret, aud, _, ctrl = self._build_cluster()
        try:
            ok_res = ctrl.switch_generation(GenerationSwitchCommand("gen-1", expected_version=1))
            self.assertTrue(ok_res.committed)
            self.assertEqual(ok_res.gen_version, 2)

            stale_res = ctrl.switch_generation(GenerationSwitchCommand("gen-stale", expected_version=1))
            self.assertFalse(stale_res.committed)
            self.assertEqual(stale_res.status_code, "STALE_GEN_VERSION_CONFLICT")
            self.assertEqual(stale_res.active_gen_id, "gen-1")
            self.assertEqual(stale_res.gen_version, 2)
            self.assertEqual(idx.active_config_hash, ok_res.config_hash)
            self.assertEqual(ret.active_config_hash, ok_res.config_hash)
            self.assertEqual(aud.active_config_hash, ok_res.config_hash)
        finally:
            wal.close()

    def test_switch_and_rollback_broadcast_invalidation_to_three_modules(self) -> None:
        wal, idx, ret, aud, rev, ctrl = self._build_cluster()
        try:
            q_idx = CorridorPostingsQuery(km_start=0.0, km_end=50.0)
            q_ret = SlotSearchRequest(km_start=0.0, km_end=50.0)
            _ = idx.query_inverted(q_idx, config_hash=idx.active_config_hash)
            _ = ret.retrieve(q_ret, config_hash=ret.active_config_hash)
            _ = aud.snapshot_view(config_hash=aud.active_config_hash)

            inv_before = (idx.invalidation_events, ret.invalidation_events, aud.invalidation_events)

            sw = ctrl.switch_generation(GenerationSwitchCommand("gen-2", expected_version=1))
            self.assertTrue(sw.committed)
            self.assertEqual(
                sw.invalidated_modules,
                ("km_corridor_inv_idx", "skylight_slot_retriever", "track_audit_store"),
            )
            self.assertEqual(idx.active_config_hash, sw.config_hash)
            self.assertEqual(ret.active_config_hash, sw.config_hash)
            self.assertEqual(aud.active_config_hash, sw.config_hash)
            self.assertGreater(idx.invalidation_events, inv_before[0])
            self.assertGreater(ret.invalidation_events, inv_before[1])
            self.assertGreater(aud.invalidation_events, inv_before[2])

            # Warm caches under gen-2 then revoke and rollback to gen-0
            _ = ret.retrieve(q_ret, config_hash=sw.config_hash)
            rev.apply_revocation_order(
                "CAT-1",
                "JH-HSR",
                "2026-12-07T00:00:00Z",
                "2026-12-07T02:00:00Z",
                [UtcHalfOpenWindow("SL-G1", "JH-HSR", "2026-12-07T00:00:00Z", "2026-12-07T02:00:00Z")],
            )
            rb = ctrl.rollback_generation(
                GenerationRollbackCommand("gen-0", expected_version=sw.gen_version, restore_catenary=True)
            )
            self.assertTrue(rb.committed)
            self.assertEqual(rb.active_gen_id, "gen-0")
            self.assertEqual(rev.active_tombstones(), ())
            self.assertFalse(ret.retrieve(q_ret, config_hash=rb.config_hash).cache_hit)
        finally:
            wal.close()

    def test_policy_update_rotates_config_hash_and_invalidates_downstream(self) -> None:
        wal, idx, ret, aud, _, ctrl = self._build_cluster()
        try:
            old_hash = idx.active_config_hash
            upd = ctrl.update_policy_and_broadcast({"rrf_k": 45}, expected_version=1)
            self.assertTrue(upd.committed)
            self.assertNotEqual(upd.config_hash, old_hash)
            self.assertEqual(ret.active_config_hash, upd.config_hash)
            self.assertEqual(aud.active_config_hash, upd.config_hash)
        finally:
            wal.close()

    def test_unknown_rollback_target_rejected(self) -> None:
        wal, _, _, _, _, ctrl = self._build_cluster()
        try:
            res = ctrl.rollback_generation(GenerationRollbackCommand("gen-missing", expected_version=1))
            self.assertFalse(res.committed)
            self.assertEqual(res.status_code, "UNKNOWN_TARGET_GENERATION")
        finally:
            wal.close()

    def test_stage_dag_cycle_raises_pipeline_cycle_error(self) -> None:
        cyclic = {
            "stage_a": ("stage_c",),
            "stage_b": ("stage_a",),
            "stage_c": ("stage_b",),
        }
        with self.assertRaises(PipelineCycleError):
            validate_stage_dag(cyclic)

    def test_wal_persisted_on_disk_and_blocker_file_degrades(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "wal" / "state.sqlite"
            wal, _, _, _, _, ctrl = self._build_cluster(db_path=db_file)
            res = ctrl.switch_generation(GenerationSwitchCommand("gen-disk", expected_version=1))
            self.assertTrue(res.committed)
            self.assertFalse(res.degraded_storage)
            wal.close()

            blocker = Path(tmp) / "blocker"
            blocker.write_text("file blocking dir", encoding="utf-8")
            wal_deg = CorridorWalDB(db_path=blocker / "nested.sqlite")
            state = wal_deg.current_generation()
            self.assertTrue(state.degraded_storage)
            self.assertEqual(state.storage_status, "DEGRADED_UNWRITABLE_PATH")
            wal_deg.close()
