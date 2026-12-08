"""Unit tests for catenary_revoker subpackage."""

from __future__ import annotations

import unittest

from rail_grinder_index.catenary_revoker import (
    CatenaryRevokerService,
    UtcHalfOpenWindow,
    half_open_overlaps,
    parse_utc_epoch,
)


class TestCatenaryRevoker(unittest.TestCase):
    def test_half_open_adjacent_windows_not_revoked(self) -> None:
        revoker = CatenaryRevokerService()
        windows = [
            UtcHalfOpenWindow("W1", "JH-HSR", "2026-12-07T00:00:00Z", "2026-12-07T02:00:00Z"),
            UtcHalfOpenWindow("W2", "JH-HSR", "2026-12-07T02:00:00Z", "2026-12-07T04:00:00Z"),
            UtcHalfOpenWindow("W3", "JH-HSR", "2026-12-07T04:00:00Z", "2026-12-07T06:00:00Z"),
        ]
        rep = revoker.apply_revocation_order(
            order_id="CAT-01",
            corridor_code="JH-HSR",
            outage_start_utc="2026-12-07T02:00:00Z",
            outage_end_utc="2026-12-07T04:00:00Z",
            candidate_windows=windows,
        )
        self.assertEqual(rep.revoked_slot_ids, ("W2",))
        self.assertEqual(rep.unaffected_slot_ids, ("W1", "W3"))
        self.assertFalse(revoker.is_window_revoked("W1", "JH-HSR", "2026-12-07T00:00:00Z", "2026-12-07T02:00:00Z")[0])
        self.assertTrue(revoker.is_window_revoked("W2", "JH-HSR", "2026-12-07T02:00:00Z", "2026-12-07T04:00:00Z")[0])
        self.assertFalse(revoker.is_window_revoked("W3", "JH-HSR", "2026-12-07T04:00:00Z", "2026-12-07T06:00:00Z")[0])

    def test_timezone_offset_equality_in_half_open_check(self) -> None:
        _, s1 = parse_utc_epoch("2026-12-07T08:00:00+08:00")
        _, e1 = parse_utc_epoch("2026-12-07T10:00:00+08:00")
        _, s2 = parse_utc_epoch("2026-12-07T02:00:00Z")
        _, e2 = parse_utc_epoch("2026-12-07T04:00:00Z")
        self.assertFalse(half_open_overlaps(s1, e1, s2, e2))

    def test_corridor_scoping_ignores_other_lines(self) -> None:
        revoker = CatenaryRevokerService()
        windows = [
            UtcHalfOpenWindow("SL-JH", "JH-HSR", "2026-12-07T01:00:00Z", "2026-12-07T03:00:00Z"),
            UtcHalfOpenWindow("SL-JG", "JG-HSR", "2026-12-07T01:00:00Z", "2026-12-07T03:00:00Z"),
        ]
        rep = revoker.apply_revocation_order(
            order_id="CAT-LINE",
            corridor_code="JH-HSR",
            outage_start_utc="2026-12-07T00:00:00Z",
            outage_end_utc="2026-12-07T04:00:00Z",
            candidate_windows=windows,
        )
        self.assertEqual(rep.revoked_slot_ids, ("SL-JH",))
        self.assertEqual(rep.unaffected_slot_ids, ("SL-JG",))

    def test_rollback_last_revocation_restores_exact_snapshot(self) -> None:
        revoker = CatenaryRevokerService()
        windows = [
            UtcHalfOpenWindow("W1", "JH-HSR", "2026-12-07T00:00:00Z", "2026-12-07T02:00:00Z"),
            UtcHalfOpenWindow("W2", "JH-HSR", "2026-12-07T02:00:00Z", "2026-12-07T04:00:00Z"),
        ]
        revoker.apply_revocation_order("CAT-1", "JH-HSR", "2026-12-07T00:30:00Z", "2026-12-07T01:30:00Z", windows)
        revoker.apply_revocation_order("CAT-2", "JH-HSR", "2026-12-07T02:30:00Z", "2026-12-07T03:30:00Z", windows)
        self.assertEqual(revoker.all_revoked_slot_ids(), frozenset({"W1", "W2"}))

        restore = revoker.rollback_last_revocation()
        self.assertEqual(restore.status_code, "OK")
        self.assertEqual(restore.reactivated_slot_ids, ("W2",))
        self.assertEqual(revoker.all_revoked_slot_ids(), frozenset({"W1"}))

    def test_rollback_specific_order_rewinds_subsequent_tombstones(self) -> None:
        revoker = CatenaryRevokerService()
        windows = [UtcHalfOpenWindow("W1", "JH-HSR", "2026-12-07T00:00:00Z", "2026-12-07T02:00:00Z")]
        revoker.apply_revocation_order("CAT-A", "JH-HSR", "2026-12-07T00:00:00Z", "2026-12-07T01:00:00Z", windows)
        revoker.apply_revocation_order("CAT-B", "JH-HSR", "2026-12-07T01:00:00Z", "2026-12-07T02:00:00Z", windows)

        rep = revoker.rollback_order("CAT-A")
        self.assertEqual(rep.status_code, "OK")
        self.assertEqual(revoker.active_tombstones(), ())
        self.assertEqual(rep.reactivated_slot_ids, ("W1",))

    def test_invalid_outage_window_rejected(self) -> None:
        revoker = CatenaryRevokerService()
        with self.assertRaises(ValueError):
            revoker.apply_revocation_order(
                "CAT-BAD",
                "JH-HSR",
                "2026-12-07T04:00:00Z",
                "2026-12-07T02:00:00Z",
                [],
            )
