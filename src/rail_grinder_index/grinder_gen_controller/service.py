"""Optimistic WAL generation controller with config_hash invalidation broadcast."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from typing import Any, Iterable

from ..catenary_revoker.service import CatenaryRevokerService
from ..corridor_wal_db import CorridorWalDB
from ..km_corridor_inv_idx.service import KmCorridorIndexService
from ..skylight_slot_retriever.service import SkylightSlotRetrieverService
from ..track_audit_store.service import TrackAuditStoreService
from .contracts import (
    GenerationRollbackCommand,
    GenerationSwitchCommand,
    GenerationTransitionResult,
)


class PipelineCycleError(ValueError):
    """Raised when stage dependency graph contains a cycle."""


DEFAULT_STAGE_DAG: dict[str, tuple[str, ...]] = {
    "grinder_delta_ingestor": (),
    "catenary_revoker": (),
    "backfill_dispatch_planner": ("catenary_revoker", "grinder_delta_ingestor"),
    "km_corridor_inv_idx": ("grinder_delta_ingestor",),
    "skylight_slot_retriever": ("km_corridor_inv_idx", "catenary_revoker"),
    "pass_yield_ranker": ("skylight_slot_retriever",),
    "grinder_gen_controller": (
        "km_corridor_inv_idx",
        "skylight_slot_retriever",
        "track_audit_store",
    ),
    "track_audit_store": (),
    "grinder_eval_harness": ("skylight_slot_retriever",),
}


def validate_stage_dag(graph: dict[str, Iterable[str]]) -> list[str]:
    """Validate stage dependency DAG and return topological order; raise PipelineCycleError on cycles."""
    nodes = sorted(graph.keys())
    indegree: dict[str, int] = {n: 0 for n in nodes}
    dependents: dict[str, list[str]] = {n: [] for n in nodes}
    for node, deps in graph.items():
        for dep in deps:
            if dep not in indegree:
                indegree[dep] = 0
                dependents[dep] = []
            dependents[dep].append(node)
            indegree[node] += 1

    queue = deque(sorted(n for n, deg in indegree.items() if deg == 0))
    order: list[str] = []
    while queue:
        cur = queue.popleft()
        order.append(cur)
        for nxt in sorted(dependents.get(cur, ())):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(indegree):
        cyclic = sorted(n for n, deg in indegree.items() if deg > 0)
        raise PipelineCycleError(f"Cycle detected in stage DAG involving: {', '.join(cyclic)}")
    return order


def compute_config_hash(
    policy: dict[str, Any],
    gen_id: str,
    gen_version: int,
    tombstone_digest: str,
) -> str:
    """Compute deterministic SHA-256 config fingerprint across policy, generation, and tombstones."""
    canonical = json.dumps(
        {
            "policy": policy,
            "gen_id": gen_id,
            "gen_version": gen_version,
            "tombstone_digest": tombstone_digest,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]


class GrinderGenControllerService:
    """Coordinates WAL optimistic generation switching, rollback, and cache invalidation."""

    def __init__(
        self,
        wal_db: CorridorWalDB,
        index_service: KmCorridorIndexService,
        retriever_service: SkylightSlotRetrieverService,
        audit_service: TrackAuditStoreService,
        revoker_service: CatenaryRevokerService,
        policy_dict: dict[str, Any] | None = None,
        stage_dag: dict[str, Iterable[str]] | None = None,
    ) -> None:
        self.wal_db = wal_db
        self.index_service = index_service
        self.retriever_service = retriever_service
        self.audit_service = audit_service
        self.revoker_service = revoker_service
        self.policy_dict: dict[str, Any] = dict(policy_dict or {})
        self.stage_dag: dict[str, tuple[str, ...]] = (
            {k: tuple(v) for k, v in stage_dag.items()} if stage_dag else dict(DEFAULT_STAGE_DAG)
        )
        validate_stage_dag(self.stage_dag)
        state = self.wal_db.current_generation()
        self._sync_downstream_caches(state.config_digest, state.active_gen_id)

    def _sync_downstream_caches(self, new_hash: str, gen_id: str) -> dict[str, int]:
        c1 = self.index_service.invalidate_cache(new_hash, gen_id=gen_id)
        c2 = self.retriever_service.invalidate_cache(new_hash)
        c3 = self.audit_service.invalidate_cache(new_hash)
        return {
            "km_corridor_inv_idx": c1,
            "skylight_slot_retriever": c2,
            "track_audit_store": c3,
        }

    def current_status(self) -> dict[str, Any]:
        state = self.wal_db.current_generation()
        return {
            "active_gen_id": state.active_gen_id,
            "gen_version": state.gen_version,
            "config_hash": state.config_digest,
            "switched_utc": state.switched_utc,
            "reason_note": state.reason_note,
            "degraded_storage": state.degraded_storage,
            "storage_status": state.storage_status,
        }

    def switch_generation(self, cmd: GenerationSwitchCommand) -> GenerationTransitionResult:
        validate_stage_dag(self.stage_dag)
        if not cmd.target_gen_id.strip():
            state = self.wal_db.current_generation()
            return GenerationTransitionResult(
                committed=False,
                action_kind="SWITCH",
                active_gen_id=state.active_gen_id,
                gen_version=state.gen_version,
                config_hash=state.config_digest,
                status_code="INVALID_TARGET_GENERATION",
                degraded_storage=state.degraded_storage,
                storage_status=state.storage_status,
            )

        next_hash = compute_config_hash(
            self.policy_dict,
            cmd.target_gen_id,
            cmd.expected_version + 1,
            self.revoker_service.tombstone_digest(),
        )
        ok, new_state, status = self.wal_db.commit_generation_transition(
            target_gen_id=cmd.target_gen_id,
            expected_version=cmd.expected_version,
            config_digest=next_hash,
            action_kind="SWITCH",
            actor_unit=cmd.actor_unit,
            reason_note=cmd.reason_note,
            payload={"compact_segments": cmd.compact_segments},
        )
        if not ok:
            return GenerationTransitionResult(
                committed=False,
                action_kind="SWITCH",
                active_gen_id=new_state.active_gen_id,
                gen_version=new_state.gen_version,
                config_hash=new_state.config_digest,
                status_code=status,
                degraded_storage=new_state.degraded_storage,
                storage_status=new_state.storage_status,
            )

        if cmd.compact_segments:
            self.index_service.merge_segments_atomic(new_state.active_gen_id, new_state.config_digest)
        cleared = self._sync_downstream_caches(new_state.config_digest, new_state.active_gen_id)
        self.audit_service.record_event(
            event_kind="GEN_SWITCH",
            gen_id=new_state.active_gen_id,
            config_hash=new_state.config_digest,
            detail={
                "gen_version": new_state.gen_version,
                "actor_unit": cmd.actor_unit,
                "reason_note": cmd.reason_note,
                "cleared": cleared,
            },
        )
        return GenerationTransitionResult(
            committed=True,
            action_kind="SWITCH",
            active_gen_id=new_state.active_gen_id,
            gen_version=new_state.gen_version,
            config_hash=new_state.config_digest,
            status_code="OK",
            invalidated_modules=(
                "km_corridor_inv_idx",
                "skylight_slot_retriever",
                "track_audit_store",
            ),
            cleared_cache_entries=cleared,
            degraded_storage=new_state.degraded_storage,
            storage_status=new_state.storage_status,
        )

    def rollback_generation(self, cmd: GenerationRollbackCommand) -> GenerationTransitionResult:
        validate_stage_dag(self.stage_dag)
        if cmd.restore_catenary:
            self.revoker_service.rollback_last_revocation()
        next_hash = compute_config_hash(
            self.policy_dict,
            cmd.target_gen_id,
            cmd.expected_version + 1,
            self.revoker_service.tombstone_digest(),
        )
        ok, new_state, status = self.wal_db.commit_generation_transition(
            target_gen_id=cmd.target_gen_id,
            expected_version=cmd.expected_version,
            config_digest=next_hash,
            action_kind="ROLLBACK",
            actor_unit=cmd.actor_unit,
            reason_note=cmd.reason_note,
            payload={"restore_catenary": cmd.restore_catenary},
        )
        if not ok:
            return GenerationTransitionResult(
                committed=False,
                action_kind="ROLLBACK",
                active_gen_id=new_state.active_gen_id,
                gen_version=new_state.gen_version,
                config_hash=new_state.config_digest,
                status_code=status,
                degraded_storage=new_state.degraded_storage,
                storage_status=new_state.storage_status,
            )

        cleared = self._sync_downstream_caches(new_state.config_digest, new_state.active_gen_id)
        self.audit_service.record_event(
            event_kind="GEN_ROLLBACK",
            gen_id=new_state.active_gen_id,
            config_hash=new_state.config_digest,
            detail={
                "gen_version": new_state.gen_version,
                "actor_unit": cmd.actor_unit,
                "reason_note": cmd.reason_note,
                "restore_catenary": cmd.restore_catenary,
                "cleared": cleared,
            },
        )
        return GenerationTransitionResult(
            committed=True,
            action_kind="ROLLBACK",
            active_gen_id=new_state.active_gen_id,
            gen_version=new_state.gen_version,
            config_hash=new_state.config_digest,
            status_code="OK",
            invalidated_modules=(
                "km_corridor_inv_idx",
                "skylight_slot_retriever",
                "track_audit_store",
            ),
            cleared_cache_entries=cleared,
            degraded_storage=new_state.degraded_storage,
            storage_status=new_state.storage_status,
        )

    def update_policy_and_broadcast(
        self,
        policy_patch: dict[str, Any],
        expected_version: int,
        actor_unit: str = "policy-admin",
    ) -> GenerationTransitionResult:
        validate_stage_dag(self.stage_dag)
        merged_policy = dict(self.policy_dict)
        merged_policy.update(policy_patch)
        cur = self.wal_db.current_generation()
        next_hash = compute_config_hash(
            merged_policy,
            cur.active_gen_id,
            expected_version + 1,
            self.revoker_service.tombstone_digest(),
        )
        ok, new_state, status = self.wal_db.commit_generation_transition(
            target_gen_id=cur.active_gen_id,
            expected_version=expected_version,
            config_digest=next_hash,
            action_kind="POLICY_UPDATE",
            actor_unit=actor_unit,
            reason_note="policy parameter update",
            payload={"patch_keys": sorted(policy_patch.keys())},
        )
        if not ok:
            return GenerationTransitionResult(
                committed=False,
                action_kind="POLICY_UPDATE",
                active_gen_id=new_state.active_gen_id,
                gen_version=new_state.gen_version,
                config_hash=new_state.config_digest,
                status_code=status,
                degraded_storage=new_state.degraded_storage,
                storage_status=new_state.storage_status,
            )
        self.policy_dict = merged_policy
        cleared = self._sync_downstream_caches(new_state.config_digest, new_state.active_gen_id)
        self.audit_service.record_event(
            event_kind="POLICY_UPDATE",
            gen_id=new_state.active_gen_id,
            config_hash=new_state.config_digest,
            detail={"patch_keys": sorted(policy_patch.keys()), "cleared": cleared},
        )
        return GenerationTransitionResult(
            committed=True,
            action_kind="POLICY_UPDATE",
            active_gen_id=new_state.active_gen_id,
            gen_version=new_state.gen_version,
            config_hash=new_state.config_digest,
            status_code="OK",
            invalidated_modules=(
                "km_corridor_inv_idx",
                "skylight_slot_retriever",
                "track_audit_store",
            ),
            cleared_cache_entries=cleared,
            degraded_storage=new_state.degraded_storage,
            storage_status=new_state.storage_status,
        )
