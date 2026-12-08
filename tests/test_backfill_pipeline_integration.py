"""Integration tests for backfill dispatch planning through pipeline, CLI, and HTTP API."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from rail_grinder_index.cli import dispatch_cli
from rail_grinder_index.pipeline import RailGrinderPipeline
from rail_grinder_index.server import create_http_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestBackfillPipelineIntegration(unittest.TestCase):
    def test_revoke_then_backfill_adjudicates_runnable_shift(self) -> None:
        pipe = RailGrinderPipeline(db_path=":memory:")
        try:
            revoke = pipe.revoke_catenary(
                order_id="CAT-BF-E2E-1",
                corridor_code="JH-HSR",
                outage_start_utc="2026-12-06T16:00:00Z",
                outage_end_utc="2026-12-06T18:00:00Z",
                reason="夜间接触网撤排",
            )
            self.assertIn("SL-JH-001", revoke["revoked_slot_ids"])

            audit_before = len(pipe.audit_store.snapshot_view(pipe.current_config_hash()).entries)

            payload = {
                "request_id": "BF-E2E-1",
                "outage_order_id": "CAT-BF-E2E-1",
                "shift_start_utc": "2026-12-06T15:00:00Z",
                "shift_end_utc": "2026-12-06T23:30:00Z",
                "required_rail_profile": "60kg",
                "required_stone_count": 48,
                "crew_arrangements": [
                    {"slot_id": "SL-JH-001", "crew_team": "打磨工班甲", "confirmed": True}
                ],
            }
            plan = pipe.plan_backfill(payload)
            self.assertEqual(plan["status_code"], "OK")
            self.assertFalse(plan["idempotent_replay"])
            # The confirmed arrangement was revoked, so it must be re-prepared.
            self.assertEqual(plan["re_prepare_slot_ids"], ("SL-JH-001",))
            self.assertEqual(plan["displaced_slot_ids"], ("SL-JH-001",))
            # 60kg/48 candidates: SL-JH-003 (20:00-22:00, 3 passes) and
            # SL-JJ-008 (19:00-21:00, 4 passes) overlap; workload optimum takes JJ-008.
            self.assertEqual(plan["refill_slot_ids"], ("SL-JJ-008",))
            self.assertEqual(plan["total_grind_passes"], 4)
            self.assertTrue(all(e["origin"] == "BACKFILL" for e in plan["planned_entries"]))
            # Every planned window is fully inside the shift and pairwise disjoint.
            from rail_grinder_index.catenary_revoker.service import parse_utc_epoch

            shift_s, _ = parse_utc_epoch(payload["shift_start_utc"])
            shift_e, _ = parse_utc_epoch(payload["shift_end_utc"])
            intervals = []
            for entry in plan["planned_entries"]:
                s, _ = parse_utc_epoch(entry["window_start_utc"])
                e, _ = parse_utc_epoch(entry["window_end_utc"])
                self.assertGreaterEqual(s, shift_s)
                self.assertLessEqual(e, shift_e)
                intervals.append((s, e))
            for i in range(1, len(intervals)):
                self.assertLessEqual(intervals[i - 1][1], intervals[i][0])

            # Retry the same outage order: no new effective order, no new audit entry.
            replay = pipe.plan_backfill({**payload, "request_id": "BF-E2E-1-RETRY"})
            self.assertTrue(replay["idempotent_replay"])
            self.assertEqual(replay["status_code"], "IDEMPOTENT_REPLAY")
            self.assertEqual(replay["plan_digest"], plan["plan_digest"])
            audit_after = len(pipe.audit_store.snapshot_view(pipe.current_config_hash()).entries)
            self.assertEqual(audit_after, audit_before + 1)
            self.assertEqual(pipe.backfill_planner.effective_order_count(), 1)

            verify = pipe.audit_store.verify_chain()
            self.assertTrue(verify.valid)
        finally:
            pipe.close()

    def test_concurrent_reschedule_uses_new_version_window(self) -> None:
        pipe = RailGrinderPipeline(db_path=":memory:")
        try:
            # No tombstone hits SL-JH-003; the schedule version moves it later.
            pipe.revoke_catenary(
                order_id="CAT-BF-E2E-2",
                corridor_code="JH-HSR",
                outage_start_utc="2026-12-06T16:00:00Z",
                outage_end_utc="2026-12-06T18:00:00Z",
            )
            payload = {
                "request_id": "BF-E2E-2",
                "outage_order_id": "CAT-BF-E2E-2",
                "shift_start_utc": "2026-12-06T15:00:00Z",
                "shift_end_utc": "2026-12-06T23:30:00Z",
                "crew_arrangements": [
                    {"slot_id": "SL-JH-003", "crew_team": "打磨工班乙", "confirmed": True}
                ],
                "reschedules": [
                    {
                        "slot_id": "SL-JH-003",
                        "new_window_start_utc": "2026-12-06T22:00:00Z",
                        "new_window_end_utc": "2026-12-06T23:00:00Z",
                        "version_id": "gen-20261206-02",
                    }
                ],
            }
            plan = pipe.plan_backfill(payload)
            self.assertEqual(plan["retained_slot_ids"], ("SL-JH-003",))
            entry = next(e for e in plan["planned_entries"] if e["slot_id"] == "SL-JH-003")
            self.assertEqual(entry["window_start_utc"], "2026-12-06T22:00:00Z")
            self.assertEqual(entry["window_end_utc"], "2026-12-06T23:00:00Z")
            # No re-prep needed: the confirmed arrangement still exists at its new time.
            self.assertEqual(plan["re_prepare_slot_ids"], ())
            reschedule_actions = [a for a in plan["actions"] if a["reason_code"] == "VERSION_WINDOW_RESCHEDULED"]
            self.assertEqual(len(reschedule_actions), 1)
        finally:
            pipe.close()

    def test_cli_backfill_subcommand(self) -> None:
        # The CLI builds a fresh in-memory pipeline from seed data; the sample
        # request references a later night so the plan is expected to be empty
        # but structurally valid and idempotent across repeated runs.
        request_file = PROJECT_ROOT / "sample_data" / "backfill_dispatch_request.json"
        code, payload = dispatch_cli(["backfill", "--request-file", str(request_file)])
        self.assertEqual(code, 0)
        self.assertIn("status_code", payload)
        self.assertIn("planned_entries", payload)
        self.assertEqual(payload["outage_order_id"], "CAT-REV-20261208-NIGHT")

    def test_http_backfill_route_and_validation(self) -> None:
        server = create_http_server(host="127.0.0.1", port=0, db_path=":memory:")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                routes_body = json.loads(resp.read().decode("utf-8"))
                paths = {r["path"] for r in routes_body["routes"]}
                self.assertIn("/api/backfill/plan", paths)

            body = {
                "request_id": "BF-HTTP-1",
                "outage_order_id": "CAT-HTTP-1",
                "shift_start_utc": "2026-12-06T15:00:00Z",
                "shift_end_utc": "2026-12-06T23:30:00Z",
                "required_rail_profile": "60kg",
            }
            req = urllib.request.Request(
                f"{base}/api/backfill/plan",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                plan = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(plan["request_id"], "BF-HTTP-1")
                self.assertIn("plan_digest", plan)

            # Retry with the same request_id replays instead of creating a new order.
            retry_req = urllib.request.Request(
                f"{base}/api/backfill/plan",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(retry_req, timeout=3) as resp:
                replay = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(replay["idempotent_replay"])
                self.assertEqual(replay["status_code"], "IDEMPOTENT_REPLAY")

            bad_req = urllib.request.Request(
                f"{base}/api/backfill/plan",
                data=json.dumps({"request_id": "X"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.pipeline.close()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
