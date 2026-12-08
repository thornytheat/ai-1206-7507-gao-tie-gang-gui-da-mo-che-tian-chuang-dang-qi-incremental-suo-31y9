"""Unit tests for skylight_slot_retriever subpackage."""

from __future__ import annotations

import unittest

from rail_grinder_index.catenary_revoker import CatenaryRevokerService, UtcHalfOpenWindow
from rail_grinder_index.grinder_delta_ingestor.contracts import SkylightSlotRecord
from rail_grinder_index.km_corridor_inv_idx import KmCorridorIndexService
from rail_grinder_index.skylight_slot_retriever import (
    SkylightSlotRetrieverService,
    SlotSearchRequest,
)


def _mk_slot(
    sid: str,
    km_s: float,
    km_e: float,
    tags: tuple[str, ...],
    priority: float = 0.8,
    pos: int = 1,
    win_start: str = "2026-12-07T00:00:00Z",
    win_end: str = "2026-12-07T02:00:00Z",
) -> SkylightSlotRecord:
    return SkylightSlotRecord(
        slot_id=sid,
        sequence_no=1,
        line_code="JH-HSR",
        start_station="BJN",
        end_station="TJN",
        km_start=km_s,
        km_end=km_e,
        rail_profile="60kg",
        stone_count=48,
        in_tunnel=False,
        grind_passes=4,
        window_start_utc=win_start,
        window_end_utc=win_end,
        curve_turnout_tags=tags,
        base_priority=priority,
        exposure_position=pos,
    )


class TestSkylightSlotRetriever(unittest.TestCase):
    def _build_services(self):
        idx = KmCorridorIndexService(km_bucket_size=10.0, initial_config_hash="cfg-1")
        idx.append_delta_segment(
            [
                _mk_slot("SL-A", 10.0, 30.0, ("curve_r5500", "turnout_18", "corrugation_short"), priority=0.9, pos=1),
                _mk_slot("SL-B", 12.0, 28.0, ("tangent_highspeed", "welded_joint"), priority=0.85, pos=4),
                _mk_slot("SL-C", 15.0, 35.0, ("turnout_18", "switch_blade"), priority=0.75, pos=2),
            ]
        )
        rev = CatenaryRevokerService()
        ret = SkylightSlotRetrieverService(idx, rev, initial_config_hash="cfg-1")
        return idx, rev, ret

    def test_rrf_ranking_invariant_to_1000x_signal_scaling(self) -> None:
        _, _, ret = self._build_services()
        req = SlotSearchRequest(
            line_code="JH-HSR",
            km_start=10.0,
            km_end=35.0,
            rail_profile="60kg",
            curve_turnout_tags=("curve_r5500", "turnout_18", "corrugation_short"),
            top_k=5,
        )
        base_res = ret.retrieve(req, config_hash="cfg-1", use_cache=False)
        scaled_inv = ret.retrieve(req, config_hash="cfg-1", inv_scale_multiplier=1000.0, use_cache=False)
        scaled_sparse = ret.retrieve(req, config_hash="cfg-1", sparse_scale_multiplier=1000.0, use_cache=False)

        base_ids = [c.slot.slot_id for c in base_res.candidates]
        self.assertEqual(base_ids, [c.slot.slot_id for c in scaled_inv.candidates])
        self.assertEqual(base_ids, [c.slot.slot_id for c in scaled_sparse.candidates])
        self.assertEqual(
            [c.fused_score for c in base_res.candidates],
            [c.fused_score for c in scaled_inv.candidates],
        )

    def test_catenary_revoked_slot_excluded_from_retrieval(self) -> None:
        _, rev, ret = self._build_services()
        rev.apply_revocation_order(
            order_id="CAT-R1",
            corridor_code="JH-HSR",
            outage_start_utc="2026-12-07T00:00:00Z",
            outage_end_utc="2026-12-07T02:00:00Z",
            candidate_windows=[
                UtcHalfOpenWindow("SL-A", "JH-HSR", "2026-12-07T00:00:00Z", "2026-12-07T02:00:00Z")
            ],
        )
        req = SlotSearchRequest(line_code="JH-HSR", km_start=10.0, km_end=35.0)
        res = ret.retrieve(req, config_hash="cfg-2")
        self.assertEqual(res.candidates, ())
        self.assertEqual(sorted(res.revoked_excluded_ids), ["SL-A", "SL-B", "SL-C"])

    def test_ips_position_weight_boosts_low_exposure_positions(self) -> None:
        idx = KmCorridorIndexService(initial_config_hash="cfg-ips")
        idx.append_delta_segment(
            [
                _mk_slot("SL-POS1", 10.0, 20.0, ("turnout_18",), priority=0.8, pos=1),
                _mk_slot("SL-POS5", 10.0, 20.0, ("turnout_18",), priority=0.8, pos=5),
            ]
        )
        ret = SkylightSlotRetrieverService(idx, CatenaryRevokerService(), initial_config_hash="cfg-ips")
        res = ret.retrieve(SlotSearchRequest(km_start=10.0, km_end=20.0, curve_turnout_tags=("turnout_18",)))
        by_id = {c.slot.slot_id: c for c in res.candidates}
        self.assertGreater(by_id["SL-POS5"].ips_weight, by_id["SL-POS1"].ips_weight)

    def test_cache_hit_and_invalidation_on_config_hash_change(self) -> None:
        _, _, ret = self._build_services()
        req = SlotSearchRequest(line_code="JH-HSR", km_start=10.0, km_end=35.0)
        r1 = ret.retrieve(req, config_hash="cfg-1")
        r2 = ret.retrieve(req, config_hash="cfg-1")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)

        cleared = ret.invalidate_cache("cfg-2")
        self.assertEqual(cleared, 1)
        r3 = ret.retrieve(req, config_hash="cfg-2")
        self.assertFalse(r3.cache_hit)

    def test_half_open_search_window_compatibility_filter(self) -> None:
        idx = KmCorridorIndexService(initial_config_hash="cfg-w")
        idx.append_delta_segment(
            [
                _mk_slot("SL-EARLY", 10.0, 20.0, ("turnout_18",), win_start="2026-12-07T00:00:00Z", win_end="2026-12-07T02:00:00Z"),
                _mk_slot("SL-TARGET", 10.0, 20.0, ("turnout_18",), win_start="2026-12-07T02:00:00Z", win_end="2026-12-07T04:00:00Z"),
            ]
        )
        ret = SkylightSlotRetrieverService(idx, CatenaryRevokerService(), initial_config_hash="cfg-w")
        res = ret.retrieve(
            SlotSearchRequest(
                km_start=10.0,
                km_end=20.0,
                window_start_utc="2026-12-07T02:00:00Z",
                window_end_utc="2026-12-07T04:00:00Z",
            )
        )
        self.assertEqual([c.slot.slot_id for c in res.candidates], ["SL-TARGET"])

    def test_empty_index_returns_zero_candidates_safely(self) -> None:
        idx = KmCorridorIndexService(initial_config_hash="cfg-empty")
        ret = SkylightSlotRetrieverService(idx, CatenaryRevokerService(), initial_config_hash="cfg-empty")
        res = ret.retrieve(SlotSearchRequest(km_start=0.0, km_end=100.0))
        self.assertEqual(res.total_eligible, 0)
        self.assertEqual(res.candidates, ())
