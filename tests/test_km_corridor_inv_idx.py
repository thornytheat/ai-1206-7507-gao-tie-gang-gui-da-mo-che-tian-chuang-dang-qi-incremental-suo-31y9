"""Unit tests for km_corridor_inv_idx subpackage."""

from __future__ import annotations

import unittest

from rail_grinder_index.grinder_delta_ingestor.contracts import SkylightSlotRecord
from rail_grinder_index.km_corridor_inv_idx import (
    CorridorPostingsQuery,
    KmCorridorIndexService,
)


def _slot(
    slot_id: str,
    seq: int,
    km_start: float,
    km_end: float,
    rail_profile: str = "60kg",
    stone_count: int = 48,
    in_tunnel: bool = False,
    tags: tuple[str, ...] = ("curve_r5500",),
) -> SkylightSlotRecord:
    return SkylightSlotRecord(
        slot_id=slot_id,
        sequence_no=seq,
        line_code="JH-HSR",
        start_station="BJN",
        end_station="TJN",
        km_start=km_start,
        km_end=km_end,
        rail_profile=rail_profile,
        stone_count=stone_count,
        in_tunnel=in_tunnel,
        grind_passes=4,
        window_start_utc="2026-12-06T16:00:00Z",
        window_end_utc="2026-12-06T18:00:00Z",
        curve_turnout_tags=tags,
        base_priority=0.85,
        exposure_position=1,
    )


class TestKmCorridorInvIdx(unittest.TestCase):
    def test_inverted_filtering_by_profile_stones_and_tunnel(self) -> None:
        idx = KmCorridorIndexService(km_bucket_size=10.0)
        idx.append_delta_segment(
            [
                _slot("SL-1", 1, 10.0, 25.0, rail_profile="60kg", stone_count=48, in_tunnel=False),
                _slot("SL-2", 2, 12.0, 28.0, rail_profile="75kg", stone_count=96, in_tunnel=True),
                _slot("SL-3", 3, 15.0, 30.0, rail_profile="60kg", stone_count=96, in_tunnel=False),
            ]
        )
        res = idx.query_inverted(
            CorridorPostingsQuery(
                line_code="JH-HSR",
                km_start=10.0,
                km_end=30.0,
                rail_profile="60kg",
                stone_count=48,
                in_tunnel=False,
            )
        )
        self.assertEqual([h.slot.slot_id for h in res.hits], ["SL-1"])

    def test_km_bucket_overlap_excludes_disjoint_corridors(self) -> None:
        idx = KmCorridorIndexService(km_bucket_size=10.0)
        idx.append_delta_segment(
            [
                _slot("SL-NEAR", 1, 18.0, 24.0),
                _slot("SL-FAR", 2, 410.0, 435.0),
            ]
        )
        res = idx.query_inverted(CorridorPostingsQuery(km_start=15.0, km_end=26.0))
        self.assertEqual([h.slot.slot_id for h in res.hits], ["SL-NEAR"])
        self.assertAlmostEqual(res.hits[0].km_overlap_km, 6.0, places=4)

    def test_atomic_segment_merge_keeps_latest_sequence_per_slot(self) -> None:
        idx = KmCorridorIndexService(km_bucket_size=10.0, initial_config_hash="cfg-v1")
        idx.append_delta_segment([_slot("SL-1", 1, 10.0, 20.0, stone_count=24)], gen_id="gen-1")
        idx.append_delta_segment([_slot("SL-1", 5, 10.0, 20.0, stone_count=96)], gen_id="gen-1")
        idx.append_delta_segment([_slot("SL-2", 6, 30.0, 40.0, stone_count=48)], gen_id="gen-1")
        self.assertEqual(idx.segment_count, 3)

        merge_rep = idx.merge_segments_atomic("gen-2", "cfg-v2")
        self.assertEqual(idx.segment_count, 1)
        self.assertEqual(merge_rep.prior_segment_count, 3)
        self.assertEqual(merge_rep.total_unique_slots, 2)
        self.assertEqual(merge_rep.superseded_slots, 1)

        snap = idx.all_slots_snapshot()
        self.assertEqual(snap["SL-1"].stone_count, 96)

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        idx = KmCorridorIndexService(km_bucket_size=10.0, initial_config_hash="hash-1")
        idx.append_delta_segment([_slot("SL-1", 1, 10.0, 20.0)])
        q = CorridorPostingsQuery(km_start=5.0, km_end=25.0)

        r1 = idx.query_inverted(q, config_hash="hash-1")
        r2 = idx.query_inverted(q, config_hash="hash-1")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)

        cleared = idx.invalidate_cache("hash-2", gen_id="gen-2")
        self.assertEqual(cleared, 1)
        r3 = idx.query_inverted(q, config_hash="hash-2")
        self.assertFalse(r3.cache_hit)
        self.assertEqual(r3.config_hash, "hash-2")

    def test_query_with_changed_config_hash_auto_invalidates_stale_cache(self) -> None:
        idx = KmCorridorIndexService(initial_config_hash="h-old")
        idx.append_delta_segment([_slot("SL-1", 1, 10.0, 20.0)])
        q = CorridorPostingsQuery(km_start=0.0, km_end=50.0)
        _ = idx.query_inverted(q, config_hash="h-old")
        r_new = idx.query_inverted(q, config_hash="h-new")
        self.assertFalse(r_new.cache_hit)
        self.assertEqual(idx.active_config_hash, "h-new")

    def test_invalid_bucket_size_raises(self) -> None:
        with self.assertRaises(ValueError):
            KmCorridorIndexService(km_bucket_size=0.0)
