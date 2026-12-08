"""Unit tests for grinder_delta_ingestor subpackage."""

from __future__ import annotations

import random
import unittest

from rail_grinder_index.grinder_delta_ingestor import (
    AliasEquivalenceFolder,
    GrinderDeltaIngestorService,
    IngestPolicy,
)


def _sample_delta(seq: int = 1, **overrides) -> dict:
    base = {
        "slot_id": f"SL-{seq}",
        "sequence_no": seq,
        "line_code": "京沪高铁",
        "start_station": "北京南",
        "end_station": "廊坊",
        "km_start": 10.0,
        "km_end": 25.0,
        "rail_profile": "60kg",
        "stone_count": 48,
        "in_tunnel": False,
        "grind_passes": 4,
        "window_start_utc": "2026-12-06T16:00:00Z",
        "window_end_utc": "2026-12-06T18:00:00Z",
        "curve_turnout_tags": ["curve_r5500", "turnout_18"],
        "base_priority": 0.9,
        "exposure_position": 1,
    }
    base.update(overrides)
    return base


class TestGrinderDeltaIngestor(unittest.TestCase):
    def test_alias_folding_independent_of_pair_order(self) -> None:
        pairs = [
            ("京沪高铁", "JH-HSR"),
            ("JH-HSR", "G101-LINE"),
            ("G101-LINE", "JH-MAIN"),
            ("北京南", "BJN"),
            ("BJP-SOUTH", "北京南"),
        ]
        f1 = AliasEquivalenceFolder(pairs)
        shuffled = list(pairs)
        rng = random.Random(42)
        rng.shuffle(shuffled)
        flipped = [(b, a) for a, b in shuffled]
        f2 = AliasEquivalenceFolder(flipped)

        self.assertEqual(f1.representative_map(), f2.representative_map())
        reps = {f1.resolve(tok) for tok in ("京沪高铁", "JH-HSR", "G101-LINE", "JH-MAIN")}
        self.assertEqual(len(reps), 1)
        st_reps = {f2.resolve(tok) for tok in ("北京南", "BJN", "BJP-SOUTH")}
        self.assertEqual(len(st_reps), 1)

    def test_ingest_batch_order_independent_folding(self) -> None:
        policy = IngestPolicy(
            line_alias_pairs=(("京沪高铁", "JH-HSR"), ("JH-HSR", "G101-LINE")),
            station_alias_pairs=(("BJN", "北京南"), ("BJN", "BJP-SOUTH")),
        )
        batch_a = [
            _sample_delta(1, slot_id="SL-A", line_code="京沪高铁", start_station="北京南"),
            _sample_delta(2, slot_id="SL-B", line_code="G101-LINE", start_station="BJP-SOUTH"),
        ]
        batch_b = list(reversed(batch_a))

        svc_a = GrinderDeltaIngestorService(policy)
        svc_b = GrinderDeltaIngestorService(policy)
        rep_a = svc_a.ingest_batch(batch_a)
        rep_b = svc_b.ingest_batch(batch_b)

        self.assertEqual([r.line_code for r in rep_a.accepted], [r.line_code for r in rep_b.accepted])
        self.assertEqual(
            [r.start_station for r in rep_a.accepted],
            [r.start_station for r in rep_b.accepted],
        )

    def test_malformed_km_post_and_bounds_rejected(self) -> None:
        svc = GrinderDeltaIngestorService(IngestPolicy(min_km=0.0, max_km=1500.0))
        report = svc.ingest_batch(
            [
                _sample_delta(1, km_start=50.0, km_end=30.0),
                _sample_delta(2, km_start=40.0, km_end=40.0),
                _sample_delta(3, km_start=float("nan"), km_end=20.0),
                _sample_delta(4, km_start=1490.0, km_end=1510.0),
            ]
        )
        self.assertEqual(len(report.accepted), 0)
        codes = [r.reason_code for r in report.rejected]
        self.assertEqual(
            codes,
            ["INVALID_KM_SPAN", "INVALID_KM_SPAN", "INVALID_KM_SPAN", "OUT_OF_CORRIDOR"],
        )

    def test_invalid_grind_passes_and_rail_profile_rejected(self) -> None:
        svc = GrinderDeltaIngestorService(IngestPolicy(max_grind_passes=10))
        report = svc.ingest_batch(
            [
                _sample_delta(1, grind_passes=0),
                _sample_delta(2, grind_passes=15),
                _sample_delta(3, rail_profile="50kg"),
                _sample_delta(4, stone_count=32),
            ]
        )
        self.assertEqual(len(report.accepted), 0)
        self.assertEqual(
            [r.reason_code for r in report.rejected],
            ["INVALID_GRIND_PASS", "INVALID_GRIND_PASS", "INVALID_RAIL_PROFILE", "INVALID_RAIL_PROFILE"],
        )

    def test_timezone_normalization_and_invalid_utc_window(self) -> None:
        svc = GrinderDeltaIngestorService()
        report = svc.ingest_batch(
            [
                _sample_delta(
                    1,
                    window_start_utc="2026-12-07T00:00:00+08:00",
                    window_end_utc="2026-12-07T02:00:00+08:00",
                ),
                _sample_delta(
                    2,
                    window_start_utc="2026-12-06T18:00:00Z",
                    window_end_utc="2026-12-06T17:00:00Z",
                ),
            ]
        )
        self.assertEqual(len(report.accepted), 1)
        self.assertEqual(report.accepted[0].window_start_utc, "2026-12-06T16:00:00Z")
        self.assertEqual(report.accepted[0].window_end_utc, "2026-12-06T18:00:00Z")
        self.assertEqual(report.rejected[0].reason_code, "INVALID_UTC_WINDOW")

    def test_duplicate_sequence_number_idempotency(self) -> None:
        svc = GrinderDeltaIngestorService()
        r1 = svc.ingest_batch([_sample_delta(10, slot_id="SL-10"), _sample_delta(10, slot_id="SL-10-B")])
        r2 = svc.ingest_batch([_sample_delta(10, slot_id="SL-10-C")])
        self.assertEqual(len(r1.accepted), 1)
        self.assertEqual(r1.duplicate_count, 1)
        self.assertEqual(len(r2.accepted), 0)
        self.assertEqual(r2.rejected[0].reason_code, "DUPLICATE_SEQUENCE_NO")
