"""Catenary power-off tombstone revocation and snapshot rollback service."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Iterable

from .contracts import (
    CatenaryTombstone,
    RevocationBatchReport,
    RollbackRestoreReport,
    UtcHalfOpenWindow,
)


def parse_utc_epoch(raw_ts: str) -> tuple[str, float]:
    """Parse ISO-8601 UTC/offset string into canonical UTC ISO string and epoch seconds."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError("timestamp must be a non-empty string")
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), dt_utc.timestamp()


def half_open_overlaps(start_a: float, end_a: float, start_b: float, end_b: float) -> bool:
    """Return True iff half-open intervals [start_a, end_a) and [start_b, end_b) intersect."""
    if start_a >= end_a or start_b >= end_b:
        return False
    return start_a < end_b and start_b < end_a


class CatenaryRevokerService:
    """Manages catenary power-off revocation tombstones and atomic rollback restoration."""

    def __init__(self) -> None:
        self._tombstones: dict[str, CatenaryTombstone] = {}
        self._snapshots: list[tuple[str, str, dict[str, CatenaryTombstone]]] = []
        self._snapshot_seq = 0

    def tombstone_digest(self) -> str:
        active_rows = [
            {
                "order_id": t.order_id,
                "corridor_code": t.corridor_code,
                "start": t.outage_start_utc,
                "end": t.outage_end_utc,
                "slots": list(t.affected_slot_ids),
            }
            for t in sorted(self._tombstones.values(), key=lambda x: x.order_id)
            if t.active
        ]
        payload = json.dumps(active_rows, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def active_tombstones(self) -> tuple[CatenaryTombstone, ...]:
        return tuple(
            t for t in sorted(self._tombstones.values(), key=lambda x: x.order_id) if t.active
        )

    def all_revoked_slot_ids(self) -> frozenset[str]:
        revoked: set[str] = set()
        for t in self._tombstones.values():
            if t.active:
                revoked.update(t.affected_slot_ids)
        return frozenset(revoked)

    def _capture_snapshot(self, trigger_order_id: str) -> str:
        self._snapshot_seq += 1
        snap_id = f"cat-snap-{self._snapshot_seq:04d}"
        frozen_copy = dict(self._tombstones)
        self._snapshots.append((snap_id, trigger_order_id, frozen_copy))
        return snap_id

    def apply_revocation_order(
        self,
        order_id: str,
        corridor_code: str,
        outage_start_utc: str,
        outage_end_utc: str,
        candidate_windows: Iterable[UtcHalfOpenWindow],
        gen_id: str = "gen-20261206-00",
        reason: str = "catenary power-off order",
    ) -> RevocationBatchReport:
        if not order_id.strip():
            raise ValueError("order_id must be non-empty")
        start_iso, start_ep = parse_utc_epoch(outage_start_utc)
        end_iso, end_ep = parse_utc_epoch(outage_end_utc)
        if start_ep >= end_ep:
            raise ValueError(f"invalid half-open outage window [{start_iso}, {end_iso})")

        self._capture_snapshot(order_id)
        norm_corridor = corridor_code.strip().upper() if corridor_code.isascii() else corridor_code.strip()

        revoked_ids: list[str] = []
        unaffected_ids: list[str] = []

        for win in candidate_windows:
            _, w_start = parse_utc_epoch(win.window_start_utc)
            _, w_end = parse_utc_epoch(win.window_end_utc)
            win_corridor = (
                win.corridor_code.strip().upper()
                if win.corridor_code.isascii()
                else win.corridor_code.strip()
            )
            corridor_match = norm_corridor == "ALL" or win_corridor == norm_corridor
            if corridor_match and half_open_overlaps(w_start, w_end, start_ep, end_ep):
                revoked_ids.append(win.slot_id)
            else:
                unaffected_ids.append(win.slot_id)

        revoked_sorted = tuple(sorted(set(revoked_ids)))
        unaffected_sorted = tuple(sorted(set(unaffected_ids) - set(revoked_sorted)))

        self._tombstones[order_id] = CatenaryTombstone(
            order_id=order_id,
            corridor_code=norm_corridor,
            outage_start_utc=start_iso,
            outage_end_utc=end_iso,
            outage_start_epoch=start_ep,
            outage_end_epoch=end_ep,
            gen_id=gen_id,
            reason=reason,
            active=True,
            affected_slot_ids=revoked_sorted,
        )

        return RevocationBatchReport(
            order_id=order_id,
            corridor_code=norm_corridor,
            outage_start_utc=start_iso,
            outage_end_utc=end_iso,
            revoked_slot_ids=revoked_sorted,
            unaffected_slot_ids=unaffected_sorted,
            active_tombstone_count=len(self.active_tombstones()),
            tombstone_digest=self.tombstone_digest(),
            status_code="OK",
        )

    def is_window_revoked(
        self,
        slot_id: str,
        corridor_code: str,
        window_start_utc: str,
        window_end_utc: str,
    ) -> tuple[bool, str | None]:
        w_start_iso, w_start = parse_utc_epoch(window_start_utc)
        w_end_iso, w_end = parse_utc_epoch(window_end_utc)
        if w_start >= w_end:
            return True, "INVALID_HALF_OPEN_WINDOW"
        norm_corridor = corridor_code.strip().upper() if corridor_code.isascii() else corridor_code.strip()

        for tomb in self.active_tombstones():
            if slot_id in tomb.affected_slot_ids:
                return True, tomb.order_id
            corridor_match = tomb.corridor_code == "ALL" or tomb.corridor_code == norm_corridor
            if corridor_match and half_open_overlaps(
                w_start, w_end, tomb.outage_start_epoch, tomb.outage_end_epoch
            ):
                return True, tomb.order_id
        _ = (w_start_iso, w_end_iso)
        return False, None

    def rollback_last_revocation(self) -> RollbackRestoreReport:
        if not self._snapshots:
            return RollbackRestoreReport(
                restored_from_snapshot="",
                target_order_id="",
                restored_tombstone_count=len(self.active_tombstones()),
                reactivated_slot_ids=(),
                tombstone_digest=self.tombstone_digest(),
                status_code="NO_SNAPSHOT_AVAILABLE",
            )
        before_revoked = set(self.all_revoked_slot_ids())
        snap_id, trigger_order, prior_state = self._snapshots.pop()
        self._tombstones = dict(prior_state)
        after_revoked = set(self.all_revoked_slot_ids())
        reactivated = tuple(sorted(before_revoked - after_revoked))
        return RollbackRestoreReport(
            restored_from_snapshot=snap_id,
            target_order_id=trigger_order,
            restored_tombstone_count=len(self.active_tombstones()),
            reactivated_slot_ids=reactivated,
            tombstone_digest=self.tombstone_digest(),
            status_code="OK",
            metadata={"mode": "snapshot_pop"},
        )

    def rollback_order(self, order_id: str) -> RollbackRestoreReport:
        if order_id not in self._tombstones:
            return RollbackRestoreReport(
                restored_from_snapshot="",
                target_order_id=order_id,
                restored_tombstone_count=len(self.active_tombstones()),
                reactivated_slot_ids=(),
                tombstone_digest=self.tombstone_digest(),
                status_code="ORDER_NOT_FOUND",
            )
        for idx in range(len(self._snapshots) - 1, -1, -1):
            snap_id, trigger_order, prior_state = self._snapshots[idx]
            if trigger_order == order_id:
                before_revoked = set(self.all_revoked_slot_ids())
                self._tombstones = dict(prior_state)
                del self._snapshots[idx:]
                after_revoked = set(self.all_revoked_slot_ids())
                reactivated = tuple(sorted(before_revoked - after_revoked))
                return RollbackRestoreReport(
                    restored_from_snapshot=snap_id,
                    target_order_id=order_id,
                    restored_tombstone_count=len(self.active_tombstones()),
                    reactivated_slot_ids=reactivated,
                    tombstone_digest=self.tombstone_digest(),
                    status_code="OK",
                    metadata={"mode": "order_restore"},
                )
        tomb = self._tombstones[order_id]
        self._tombstones[order_id] = CatenaryTombstone(
            order_id=tomb.order_id,
            corridor_code=tomb.corridor_code,
            outage_start_utc=tomb.outage_start_utc,
            outage_end_utc=tomb.outage_end_utc,
            outage_start_epoch=tomb.outage_start_epoch,
            outage_end_epoch=tomb.outage_end_epoch,
            gen_id=tomb.gen_id,
            reason=tomb.reason,
            active=False,
            affected_slot_ids=tomb.affected_slot_ids,
        )
        return RollbackRestoreReport(
            restored_from_snapshot="direct-deactivate",
            target_order_id=order_id,
            restored_tombstone_count=len(self.active_tombstones()),
            reactivated_slot_ids=tomb.affected_slot_ids,
            tombstone_digest=self.tombstone_digest(),
            status_code="OK",
            metadata={"mode": "deactivate"},
        )
