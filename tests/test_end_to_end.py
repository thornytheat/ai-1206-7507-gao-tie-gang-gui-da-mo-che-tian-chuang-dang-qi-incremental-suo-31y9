"""End-to-end tests covering pipeline, CLI subcommands, HTTP API, and blocker-file fallback."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from rail_grinder_index.cli import dispatch_cli
from rail_grinder_index.corridor_wal_db import CorridorWalDB
from rail_grinder_index.pipeline import RailGrinderPipeline
from rail_grinder_index.server import create_http_server


class TestEndToEnd(unittest.TestCase):
    def test_pipeline_demo_and_degraded_modes(self) -> None:
        pipe = RailGrinderPipeline(db_path=":memory:")
        try:
            demo = pipe.run_demo()
            self.assertEqual(demo["mode"], "demo")
            self.assertGreaterEqual(demo["ingest"]["accepted_count"], 2)
            self.assertGreaterEqual(demo["ingest"]["rejected_count"], 3)
            self.assertTrue(demo["generation_switch"]["committed"])
            self.assertTrue(demo["generation_rollback"]["committed"])
            self.assertTrue(demo["audit_verify"]["valid"])
            self.assertEqual(demo["eval"]["empty_relevant_count"], 1)
            self.assertEqual(demo["eval"]["empty_predictions_count"], 1)
            self.assertEqual(demo["eval"]["all_negative_count"], 1)

            deg = pipe.run_degraded_demo()
            self.assertEqual(deg["stale_version_conflict"]["status_code"], "STALE_GEN_VERSION_CONFLICT")
            self.assertEqual(deg["ood_rejection"]["status_code"], "OOD_CORRIDOR_REJECTED")
            self.assertEqual(deg["blocked_wal_status"], "DEGRADED_UNWRITABLE_PATH")
            self.assertEqual(deg["blocked_export_status"], "DEGRADED_UNWRITABLE_PATH")
        finally:
            pipe.close()

    def test_catenary_revoke_excludes_slot_then_rollback_restores(self) -> None:
        pipe = RailGrinderPipeline(db_path=":memory:")
        try:
            before = pipe.search_corridor(
                {"line_code": "京沪高铁", "km_start": 10.0, "km_end": 40.0, "rail_profile": "60kg"}
            )
            before_ids = {r["slot_id"] for r in before["results"]}
            self.assertIn("SL-JH-001", before_ids)

            rev = pipe.revoke_catenary(
                order_id="CAT-E2E-1",
                corridor_code="JH-HSR",
                outage_start_utc="2026-12-06T16:00:00Z",
                outage_end_utc="2026-12-06T18:00:00Z",
            )
            self.assertIn("SL-JH-001", rev["revoked_slot_ids"])
            self.assertNotIn("SL-JH-002", rev["revoked_slot_ids"])

            after_rev = pipe.search_corridor(
                {"line_code": "京沪高铁", "km_start": 10.0, "km_end": 40.0, "rail_profile": "60kg"}
            )
            self.assertNotIn("SL-JH-001", {r["slot_id"] for r in after_rev["results"]})

            rb = pipe.rollback_generation("gen-20261206-00", expected_version=1, restore_catenary=True)
            self.assertTrue(rb["committed"])

            after_rb = pipe.search_corridor(
                {"line_code": "京沪高铁", "km_start": 10.0, "km_end": 40.0, "rail_profile": "60kg"}
            )
            self.assertIn("SL-JH-001", {r["slot_id"] for r in after_rb["results"]})
        finally:
            pipe.close()

    def test_cli_subcommands_return_structured_json(self) -> None:
        for argv in (
            ["demo"],
            ["degraded"],
            ["search", "--line", "京沪高铁", "--km-start", "10", "--km-end", "60", "--rail-profile", "60kg"],
            ["epoch", "--action", "status"],
            ["eval", "--k", "3"],
        ):
            code, payload = dispatch_cli(argv)
            self.assertEqual(code, 0, msg=f"CLI failed for {argv}: {payload}")
            self.assertIsInstance(payload, dict)

        sw_code, sw_payload = dispatch_cli(
            ["epoch", "--action", "switch", "--target-gen", "gen-cli-1", "--expected-version", "1"]
        )
        self.assertEqual(sw_code, 0)
        self.assertTrue(sw_payload["committed"])

    def test_http_server_routes_domain_endpoints_and_400_on_bad_input(self) -> None:
        server = create_http_server(host="127.0.0.1", port=0, db_path=":memory:")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                routes_body = json.loads(resp.read().decode("utf-8"))
                paths = {r["path"] for r in routes_body["routes"]}
                self.assertIn("/api/corridor/search", paths)
                self.assertIn("/api/generation/switch", paths)

            req = urllib.request.Request(
                f"{base}/api/corridor/search",
                data=json.dumps({"line_code": "京沪高铁", "km_start": 10.0, "km_end": 85.0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                search_body = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(search_body["results"]), 1)

            bad_req = urllib.request.Request(
                f"{base}/api/corridor/search",
                data=json.dumps({"km_start": 100.0, "km_end": 20.0}).encode("utf-8"),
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

    def test_blocker_file_unwritable_wal_and_export_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("file blocking nested dir", encoding="utf-8")

            pipe = RailGrinderPipeline(db_path=blocker / "nested.sqlite")
            try:
                status = pipe.gen_controller.current_status()
                self.assertTrue(status["degraded_storage"])
                self.assertEqual(status["storage_status"], "DEGRADED_UNWRITABLE_PATH")

                exp = pipe.export_audit(blocker / "nested.json")
                self.assertTrue(exp["degraded"])
                self.assertEqual(exp["status_code"], "DEGRADED_UNWRITABLE_PATH")
            finally:
                pipe.close()

            wal = CorridorWalDB(db_path=blocker / "other.sqlite")
            self.assertTrue(wal.degraded_storage)
            wal.close()

    def test_http_malformed_json_and_missing_fields_return_400(self) -> None:
        server = create_http_server(host="127.0.0.1", port=0, db_path=":memory:")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            for endpoint, raw_bytes in (
                ("/api/deltas/ingest", b"{not-json"),
                ("/api/catenary/revoke", json.dumps({"order_id": "X"}).encode("utf-8")),
                ("/api/eval/run", json.dumps({"queries": "not-a-list"}).encode("utf-8")),
            ):
                req = urllib.request.Request(
                    f"{base}{endpoint}",
                    data=raw_bytes,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.pipeline.close()
            server.server_close()
            thread.join(timeout=2)
