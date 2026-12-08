"""Unit tests for backfill_dispatch_planner subpackage."""

from __future__ import annotations

import unittest

from rail_grinder_index.backfill_dispatch_planner import (
    BackfillDispatchPlannerService,
    BackfillRequest,
    CrewShiftArrangement,
    RescheduleEntry,
)
from rail_grinder_index.catenary_revoker import CatenaryRevokerService, UtcHalfOpenWindow
from rail_grinder_index.grinder_delta_ingestor.contracts import SkylightSlotRecord


def _slot(
    slot_id: str,
    start_utc: str,
    end_utc: str,
    *,
    passes: int = 4,
    priority: float = 0.5,
    line_code: str = "JH-HSR",
    rail_profile: str = "60kg",
    stone_count: int = 48,
    sequence_no: int | None = None,
) -> SkylightSlotRecord:
    return SkylightSlotRecord(
        slot_id=slot_id,
        sequence_no=sequence_no if sequence_no is not None else abs(hash(slot_id)) % 10000 + 1,
        line_code=line_code,
        start_station="BJN",
        end_station="TJN",
        km_start=10.0,
        km_end=30.0,
        rail_profile=rail_profile,
        stone_count=stone_count,
        in_tunnel=False,
        grind_passes=passes,
        window_start_utc=start_utc,
        window_end_utc=end_utc,
        curve_turnout_tags=("curve_r5500",),
        base_priority=priority,
        exposure_position=1,
    )


def _revoke(revoker: CatenaryRevokerService, order_id: str, start_utc: str, end_utc: str, windows) -> None:
    revoker.apply_revocation_order(
        order_id=order_id,
        corridor_code="JH-HSR",
        outage_start_utc=start_utc,
        outage_end_utc=end_utc,
        candidate_windows=windows,
    )


class TestBackfillDispatchPlanner(unittest.TestCase):
    def test_rescheduled_slot_never_dispatched_at_old_window(self) -> None:
        """Constraint 1: concurrent schedule-version change beats stale old times."""
        revoker = CatenaryRevokerService()
        # Slot originally at 10:00-12:00, overlapping the 11:00-13:00 outage.
        slot = _slot("SL-MOVE", "2026-12-08T10:00:00Z", "2026-12-08T12:00:00Z", passes=6)
        _revoke(
            revoker,
            "CAT-X1",
            "2026-12-08T11:00:00Z",
            "2026-12-08T13:00:00Z",
            [UtcHalfOpenWindow("SL-MOVE", "JH-HSR", slot.window_start_utc, slot.window_end_utc)],
        )
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-1",
                "outage_order_id": "CAT-X1",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T16:00:00Z",
                "reschedules": [
                    {
                        "slot_id": "SL-MOVE",
                        "new_window_start_utc": "2026-12-08T13:00:00Z",
                        "new_window_end_utc": "2026-12-08T15:00:00Z",
                        "version_id": "gen-20261208-02",
                    }
                ],
            }
        )
        plan = planner.plan_backfill(
            request,
            {"SL-MOVE": slot},
            active_gen_id="gen-20261208-02",
            gen_version=2,
            config_hash="h2",
        )
        self.assertEqual(plan.status_code, "OK")
        self.assertEqual(len(plan.planned_entries), 1)
        entry = plan.planned_entries[0]
        # Dispatched at the new window, never the old 10:00 window.
        self.assertEqual(entry.window_start_utc, "2026-12-08T13:00:00Z")
        self.assertEqual(entry.window_end_utc, "2026-12-08T15:00:00Z")
        self.assertEqual(plan.refill_slot_ids, ("SL-MOVE",))
        self.assertNotIn("SL-MOVE", plan.revoked_slot_ids)

    def test_reschedule_to_missing_slot_is_blocked_not_dispatched_old(self) -> None:
        revoker = CatenaryRevokerService()
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-1b",
                "outage_order_id": "CAT-X1",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T16:00:00Z",
                "reschedules": [
                    {
                        "slot_id": "SL-GONE",
                        "new_window_start_utc": "2026-12-08T13:00:00Z",
                        "new_window_end_utc": "2026-12-08T15:00:00Z",
                    }
                ],
            }
        )
        plan = planner.plan_backfill(
            request,
            {},
            active_gen_id="gen-20261208-02",
            gen_version=2,
            config_hash="h2",
        )
        self.assertEqual(plan.blocked_reschedule_slot_ids, ("SL-GONE",))
        self.assertEqual(plan.planned_entries, ())
        self.assertEqual(plan.status_code, "NO_FILLABLE_SLOT")
        self.assertTrue(
            any(a.reason_code == "RESCHEDULE_NOT_FOUND" for a in plan.actions)
        )

    def test_same_outage_retry_does_not_create_second_effective_order(self) -> None:
        """Constraint 2: timeout retries are idempotent on request_id and on outage order."""
        revoker = CatenaryRevokerService()
        slot = _slot("SL-A", "2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z")
        _revoke(
            revoker,
            "CAT-DUP",
            "2026-12-08T07:00:00Z",
            "2026-12-08T08:00:00Z",
            [],
        )
        planner = BackfillDispatchPlannerService(revoker)
        payload = {
            "outage_order_id": "CAT-DUP",
            "shift_start_utc": "2026-12-08T08:00:00Z",
            "shift_end_utc": "2026-12-08T16:00:00Z",
        }
        first = planner.plan_backfill(
            BackfillRequest.from_dict({"request_id": "BF-9", **payload}),
            {"SL-A": slot},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        # Exact retry (same request_id).
        second = planner.plan_backfill(
            BackfillRequest.from_dict({"request_id": "BF-9", **payload}),
            {"SL-A": slot},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        # Retry that lost the idempotency key but repeats the same outage order.
        third = planner.plan_backfill(
            BackfillRequest.from_dict({"request_id": "BF-9-TIMEOUT-RETRY", **payload}),
            {"SL-A": slot},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        self.assertFalse(first.idempotent_replay)
        self.assertTrue(second.idempotent_replay)
        self.assertTrue(third.idempotent_replay)
        self.assertEqual(second.status_code, "IDEMPOTENT_REPLAY")
        self.assertEqual(third.status_code, "IDEMPOTENT_REPLAY")
        self.assertEqual(second.plan_digest, first.plan_digest)
        self.assertEqual(third.plan_digest, first.plan_digest)
        self.assertEqual(planner.effective_order_count(), 1)

    def test_revoked_high_priority_slot_does_not_block_lower_priority_refill(self) -> None:
        """Constraint 3: tombstones are removed before interval scheduling."""
        revoker = CatenaryRevokerService()
        high = _slot(
            "SL-HIGH",
            "2026-12-08T09:00:00Z",
            "2026-12-08T11:00:00Z",
            passes=10,
            priority=0.99,
        )
        # Lower-priority window adjacent to (not overlapping) the outage window.
        low = _slot(
            "SL-LOW",
            "2026-12-08T11:00:00Z",
            "2026-12-08T12:00:00Z",
            passes=3,
            priority=0.2,
        )
        _revoke(
            revoker,
            "CAT-HP",
            "2026-12-08T09:00:00Z",
            "2026-12-08T11:00:00Z",
            [
                UtcHalfOpenWindow("SL-HIGH", "JH-HSR", high.window_start_utc, high.window_end_utc),
                UtcHalfOpenWindow("SL-LOW", "JH-HSR", low.window_start_utc, low.window_end_utc),
            ],
        )
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-2",
                "outage_order_id": "CAT-HP",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T16:00:00Z",
            }
        )
        plan = planner.plan_backfill(
            request,
            {"SL-HIGH": high, "SL-LOW": low},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        self.assertIn("SL-HIGH", plan.revoked_slot_ids)
        self.assertEqual(plan.refill_slot_ids, ("SL-LOW",))
        self.assertEqual([e.slot_id for e in plan.planned_entries], ["SL-LOW"])

    def test_weighted_interval_scheduling_maximizes_total_passes(self) -> None:
        revoker = CatenaryRevokerService()
        # Two short high-priority windows together outweigh one long overlapping window.
        s1 = _slot("SL-S1", "2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z", passes=4)
        s2 = _slot("SL-S2", "2026-12-08T10:00:00Z", "2026-12-08T11:00:00Z", passes=4)
        big = _slot(
            "SL-BIG",
            "2026-12-08T09:30:00Z",
            "2026-12-08T10:30:00Z",
            passes=6,
            priority=0.95,
        )
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-3",
                "outage_order_id": "CAT-NOOP",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T16:00:00Z",
            }
        )
        plan = planner.plan_backfill(
            request,
            {"SL-S1": s1, "SL-S2": s2, "SL-BIG": big},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        # Half-open adjacency makes S1/S2 compatible (8 passes) > BIG (6 passes).
        self.assertEqual(plan.refill_slot_ids, ("SL-S1", "SL-S2"))
        self.assertEqual(plan.total_grind_passes, 8)
        self.assertTrue(
            any(a.slot_id == "SL-BIG" and a.reason_code == "LOWER_WORKLOAD_ALTERNATIVE" for a in plan.actions)
        )

    def test_crew_confirmed_arrangement_retained_but_changed_one_re_prepared(self) -> None:
        """Constraint 4: keep stable confirmed work, re-prepare only what changed."""
        revoker = CatenaryRevokerService()
        keep = _slot("SL-KEEP", "2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z", passes=4)
        revoked = _slot("SL-OUT", "2026-12-08T11:00:00Z", "2026-12-08T12:00:00Z", passes=4)
        refill = _slot("SL-NEW", "2026-12-08T12:00:00Z", "2026-12-08T13:00:00Z", passes=5)
        _revoke(
            revoker,
            "CAT-CREW",
            "2026-12-08T11:00:00Z",
            "2026-12-08T12:00:00Z",
            [UtcHalfOpenWindow("SL-OUT", "JH-HSR", revoked.window_start_utc, revoked.window_end_utc)],
        )
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-4",
                "outage_order_id": "CAT-CREW",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T16:00:00Z",
                "crew_arrangements": [
                    {"slot_id": "SL-KEEP", "crew_team": "工班甲", "confirmed": True},
                    {"slot_id": "SL-OUT", "crew_team": "工班乙", "confirmed": True},
                ],
            }
        )
        plan = planner.plan_backfill(
            request,
            {"SL-KEEP": keep, "SL-OUT": revoked, "SL-NEW": refill},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        self.assertEqual(plan.retained_slot_ids, ("SL-KEEP",))
        self.assertEqual(plan.re_prepare_slot_ids, ("SL-OUT",))
        self.assertEqual(plan.refill_slot_ids, ("SL-NEW",))
        self.assertEqual(plan.displaced_slot_ids, ("SL-OUT",))
        origins = {e.slot_id: e.origin for e in plan.planned_entries}
        self.assertEqual(origins["SL-KEEP"], "CONFIRMED")
        self.assertEqual(origins["SL-NEW"], "BACKFILL")
        self.assertEqual(plan.total_grind_passes, 9)

    def test_rescheduled_confirmed_arrangement_outside_shift_is_re_prepared(self) -> None:
        revoker = CatenaryRevokerService()
        slot = _slot("SL-LATE", "2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z")
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-5",
                "outage_order_id": "CAT-LATE",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T12:00:00Z",
                "crew_arrangements": [{"slot_id": "SL-LATE", "crew_team": "工班甲", "confirmed": True}],
                "reschedules": [
                    {
                        "slot_id": "SL-LATE",
                        "new_window_start_utc": "2026-12-08T13:00:00Z",
                        "new_window_end_utc": "2026-12-08T14:00:00Z",
                    }
                ],
            }
        )
        plan = planner.plan_backfill(
            request,
            {"SL-LATE": slot},
            active_gen_id="g",
            gen_version=2,
            config_hash="h",
        )
        self.assertEqual(plan.re_prepare_slot_ids, ("SL-LATE",))
        self.assertEqual(plan.displaced_slot_ids, ("SL-LATE",))
        self.assertEqual(plan.planned_entries, ())

    def test_rail_profile_and_stone_filters_apply_to_refill_pool(self) -> None:
        revoker = CatenaryRevokerService()
        fit = _slot("SL-FIT", "2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z", stone_count=96)
        wrong_stone = _slot("SL-WS", "2026-12-08T10:00:00Z", "2026-12-08T11:00:00Z", stone_count=48)
        wrong_profile = _slot(
            "SL-WP",
            "2026-12-08T11:00:00Z",
            "2026-12-08T12:00:00Z",
            rail_profile="75kg",
            stone_count=96,
        )
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-6",
                "outage_order_id": "CAT-F",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T16:00:00Z",
                "required_rail_profile": "60kg",
                "required_stone_count": 96,
            }
        )
        plan = planner.plan_backfill(
            request,
            {"SL-FIT": fit, "SL-WS": wrong_stone, "SL-WP": wrong_profile},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        self.assertEqual(plan.refill_slot_ids, ("SL-FIT",))

    def test_invalid_shift_window_raises(self) -> None:
        revoker = CatenaryRevokerService()
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-BAD",
                "outage_order_id": "CAT-BAD",
                "shift_start_utc": "2026-12-08T15:00:00Z",
                "shift_end_utc": "2026-12-08T08:00:00Z",
            }
        )
        with self.assertRaises(ValueError):
            planner.plan_backfill(request, {}, active_gen_id="g", gen_version=1, config_hash="h")

    def test_unconfirmed_arrangement_competes_in_refill_pool(self) -> None:
        revoker = CatenaryRevokerService()
        loose = _slot("SL-LOOSE", "2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z", passes=2)
        better = _slot("SL-BETTER", "2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z", passes=8)
        planner = BackfillDispatchPlannerService(revoker)
        request = BackfillRequest.from_dict(
            {
                "request_id": "BF-7",
                "outage_order_id": "CAT-U",
                "shift_start_utc": "2026-12-08T08:00:00Z",
                "shift_end_utc": "2026-12-08T16:00:00Z",
                "crew_arrangements": [{"slot_id": "SL-LOOSE", "confirmed": False}],
            }
        )
        plan = planner.plan_backfill(
            request,
            {"SL-LOOSE": loose, "SL-BETTER": better},
            active_gen_id="g",
            gen_version=1,
            config_hash="h",
        )
        self.assertEqual(plan.refill_slot_ids, ("SL-BETTER",))
        self.assertEqual(plan.retained_slot_ids, ())

    def test_contracts_from_dict_accept_helpers(self) -> None:
        arr = CrewShiftArrangement.from_dict({"slot_id": "X"})
        self.assertEqual(arr.slot_id, "X")
        self.assertTrue(arr.confirmed)
        rs = RescheduleEntry.from_dict(
            {
                "slot_id": "Y",
                "new_window_start_utc": "2026-12-08T13:00:00Z",
                "new_window_end_utc": "2026-12-08T15:00:00Z",
            }
        )
        self.assertEqual(rs.version_id, "")


if __name__ == "__main__":
    unittest.main()
