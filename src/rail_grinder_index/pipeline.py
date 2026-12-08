"""End-to-end orchestration pipeline connecting all eight rail_grinder_index subpackages."""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .backfill_dispatch_planner.contracts import BackfillRequest
from .backfill_dispatch_planner.service import BackfillDispatchPlannerService, plan_to_dict
from .catenary_revoker.contracts import UtcHalfOpenWindow
from .catenary_revoker.service import CatenaryRevokerService
from .corridor_wal_db import CorridorWalDB
from .grinder_delta_ingestor.contracts import IngestPolicy
from .grinder_delta_ingestor.service import GrinderDeltaIngestorService
from .grinder_eval_harness.contracts import EvalQueryCase
from .grinder_eval_harness.service import GrinderEvalHarnessService
from .grinder_gen_controller.contracts import (
    GenerationRollbackCommand,
    GenerationSwitchCommand,
)
from .grinder_gen_controller.service import (
    GrinderGenControllerService,
    compute_config_hash,
)
from .km_corridor_inv_idx.service import KmCorridorIndexService
from .pass_yield_ranker.contracts import CandidateFeatureRow
from .pass_yield_ranker.service import PassYieldRankerService
from .skylight_slot_retriever.contracts import SlotSearchRequest
from .skylight_slot_retriever.service import SkylightSlotRetrieverService
from .track_audit_store.service import TrackAuditStoreService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_json_file(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


class RailGrinderPipeline:
    """Coordinates ingestion, indexing, catenary revocation, retrieval, ranking, WAL generations, audit, and eval."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
        policy_override: dict[str, Any] | None = None,
        seed_records: list[dict[str, Any]] | None = None,
    ) -> None:
        root = _project_root()
        resolved_policy_path = Path(policy_path) if policy_path else root / "configs" / "grinder_policy.json"
        if policy_override is not None:
            self.policy_dict = dict(policy_override)
        elif resolved_policy_path.is_file():
            self.policy_dict = load_json_file(resolved_policy_path)
        else:
            self.policy_dict = {}

        ingest_policy = IngestPolicy.from_dict(self.policy_dict)
        self.ingestor = GrinderDeltaIngestorService(ingest_policy)
        self.revoker = CatenaryRevokerService()

        init_hash = compute_config_hash(
            self.policy_dict,
            "gen-20261206-00",
            1,
            self.revoker.tombstone_digest(),
        )
        self.wal_db = CorridorWalDB(
            db_path=db_path,
            initial_gen_id="gen-20261206-00",
            initial_config_digest=init_hash,
        )
        self.index_service = KmCorridorIndexService(
            km_bucket_size=float(self.policy_dict.get("km_bucket_size", 10.0)),
            initial_config_hash=init_hash,
        )
        rrf_w = self.policy_dict.get("rrf_weights") or {}
        self.retriever = SkylightSlotRetrieverService(
            index_service=self.index_service,
            revoker_service=self.revoker,
            rrf_k=int(self.policy_dict.get("rrf_k", 60)),
            weight_inv=float(rrf_w.get("corridor_inv", 0.62)),
            weight_sparse=float(rrf_w.get("curve_turnout_sparse", 0.38)),
            ips_gamma=float(self.policy_dict.get("ips_gamma", 0.35)),
            initial_config_hash=init_hash,
        )
        self.ranker = PassYieldRankerService(
            temperature=float(self.policy_dict.get("softmax_temperature", 1.25)),
            ood_energy_threshold=float(self.policy_dict.get("ood_energy_threshold", -0.25)),
        )
        self.audit_store = TrackAuditStoreService(
            wal_db=self.wal_db,
            initial_config_hash=init_hash,
        )
        self.gen_controller = GrinderGenControllerService(
            wal_db=self.wal_db,
            index_service=self.index_service,
            retriever_service=self.retriever,
            audit_service=self.audit_store,
            revoker_service=self.revoker,
            policy_dict=self.policy_dict,
        )
        self.backfill_planner = BackfillDispatchPlannerService(revoker_service=self.revoker)
        self.eval_harness = GrinderEvalHarnessService()

        resolved_seed_path = Path(seed_path) if seed_path else root / "configs" / "skylight_seed.json"
        if seed_records is not None:
            initial_seed = seed_records
        elif resolved_seed_path.is_file():
            initial_seed = load_json_file(resolved_seed_path)
        else:
            initial_seed = []

        if initial_seed:
            self.ingest_deltas(initial_seed, audit_event_kind="BOOTSTRAP_SEED")

    def close(self) -> None:
        self.wal_db.close()

    def current_config_hash(self) -> str:
        return self.wal_db.current_generation().config_digest

    def ingest_deltas(
        self,
        raw_deltas: list[dict[str, Any]],
        extra_line_aliases: list[tuple[str, str]] | None = None,
        extra_station_aliases: list[tuple[str, str]] | None = None,
        audit_event_kind: str = "DELTA_INGEST",
    ) -> dict[str, Any]:
        report = self.ingestor.ingest_batch(
            raw_deltas,
            extra_line_aliases=extra_line_aliases or (),
            extra_station_aliases=extra_station_aliases or (),
        )
        state = self.wal_db.current_generation()
        seg_id = ""
        if report.accepted:
            seg = self.index_service.append_delta_segment(
                report.accepted,
                gen_id=state.active_gen_id,
                config_hash=state.config_digest,
            )
            seg_id = seg.segment_id
        self.audit_store.record_event(
            event_kind=audit_event_kind,
            gen_id=state.active_gen_id,
            config_hash=state.config_digest,
            detail={
                "accepted_count": len(report.accepted),
                "rejected_count": len(report.rejected),
                "duplicate_count": report.duplicate_count,
                "segment_id": seg_id,
            },
        )
        return {
            "accepted_count": len(report.accepted),
            "rejected_count": len(report.rejected),
            "duplicate_count": report.duplicate_count,
            "segment_id": seg_id,
            "accepted_ids": [r.slot_id for r in report.accepted],
            "rejected": [asdict(r) for r in report.rejected],
            "generation": self.gen_controller.current_status(),
        }

    def search_corridor(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_line = str(payload.get("line_code", "")).strip()
        folded_line = self.ingestor.resolve_line_code(raw_line) if raw_line else ""
        km_start = float(payload.get("km_start", 0.0))
        km_end = float(payload.get("km_end", 2400.0))
        if km_start >= km_end:
            raise ValueError(f"km_start ({km_start}) must be < km_end ({km_end})")
        rail_profile = str(payload.get("rail_profile", "")).strip().lower()
        if rail_profile and rail_profile not in ("60kg", "75kg"):
            raise ValueError(f"Unsupported rail_profile: {rail_profile}")
        stone_val = payload.get("stone_count")
        stone_count = int(stone_val) if stone_val is not None else None
        tunnel_val = payload.get("in_tunnel")
        in_tunnel = bool(tunnel_val) if tunnel_val is not None else None
        tags = tuple(str(t).strip().lower() for t in payload.get("curve_turnout_tags", ()) if str(t).strip())
        top_k = int(payload.get("top_k", 10))
        if top_k < 1:
            raise ValueError("top_k must be >= 1")

        req = SlotSearchRequest(
            line_code=folded_line,
            km_start=km_start,
            km_end=km_end,
            rail_profile=rail_profile,
            stone_count=stone_count,
            in_tunnel=in_tunnel,
            curve_turnout_tags=tags,
            window_start_utc=str(payload.get("window_start_utc", "")).strip(),
            window_end_utc=str(payload.get("window_end_utc", "")).strip(),
            top_k=top_k,
        )
        state = self.wal_db.current_generation()
        ret = self.retriever.retrieve(req, config_hash=state.config_digest)
        feature_rows = [CandidateFeatureRow.from_fused(c) for c in ret.candidates]
        ranked = self.ranker.score_single_query(feature_rows, query_id="search")
        cand_by_id = {c.slot.slot_id: c for c in ret.candidates}

        items = []
        for row in ranked.ranked:
            cand = cand_by_id[row.slot_id]
            items.append(
                {
                    "rank": row.rank,
                    "slot_id": row.slot_id,
                    "line_code": cand.slot.line_code,
                    "start_station": cand.slot.start_station,
                    "end_station": cand.slot.end_station,
                    "km_start": cand.slot.km_start,
                    "km_end": cand.slot.km_end,
                    "rail_profile": cand.slot.rail_profile,
                    "stone_count": cand.slot.stone_count,
                    "in_tunnel": cand.slot.in_tunnel,
                    "window_start_utc": cand.slot.window_start_utc,
                    "window_end_utc": cand.slot.window_end_utc,
                    "rrf_score": cand.rrf_score,
                    "fused_score": cand.fused_score,
                    "calibrated_prob": row.calibrated_prob,
                    "yield_score": row.yield_score,
                }
            )
        return {
            "active_gen_id": state.active_gen_id,
            "gen_version": state.gen_version,
            "config_hash": state.config_digest,
            "cache_hit": ret.cache_hit,
            "total_eligible": ret.total_eligible,
            "revoked_excluded_ids": list(ret.revoked_excluded_ids),
            "rank_status": ranked.status_code,
            "free_energy": ranked.free_energy,
            "results": items,
        }

    def revoke_catenary(
        self,
        order_id: str,
        corridor_code: str,
        outage_start_utc: str,
        outage_end_utc: str,
        reason: str = "catenary power-off change",
    ) -> dict[str, Any]:
        folded_corridor = (
            "ALL" if corridor_code.strip().upper() == "ALL" else self.ingestor.resolve_line_code(corridor_code)
        )
        snapshot = self.index_service.all_slots_snapshot()
        windows = [
            UtcHalfOpenWindow(
                slot_id=rec.slot_id,
                corridor_code=rec.line_code,
                window_start_utc=rec.window_start_utc,
                window_end_utc=rec.window_end_utc,
            )
            for rec in snapshot.values()
        ]
        state = self.wal_db.current_generation()
        report = self.revoker.apply_revocation_order(
            order_id=order_id,
            corridor_code=folded_corridor,
            outage_start_utc=outage_start_utc,
            outage_end_utc=outage_end_utc,
            candidate_windows=windows,
            gen_id=state.active_gen_id,
            reason=reason,
        )
        self.wal_db.upsert_tombstone(
            tombstone_id=order_id,
            corridor_code=folded_corridor,
            outage_start_utc=report.outage_start_utc,
            outage_end_utc=report.outage_end_utc,
            gen_id=state.active_gen_id,
            active_flag=True,
            reason_note=reason,
        )
        new_hash = compute_config_hash(
            self.policy_dict,
            state.active_gen_id,
            state.gen_version,
            report.tombstone_digest,
        )
        self.index_service.invalidate_cache(new_hash, gen_id=state.active_gen_id)
        self.retriever.invalidate_cache(new_hash)
        self.audit_store.invalidate_cache(new_hash)
        self.audit_store.record_event(
            event_kind="CATENARY_REVOKE",
            gen_id=state.active_gen_id,
            config_hash=new_hash,
            detail={
                "order_id": order_id,
                "revoked_slot_ids": list(report.revoked_slot_ids),
                "unaffected_slot_ids": list(report.unaffected_slot_ids),
            },
        )
        return asdict(report)

    def restore_catenary(self, order_id: str | None = None) -> dict[str, Any]:
        if order_id:
            res = self.revoker.rollback_order(order_id)
        else:
            res = self.revoker.rollback_last_revocation()
        state = self.wal_db.current_generation()
        if res.target_order_id:
            self.wal_db.upsert_tombstone(
                tombstone_id=res.target_order_id,
                corridor_code="RESTORED",
                outage_start_utc="",
                outage_end_utc="",
                gen_id=state.active_gen_id,
                active_flag=False,
                reason_note="restored",
            )
        new_hash = compute_config_hash(
            self.policy_dict,
            state.active_gen_id,
            state.gen_version,
            res.tombstone_digest,
        )
        self.index_service.invalidate_cache(new_hash, gen_id=state.active_gen_id)
        self.retriever.invalidate_cache(new_hash)
        self.audit_store.invalidate_cache(new_hash)
        self.audit_store.record_event(
            event_kind="CATENARY_RESTORE",
            gen_id=state.active_gen_id,
            config_hash=new_hash,
            detail={
                "target_order_id": res.target_order_id,
                "reactivated_slot_ids": list(res.reactivated_slot_ids),
            },
        )
        return asdict(res)

    def plan_backfill(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Adjudicate a backfill dispatch order for the on-duty grinder car.

        The decision is always made against the *current* slot snapshot and live
        catenary tombstones, so concurrent schedule-version reschedules cannot
        leak stale windows into the dispatch order.
        """
        request = BackfillRequest.from_dict(payload)
        snapshot = self.index_service.all_slots_snapshot()
        state = self.wal_db.current_generation()
        plan = self.backfill_planner.plan_backfill(
            request,
            snapshot,
            active_gen_id=state.active_gen_id,
            gen_version=state.gen_version,
            config_hash=state.config_digest,
        )
        # Retries must not create a second effective order; only genuinely new
        # adjudications extend the audit chain.
        if not plan.idempotent_replay:
            self.audit_store.record_event(
                event_kind="BACKFILL_DISPATCH",
                gen_id=state.active_gen_id,
                config_hash=state.config_digest,
                detail={
                    "request_id": plan.request_id,
                    "outage_order_id": plan.outage_order_id,
                    "vehicle_id": plan.vehicle_id,
                    "plan_digest": plan.plan_digest,
                    "retained_slot_ids": list(plan.retained_slot_ids),
                    "refill_slot_ids": list(plan.refill_slot_ids),
                    "re_prepare_slot_ids": list(plan.re_prepare_slot_ids),
                    "blocked_reschedule_slot_ids": list(plan.blocked_reschedule_slot_ids),
                    "revoked_slot_ids": list(plan.revoked_slot_ids),
                    "total_grind_passes": plan.total_grind_passes,
                    "status_code": plan.status_code,
                },
            )
        return plan_to_dict(plan)

    def switch_generation(
        self,
        target_gen_id: str,
        expected_version: int,
        actor_unit: str = "dispatcher",
        reason_note: str = "scheduled generation switch",
        compact_segments: bool = True,
    ) -> dict[str, Any]:
        res = self.gen_controller.switch_generation(
            GenerationSwitchCommand(
                target_gen_id=target_gen_id,
                expected_version=expected_version,
                actor_unit=actor_unit,
                reason_note=reason_note,
                compact_segments=compact_segments,
            )
        )
        return asdict(res)

    def rollback_generation(
        self,
        target_gen_id: str,
        expected_version: int,
        actor_unit: str = "dispatcher",
        reason_note: str = "catenary outage generation rollback",
        restore_catenary: bool = True,
    ) -> dict[str, Any]:
        res = self.gen_controller.rollback_generation(
            GenerationRollbackCommand(
                target_gen_id=target_gen_id,
                expected_version=expected_version,
                actor_unit=actor_unit,
                reason_note=reason_note,
                restore_catenary=restore_catenary,
            )
        )
        return asdict(res)

    def run_eval(self, queries_payload: list[dict[str, Any]], k: int = 3) -> dict[str, Any]:
        cases = [EvalQueryCase.from_dict(q) for q in queries_payload]
        summary = self.eval_harness.evaluate_suite(cases, k=k)
        return asdict(summary)

    def export_audit(self, target_path: str | Path) -> dict[str, Any]:
        res = self.audit_store.export_json_atomic(
            target_path=target_path,
            config_hash=self.current_config_hash(),
        )
        return asdict(res)

    def run_demo(self) -> dict[str, Any]:
        root = _project_root()
        mixed_data = load_json_file(root / "sample_data" / "skylight_delta_stream_mixed.json")
        eval_data = load_json_file(root / "sample_data" / "corridor_eval_queries.json")

        ingest_res = self.ingest_deltas(
            mixed_data["deltas"],
            extra_line_aliases=[tuple(p) for p in mixed_data.get("alias_edges_shuffled", ())],
        )
        revoke_res = self.revoke_catenary(
            order_id="CAT-DEMO-01",
            corridor_code="京沪高铁",
            outage_start_utc="2026-12-06T17:30:00Z",
            outage_end_utc="2026-12-06T18:30:00Z",
            reason="夜间接触网绝缘子临时抢修",
        )
        search_res = self.search_corridor(
            {
                "line_code": "京沪高铁",
                "km_start": 10.0,
                "km_end": 85.0,
                "rail_profile": "60kg",
                "curve_turnout_tags": ["turnout_18", "corrugation_short"],
                "top_k": 5,
            }
        )
        cur_ver = self.wal_db.current_generation().gen_version
        switch_res = self.switch_generation(
            target_gen_id="gen-20261207-01",
            expected_version=cur_ver,
            reason_note="publish compacted skylight generation",
        )
        rollback_res = self.rollback_generation(
            target_gen_id="gen-20261206-00",
            expected_version=switch_res["gen_version"],
            reason_note="rollback catenary revocation after restoration",
        )
        eval_res = self.run_eval(eval_data["queries"], k=int(eval_data.get("k", 3)))
        audit_verify = asdict(self.audit_store.verify_chain())

        return {
            "mode": "demo",
            "ingest": ingest_res,
            "catenary_revoke": revoke_res,
            "search": search_res,
            "generation_switch": switch_res,
            "generation_rollback": rollback_res,
            "eval": eval_res,
            "audit_verify": audit_verify,
        }

    def run_degraded_demo(self) -> dict[str, Any]:
        root = _project_root()
        mixed_data = load_json_file(root / "sample_data" / "skylight_delta_stream_mixed.json")
        eval_data = load_json_file(root / "sample_data" / "corridor_eval_queries.json")

        ingest_res = self.ingest_deltas(mixed_data["deltas"])
        stale_res = self.switch_generation(
            target_gen_id="gen-stale-attempt",
            expected_version=999,
            reason_note="simulated stale optimistic lock",
        )
        ood_res = self.ranker.score_single_query(
            [CandidateFeatureRow(slot_id="OOD-EXTREME", logit_override=-12.0)],
            query_id="ood-probe",
        )
        eval_res = self.run_eval(eval_data["queries"], k=int(eval_data.get("k", 3)))

        with tempfile.TemporaryDirectory() as tmp_dir:
            blocker = Path(tmp_dir) / "blocker_file"
            blocker.write_text("regular file blocking directory creation", encoding="utf-8")
            blocked_wal = CorridorWalDB(db_path=blocker / "nested.sqlite")
            blocked_status = blocked_wal.current_generation().storage_status
            blocked_wal.close()
            blocked_export = self.export_audit(blocker / "audit_export.json")

        return {
            "mode": "degraded",
            "rejected_deltas": ingest_res["rejected"],
            "stale_version_conflict": stale_res,
            "ood_rejection": asdict(ood_res),
            "blocked_wal_status": blocked_status,
            "blocked_export_status": blocked_export["status_code"],
            "blocked_export_degraded": blocked_export["degraded"],
            "eval_degenerate_buckets": eval_res["status_counts"],
        }
