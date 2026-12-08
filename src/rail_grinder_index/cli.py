"""Structured JSON CLI for rail_grinder_index."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .pipeline import RailGrinderPipeline, load_json_file


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rail_grinder_index.cli",
        description="High-speed rail grinder skylight index CLI",
    )
    parser.add_argument("--db-path", default=":memory:", help="SQLite WAL file path or :memory:")
    parser.add_argument("--policy-path", default=None, help="Override grinder_policy.json path")
    parser.add_argument("--seed-path", default=None, help="Override skylight_seed.json path")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run full end-to-end skylight workflow demo")
    sub.add_parser("degraded", help="Run dirty input and unwritable path degradation demo")

    p_search = sub.add_parser("search", help="Search eligible skylight grinding slots")
    p_search.add_argument("--line", default="", help="Corridor line code or alias")
    p_search.add_argument("--km-start", type=float, default=0.0, help="Corridor start km")
    p_search.add_argument("--km-end", type=float, default=2400.0, help="Corridor end km")
    p_search.add_argument("--rail-profile", default="", help="Rail profile (60kg or 75kg)")
    p_search.add_argument("--stone-count", type=int, default=None, help="Grinding stone count (24/48/96)")
    p_search.add_argument("--in-tunnel", choices=["true", "false"], default=None, help="Tunnel flag")
    p_search.add_argument("--tags", nargs="*", default=[], help="Curve and turnout feature tags")
    p_search.add_argument("--top-k", type=int, default=5, help="Maximum candidates to return")

    p_epoch = sub.add_parser("epoch", help="Inspect, switch, or rollback skylight generations")
    p_epoch.add_argument("--action", choices=["status", "switch", "rollback"], default="status")
    p_epoch.add_argument("--target-gen", default="gen-20261207-01")
    p_epoch.add_argument("--expected-version", type=int, default=1)
    p_epoch.add_argument("--actor", default="dispatcher")
    p_epoch.add_argument("--reason", default="cli generation operation")

    p_eval = sub.add_parser("eval", help="Run offline IR evaluation harness")
    p_eval.add_argument(
        "--eval-file",
        default=None,
        help="Path to evaluation query JSON file (defaults to sample_data/corridor_eval_queries.json)",
    )
    p_eval.add_argument("--k", type=int, default=3, help="Cutoff k for NDCG@k / Recall@k")

    p_backfill = sub.add_parser("backfill", help="Adjudicate a grinder backfill dispatch order")
    p_backfill.add_argument(
        "--request-file",
        required=True,
        help="Path to a backfill request JSON file",
    )
    return parser


def dispatch_cli(argv: Sequence[str] | None = None) -> tuple[int, dict]:
    parser = build_parser()
    args = parser.parse_args(argv)
    pipeline = RailGrinderPipeline(
        db_path=args.db_path,
        policy_path=args.policy_path,
        seed_path=args.seed_path,
    )
    try:
        if args.command == "demo":
            return 0, pipeline.run_demo()
        if args.command == "degraded":
            return 0, pipeline.run_degraded_demo()
        if args.command == "search":
            in_tunnel = None
            if args.in_tunnel == "true":
                in_tunnel = True
            elif args.in_tunnel == "false":
                in_tunnel = False
            payload = {
                "line_code": args.line,
                "km_start": args.km_start,
                "km_end": args.km_end,
                "rail_profile": args.rail_profile,
                "stone_count": args.stone_count,
                "in_tunnel": in_tunnel,
                "curve_turnout_tags": args.tags,
                "top_k": args.top_k,
            }
            return 0, pipeline.search_corridor(payload)
        if args.command == "epoch":
            if args.action == "status":
                return 0, {
                    "status": pipeline.gen_controller.current_status(),
                    "history": pipeline.wal_db.list_generation_history(),
                }
            if args.action == "switch":
                res = pipeline.switch_generation(
                    target_gen_id=args.target_gen,
                    expected_version=args.expected_version,
                    actor_unit=args.actor,
                    reason_note=args.reason,
                )
                return (0 if res["committed"] else 2), res
            if args.action == "rollback":
                res = pipeline.rollback_generation(
                    target_gen_id=args.target_gen,
                    expected_version=args.expected_version,
                    actor_unit=args.actor,
                    reason_note=args.reason,
                )
                return (0 if res["committed"] else 2), res
        if args.command == "eval":
            eval_path = (
                Path(args.eval_file)
                if args.eval_file
                else Path(__file__).resolve().parents[2] / "sample_data" / "corridor_eval_queries.json"
            )
            data = load_json_file(eval_path)
            queries = data["queries"] if isinstance(data, dict) else data
            k_val = int(args.k if args.k else (data.get("k", 3) if isinstance(data, dict) else 3))
            return 0, pipeline.run_eval(queries, k=k_val)
        if args.command == "backfill":
            payload = load_json_file(Path(args.request_file))
            if not isinstance(payload, dict):
                raise ValueError("backfill request JSON must be an object")
            return 0, pipeline.plan_backfill(payload)
        return 1, {"error": f"Unknown command: {args.command}"}
    except Exception as exc:
        return 1, {"error": str(exc), "status_code": "CLI_ERROR"}
    finally:
        pipeline.close()


def main(argv: Sequence[str] | None = None) -> int:
    code, result = dispatch_cli(argv)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
