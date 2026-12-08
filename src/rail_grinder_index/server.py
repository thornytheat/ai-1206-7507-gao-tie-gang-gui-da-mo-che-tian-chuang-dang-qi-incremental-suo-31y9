"""Standard-library ThreadingHTTPServer exposing JSON APIs for rail_grinder_index."""

from __future__ import annotations

import argparse
import json
import os
import threading
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .pipeline import RailGrinderPipeline

ROUTE_MANIFEST = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active generation status"},
    {"method": "GET", "path": "/routes", "summary": "List all registered HTTP routes"},
    {"method": "GET", "path": "/api/generation/status", "summary": "Active generation lock and history"},
    {"method": "GET", "path": "/api/audit/trail", "summary": "Verify and read SHA-256 audit chain"},
    {"method": "POST", "path": "/api/deltas/ingest", "summary": "Ingest skylight window deltas"},
    {"method": "POST", "path": "/api/corridor/search", "summary": "Multi-signal RRF + batch-invariant search"},
    {"method": "POST", "path": "/api/catenary/revoke", "summary": "Apply half-open catenary outage tombstone"},
    {"method": "POST", "path": "/api/catenary/restore", "summary": "Restore revoked catenary state"},
    {"method": "POST", "path": "/api/backfill/plan", "summary": "Adjudicate a grinder backfill dispatch order"},
    {"method": "POST", "path": "/api/generation/switch", "summary": "Switch active generation via WAL lock"},
    {"method": "POST", "path": "/api/generation/rollback", "summary": "Rollback generation and invalidate caches"},
    {"method": "POST", "path": "/api/audit/export", "summary": "Atomic fsync+replace JSON audit export"},
    {"method": "POST", "path": "/api/eval/run", "summary": "Run offline MRR/NDCG@k/Recall@k evaluation"},
)


class RailGrinderHTTPServer(ThreadingHTTPServer):
    """Thread-safe HTTP server holding a shared RailGrinderPipeline instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: RailGrinderPipeline) -> None:
        self.pipeline = pipeline
        self.lock = threading.Lock()
        super().__init__(server_address, GrinderRequestHandler)


class GrinderRequestHandler(BaseHTTPRequestHandler):
    """Handles JSON REST endpoints with strict input validation and HTTP 400 error responses."""

    server: RailGrinderHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length <= 0:
            raise ValueError("Request body must be non-empty JSON object")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Malformed JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        with self.server.lock:
            if path == "/healthz":
                status = self.server.pipeline.gen_controller.current_status()
                self._send_json(HTTPStatus.OK, {"status": "ok", "generation": status})
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_MANIFEST)})
                return
            if path == "/api/generation/status":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": self.server.pipeline.gen_controller.current_status(),
                        "history": self.server.pipeline.wal_db.list_generation_history(),
                    },
                )
                return
            if path == "/api/audit/trail":
                snap = self.server.pipeline.audit_store.snapshot_view(
                    config_hash=self.server.pipeline.current_config_hash()
                )
                self._send_json(HTTPStatus.OK, asdict(snap))
                return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}", "status_code": "NOT_FOUND"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            payload = self._read_json_body()
            with self.server.lock:
                if path == "/api/deltas/ingest":
                    deltas = payload.get("deltas")
                    if not isinstance(deltas, list):
                        raise ValueError("'deltas' must be a JSON array")
                    res = self.server.pipeline.ingest_deltas(deltas)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/corridor/search":
                    res = self.server.pipeline.search_corridor(payload)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/catenary/revoke":
                    for req_key in ("order_id", "corridor_code", "outage_start_utc", "outage_end_utc"):
                        if not str(payload.get(req_key, "")).strip():
                            raise ValueError(f"Missing required field: {req_key}")
                    res = self.server.pipeline.revoke_catenary(
                        order_id=str(payload["order_id"]),
                        corridor_code=str(payload["corridor_code"]),
                        outage_start_utc=str(payload["outage_start_utc"]),
                        outage_end_utc=str(payload["outage_end_utc"]),
                        reason=str(payload.get("reason", "catenary power-off change")),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/catenary/restore":
                    order_id = payload.get("order_id")
                    res = self.server.pipeline.restore_catenary(
                        order_id=str(order_id) if order_id else None
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/backfill/plan":
                    for req_key in ("request_id", "outage_order_id", "shift_start_utc", "shift_end_utc"):
                        if not str(payload.get(req_key, "")).strip():
                            raise ValueError(f"Missing required field: {req_key}")
                    res = self.server.pipeline.plan_backfill(payload)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/generation/switch":
                    target = str(payload.get("target_gen_id", "")).strip()
                    if not target or "expected_version" not in payload:
                        raise ValueError("target_gen_id and expected_version are required")
                    res = self.server.pipeline.switch_generation(
                        target_gen_id=target,
                        expected_version=int(payload["expected_version"]),
                        actor_unit=str(payload.get("actor_unit", "api-client")),
                        reason_note=str(payload.get("reason_note", "api switch")),
                        compact_segments=bool(payload.get("compact_segments", True)),
                    )
                    code = HTTPStatus.OK if res["committed"] else HTTPStatus.CONFLICT
                    self._send_json(code, res)
                    return

                if path == "/api/generation/rollback":
                    target = str(payload.get("target_gen_id", "")).strip()
                    if not target or "expected_version" not in payload:
                        raise ValueError("target_gen_id and expected_version are required")
                    res = self.server.pipeline.rollback_generation(
                        target_gen_id=target,
                        expected_version=int(payload["expected_version"]),
                        actor_unit=str(payload.get("actor_unit", "api-client")),
                        reason_note=str(payload.get("reason_note", "api rollback")),
                        restore_catenary=bool(payload.get("restore_catenary", True)),
                    )
                    code = HTTPStatus.OK if res["committed"] else HTTPStatus.CONFLICT
                    self._send_json(code, res)
                    return

                if path == "/api/audit/export":
                    target_path = str(
                        payload.get(
                            "target_path",
                            os.environ.get("RAIL_GRINDER_AUDIT_EXPORT_PATH", "data/audit_export.json"),
                        )
                    )
                    res = self.server.pipeline.export_audit(target_path)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/eval/run":
                    queries = payload.get("queries")
                    if not isinstance(queries, list):
                        raise ValueError("'queries' must be a JSON array")
                    k_val = int(payload.get("k", 3))
                    res = self.server.pipeline.run_eval(queries, k=k_val)
                    self._send_json(HTTPStatus.OK, res)
                    return
        except (ValueError, TypeError, KeyError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": str(exc), "status_code": "BAD_REQUEST"},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}", "status_code": "NOT_FOUND"})


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | None = None,
) -> RailGrinderHTTPServer:
    resolved_db = db_path or os.environ.get("RAIL_GRINDER_DB_PATH", ":memory:")
    pipeline = RailGrinderPipeline(db_path=resolved_db)
    return RailGrinderHTTPServer((host, port), pipeline)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run rail_grinder_index HTTP server")
    parser.add_argument("--host", default=os.environ.get("RAIL_GRINDER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("RAIL_GRINDER_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("RAIL_GRINDER_DB_PATH", ":memory:"))
    args = parser.parse_args()
    srv = create_http_server(host=args.host, port=args.port, db_path=args.db_path)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.pipeline.close()
        srv.server_close()


if __name__ == "__main__":
    main()
