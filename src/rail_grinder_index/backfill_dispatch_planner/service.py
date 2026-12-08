"""Backfill dispatch planner.

Rebuilds a runnable night shift for the on-duty grinder car after a catenary
power-off revocation. The planner is a pure adjudication layer on top of the
existing catenary tombstones and the latest skylight slot snapshot, so it never
trusts stale timestamps carried by the caller.

Guarantees implemented here:

1. Schedule-version reschedules are applied against the *current* slot snapshot
   before any dispatch decision; a slot that moved to a new window is never
   dispatched at its old time, and is reported as ``RESCHEDULE_NOT_FOUND`` when
   the new version no longer contains it.
2. ``request_id`` provides idempotency: a timed-out retry of the same power-off
   order replays the previously committed plan instead of creating a second
   effective backfill order.
3. Revoked high-priority windows are removed before weighted interval
   scheduling, so they can never block lower-priority windows that otherwise fit
   the shift (weighted interval scheduling maximizes total grind workload).
4. Crew-confirmed arrangements that remain valid are retained without re-prep;
   only arrangements that actually changed are marked for crew re-preparation,
   while the freed capacity is refilled with the highest-workload feasible
   windows so the car does not miss slots that complete the night's workload.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..catenary_revoker.service import CatenaryRevokerService, half_open_overlaps, parse_utc_epoch
from ..grinder_delta_ingestor.contracts import SkylightSlotRecord
from .contracts import (
    BackfillAction,
    BackfillPlan,
    BackfillRequest,
    PlannedShiftEntry,
    RescheduleEntry,
)

STATUS_OK = "OK"
STATUS_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
STATUS_NO_SLOT = "NO_FILLABLE_SLOT"

# Action / reason vocabulary.
ACTION_DROP = "DROP"
ACTION_RETAIN = "RETAIN"
ACTION_REFILL = "REFILL"
ACTION_SKIP = "SKIP"

REASON_REVOKED = "CATENARY_TOMBSTONE_REVOKED"
REASON_RESCHEDULED = "VERSION_WINDOW_RESCHEDULED"
REASON_RESCHEDULE_NOT_FOUND = "RESCHEDULE_NOT_FOUND"
REASON_OUTSIDE_SHIFT = "OUTSIDE_NIGHT_SHIFT"
REASON_CONFIRMED = "CREW_CONFIRMED_UNCHANGED"
REASON_WORKLOAD_OPTIMAL = "WEIGHTED_INTERVAL_WORKLOAD_OPTIMAL"
REASON_SHIFT_CONFLICT = "OVERLAPS_RETAINED_ARRANGEMENT"
REASON_LOWER_WORKLOAD = "LOWER_WORKLOAD_ALTERNATIVE"


class BackfillDispatchPlannerService:
    """Adjudicates which crew arrangements to move and which slots to refill."""

    def __init__(self, revoker_service: CatenaryRevokerService) -> None:
        self.revoker_service = revoker_service
        # Effective backfill orders keyed by the client-supplied idempotency key.
        self._committed_plans: dict[str, BackfillPlan] = {}
        # First-seen request_id per outage order, so retries that forget the key
        # still cannot create a second effective order for the same outage.
        self._order_request_index: dict[str, str] = {}

    # ------------------------------------------------------------------ views

    def committed_plan(self, request_id: str) -> BackfillPlan | None:
        return self._committed_plans.get(request_id)

    def committed_plan_for_order(self, outage_order_id: str) -> BackfillPlan | None:
        mapped = self._order_request_index.get(outage_order_id)
        return self._committed_plans[mapped] if mapped is not None else None

    def effective_order_count(self) -> int:
        return len(self._committed_plans)

    # ------------------------------------------------------------- validation

    @staticmethod
    def _require_nonempty(value: str, field_name: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError(f"{field_name} must be a non-empty string")
        return text

    def _build_effective_slots(
        self,
        snapshot: dict[str, SkylightSlotRecord],
        reschedules: tuple[RescheduleEntry, ...],
    ) -> tuple[dict[str, SkylightSlotRecord], list[BackfillAction], list[str]]:
        """Apply schedule-version moves onto the *current* snapshot windows."""
        effective: dict[str, SkylightSlotRecord] = dict(snapshot)
        actions: list[BackfillAction] = []
        blocked: list[str] = []
        for entry in reschedules:
            new_start_iso, new_start = parse_utc_epoch(entry.new_window_start_utc)
            new_end_iso, new_end = parse_utc_epoch(entry.new_window_end_utc)
            if new_start >= new_end:
                raise ValueError(
                    f"reschedule for {entry.slot_id} is not a valid half-open window "
                    f"[{new_start_iso}, {new_end_iso})"
                )
            current = snapshot.get(entry.slot_id)
            if current is None:
                blocked.append(entry.slot_id)
                actions.append(
                    BackfillAction(
                        action_kind=ACTION_SKIP,
                        slot_id=entry.slot_id,
                        window_start_utc=new_start_iso,
                        window_end_utc=new_end_iso,
                        reason_code=REASON_RESCHEDULE_NOT_FOUND,
                        detail=(
                            f"version {entry.version_id or '?'} moved the slot, but it no longer "
                            "exists in the active slot snapshot; old window must not be dispatched"
                        ),
                    )
                )
                continue
            effective[entry.slot_id] = SkylightSlotRecord(
                slot_id=current.slot_id,
                sequence_no=current.sequence_no,
                line_code=current.line_code,
                start_station=current.start_station,
                end_station=current.end_station,
                km_start=current.km_start,
                km_end=current.km_end,
                rail_profile=current.rail_profile,
                stone_count=current.stone_count,
                in_tunnel=current.in_tunnel,
                grind_passes=current.grind_passes,
                window_start_utc=new_start_iso,
                window_end_utc=new_end_iso,
                curve_turnout_tags=current.curve_turnout_tags,
                base_priority=current.base_priority,
                exposure_position=current.exposure_position,
                raw_line_code=current.raw_line_code,
                raw_start_station=current.raw_start_station,
                raw_end_station=current.raw_end_station,
            )
            actions.append(
                BackfillAction(
                    action_kind=ACTION_SKIP,
                    slot_id=entry.slot_id,
                    window_start_utc=new_start_iso,
                    window_end_utc=new_end_iso,
                    reason_code=REASON_RESCHEDULED,
                    detail=(
                        f"version {entry.version_id or '?'} rescheduled the slot "
                        f"from {current.window_start_utc}~{current.window_end_utc}; "
                        "only the new window is eligible for dispatch"
                    ),
                    grind_passes=current.grind_passes,
                    base_priority=current.base_priority,
                )
            )
        return effective, actions, blocked

    def _within_shift(
        self,
        start: float,
        end: float,
        shift_start: float,
        shift_end: float,
    ) -> bool:
        # A grinder car can only take a slot fully contained in tonight's shift.
        return start >= shift_start and end <= shift_end

    def _matches_filters(
        self,
        rec: SkylightSlotRecord,
        required_rail_profile: str,
        required_stone_count: int | None,
    ) -> bool:
        if required_rail_profile and rec.rail_profile != required_rail_profile:
            return False
        if required_stone_count is not None and rec.stone_count != required_stone_count:
            return False
        return True

    # ------------------------------------------------ weighted interval solver

    def _solve_weighted_intervals(
        self,
        candidates: list[SkylightSlotRecord],
    ) -> tuple[list[SkylightSlotRecord], set[str]]:
        """Maximize total grind passes over pairwise non-overlapping half-open windows.

        Weighted interval scheduling on half-open windows: two slots are
        compatible when the previous ends no later than the next starts. Ties are
        broken by higher average base priority and then slot_id, giving a
        deterministic adjudication independent of input ordering.
        """
        if not candidates:
            return [], set()
        ordered = sorted(candidates, key=lambda r: (parse_utc_epoch(r.window_end_utc)[1], r.slot_id))
        ends = [parse_utc_epoch(r.window_end_utc)[1] for r in ordered]
        starts = [parse_utc_epoch(r.window_start_utc)[1] for r in ordered]

        # predecessor: latest index whose end <= current start (half-open adjacency allowed)
        predecessor: list[int] = []
        for i in range(len(ordered)):
            lo, hi, found = 0, i - 1, -1
            while lo <= hi:
                mid = (lo + hi) // 2
                if ends[mid] <= starts[i]:
                    found = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            predecessor.append(found)

        # State tuple: (total passes, total priority*1000, slot count, concatenated slot ids)
        # Maximizing lexicographically yields max workload, then higher priority,
        # then the larger set, then a stable id ordering.
        dp: list[tuple[int, int, int, str]] = []
        take: list[bool] = []
        for i, rec in enumerate(ordered):
            p = predecessor[i]
            take_passes = rec.grind_passes + (dp[p][0] if p >= 0 else 0)
            take_priority = int(round(rec.base_priority * 1000)) + (dp[p][1] if p >= 0 else 0)
            take_count = 1 + (dp[p][2] if p >= 0 else 0)
            take_ids = (dp[p][3] if p >= 0 else "") + f"|{rec.slot_id}"
            take_state = (take_passes, take_priority, take_count, take_ids)
            skip_state = dp[i - 1] if i > 0 else (0, 0, 0, "")
            if take_state > skip_state:
                dp.append(take_state)
                take.append(True)
            else:
                dp.append(skip_state)
                take.append(False)

        chosen: list[SkylightSlotRecord] = []
        i = len(ordered) - 1
        while i >= 0:
            if take[i]:
                chosen.append(ordered[i])
                i = predecessor[i]
            else:
                i -= 1
        chosen.reverse()
        chosen_ids = {r.slot_id for r in chosen}
        skipped = {r.slot_id for r in ordered if r.slot_id not in chosen_ids}
        return chosen, skipped

    def _is_currently_revoked(
        self,
        rec: SkylightSlotRecord,
        rescheduled_ids: set[str],
    ) -> tuple[bool, str | None]:
        """Decide revocation against the slot's *current* window.

        Tombstones record the slot ids hit at the order's arrival time. For a
        rescheduled slot that id binding is stale: the authoritative test becomes
        a fresh half-open overlap between the new-version window and the outage
        interval, so a slot moved clear of the outage is dispatchable while one
        moved into it stays blocked.
        """
        if rec.slot_id in rescheduled_ids:
            _, w_start = parse_utc_epoch(rec.window_start_utc)
            _, w_end = parse_utc_epoch(rec.window_end_utc)
            for tomb in self.revoker_service.active_tombstones():
                corridor_match = (
                    tomb.corridor_code == "ALL" or tomb.corridor_code == rec.line_code
                )
                if corridor_match and half_open_overlaps(
                    w_start, w_end, tomb.outage_start_epoch, tomb.outage_end_epoch
                ):
                    return True, tomb.order_id
            return False, None
        return self.revoker_service.is_window_revoked(
            rec.slot_id, rec.line_code, rec.window_start_utc, rec.window_end_utc
        )

    # ------------------------------------------------------------------- entry

    def plan_backfill(
        self,
        request: BackfillRequest,
        slot_snapshot: dict[str, SkylightSlotRecord],
        *,
        active_gen_id: str,
        gen_version: int,
        config_hash: str,
    ) -> BackfillPlan:
        request_id = self._require_nonempty(request.request_id, "request_id")
        outage_order_id = self._require_nonempty(request.outage_order_id, "outage_order_id")

        # Idempotency: same request_id or a retry of an already-handled outage
        # order must never produce a second effective backfill order.
        existing = self._committed_plans.get(request_id)
        if existing is not None:
            return self._as_replay(existing)
        prior_for_order = self.committed_plan_for_order(outage_order_id)
        if prior_for_order is not None:
            return self._as_replay(prior_for_order)

        shift_start_iso, shift_start = parse_utc_epoch(request.shift_start_utc)
        shift_end_iso, shift_end = parse_utc_epoch(request.shift_end_utc)
        if shift_start >= shift_end:
            raise ValueError(
                f"invalid night shift half-open window [{shift_start_iso}, {shift_end_iso})"
            )

        effective_slots, actions, blocked_reschedule = self._build_effective_slots(
            slot_snapshot, request.reschedules
        )
        rescheduled_ids = {entry.slot_id for entry in request.reschedules}

        # Only confirmed crew arrangements are force-retained; unconfirmed ones
        # stay in the general refill pool and compete on workload.
        confirmed_arrangements = tuple(item for item in request.crew_arrangements if item.confirmed)

        # ------------------------------------------------ phase 1: adjudicate confirmed arrangements
        retained: list[SkylightSlotRecord] = []
        retained_crews: dict[str, str] = {}
        displaced: list[str] = []
        re_prepare: list[str] = []
        occupied: list[tuple[float, float]] = []

        for arrangement in confirmed_arrangements:
            slot_id = arrangement.slot_id
            rec = effective_slots.get(slot_id)
            if rec is None:
                displaced.append(slot_id)
                re_prepare.append(slot_id)
                actions.append(
                    BackfillAction(
                        action_kind=ACTION_DROP,
                        slot_id=slot_id,
                        window_start_utc="",
                        window_end_utc="",
                        reason_code=REASON_RESCHEDULE_NOT_FOUND,
                        detail="confirmed slot absent from the active generation; re-prepare crew",
                        crew_team=arrangement.crew_team,
                    )
                )
                continue

            _, rec_start = parse_utc_epoch(rec.window_start_utc)
            _, rec_end = parse_utc_epoch(rec.window_end_utc)
            revoked, _ = self._is_currently_revoked(rec, rescheduled_ids)
            if revoked:
                displaced.append(slot_id)
                re_prepare.append(slot_id)
                actions.append(
                    BackfillAction(
                        action_kind=ACTION_DROP,
                        slot_id=slot_id,
                        window_start_utc=rec.window_start_utc,
                        window_end_utc=rec.window_end_utc,
                        reason_code=REASON_REVOKED,
                        detail=f"tombstone of order {outage_order_id} revoked this arrangement",
                        grind_passes=rec.grind_passes,
                        base_priority=rec.base_priority,
                        crew_team=arrangement.crew_team,
                    )
                )
                continue
            if not self._within_shift(rec_start, rec_end, shift_start, shift_end):
                displaced.append(slot_id)
                re_prepare.append(slot_id)
                actions.append(
                    BackfillAction(
                        action_kind=ACTION_DROP,
                        slot_id=slot_id,
                        window_start_utc=rec.window_start_utc,
                        window_end_utc=rec.window_end_utc,
                        reason_code=REASON_OUTSIDE_SHIFT,
                        detail="rescheduled window falls outside tonight's shift; re-prepare crew",
                        grind_passes=rec.grind_passes,
                        base_priority=rec.base_priority,
                        crew_team=arrangement.crew_team,
                    )
                )
                continue
            if any(
                half_open_overlaps(rec_start, rec_end, busy_start, busy_end)
                for busy_start, busy_end in occupied
            ):
                displaced.append(slot_id)
                re_prepare.append(slot_id)
                actions.append(
                    BackfillAction(
                        action_kind=ACTION_DROP,
                        slot_id=slot_id,
                        window_start_utc=rec.window_start_utc,
                        window_end_utc=rec.window_end_utc,
                        reason_code=REASON_SHIFT_CONFLICT,
                        detail="rescheduled window now overlaps another retained arrangement",
                        grind_passes=rec.grind_passes,
                        base_priority=rec.base_priority,
                        crew_team=arrangement.crew_team,
                    )
                )
                continue

            retained.append(rec)
            retained_crews[slot_id] = arrangement.crew_team
            occupied.append((rec_start, rec_end))
            actions.append(
                BackfillAction(
                    action_kind=ACTION_RETAIN,
                    slot_id=slot_id,
                    window_start_utc=rec.window_start_utc,
                    window_end_utc=rec.window_end_utc,
                    reason_code=REASON_CONFIRMED,
                    detail="crew-confirmed arrangement still valid; kept without re-prep",
                    grind_passes=rec.grind_passes,
                    base_priority=rec.base_priority,
                    crew_team=arrangement.crew_team,
                )
            )

        # ------------------------------------------------ phase 2: build the refill candidate pool
        # Every revoked slot is excluded here, so a high-priority revoked window
        # can never block a feasible lower-priority refill.
        excluded_ids = {r.slot_id for r in retained} | set(displaced)
        refill_candidates: list[SkylightSlotRecord] = []
        revoked_ids: set[str] = set()
        for rec in effective_slots.values():
            if rec.slot_id in excluded_ids or rec.slot_id in blocked_reschedule:
                continue
            _, rec_start = parse_utc_epoch(rec.window_start_utc)
            _, rec_end = parse_utc_epoch(rec.window_end_utc)
            revoked, _ = self._is_currently_revoked(rec, rescheduled_ids)
            if revoked:
                revoked_ids.add(rec.slot_id)
                continue
            if not self._within_shift(rec_start, rec_end, shift_start, shift_end):
                continue
            if not self._matches_filters(
                rec, request.required_rail_profile, request.required_stone_count
            ):
                continue
            if any(
                half_open_overlaps(rec_start, rec_end, busy_start, busy_end)
                for busy_start, busy_end in occupied
            ):
                continue
            refill_candidates.append(rec)

        chosen, skipped = self._solve_weighted_intervals(refill_candidates)

        # ------------------------------------------------ phase 3: assemble the runnable shift
        planned_records: list[SkylightSlotRecord] = list(retained)
        for rec in chosen:
            planned_records.append(rec)
            actions.append(
                BackfillAction(
                    action_kind=ACTION_REFILL,
                    slot_id=rec.slot_id,
                    window_start_utc=rec.window_start_utc,
                    window_end_utc=rec.window_end_utc,
                    reason_code=REASON_WORKLOAD_OPTIMAL,
                    detail="selected by weighted interval scheduling to maximize nightly grind passes",
                    grind_passes=rec.grind_passes,
                    base_priority=rec.base_priority,
                )
            )
        for rec in sorted(
            (r for r in refill_candidates if r.slot_id in skipped),
            key=lambda r: r.slot_id,
        ):
            actions.append(
                BackfillAction(
                    action_kind=ACTION_SKIP,
                    slot_id=rec.slot_id,
                    window_start_utc=rec.window_start_utc,
                    window_end_utc=rec.window_end_utc,
                    reason_code=REASON_LOWER_WORKLOAD,
                    detail="not part of the maximum-workload conflict-free combination",
                    grind_passes=rec.grind_passes,
                    base_priority=rec.base_priority,
                )
            )

        planned_records.sort(
            key=lambda r: (parse_utc_epoch(r.window_start_utc)[1], r.slot_id)
        )
        planned_entries: list[PlannedShiftEntry] = []
        for seq, rec in enumerate(planned_records, start=1):
            origin = "CONFIRMED" if rec.slot_id in retained_crews else "BACKFILL"
            planned_entries.append(
                PlannedShiftEntry(
                    slot_id=rec.slot_id,
                    sequence_no=seq,
                    window_start_utc=rec.window_start_utc,
                    window_end_utc=rec.window_end_utc,
                    line_code=rec.line_code,
                    km_start=rec.km_start,
                    km_end=rec.km_end,
                    rail_profile=rec.rail_profile,
                    stone_count=rec.stone_count,
                    grind_passes=rec.grind_passes,
                    base_priority=rec.base_priority,
                    origin=origin,
                    crew_team=retained_crews.get(rec.slot_id, ""),
                )
            )

        refill_ids = tuple(r.slot_id for r in chosen)
        retained_ids = tuple(r.slot_id for r in retained)
        displaced_sorted = tuple(sorted(set(displaced)))
        re_prepare_sorted = tuple(sorted(set(re_prepare)))
        blocked_sorted = tuple(sorted(set(blocked_reschedule)))
        revoked_sorted = tuple(sorted(revoked_ids))
        total_passes = sum(entry.grind_passes for entry in planned_entries)
        status_code = STATUS_OK if planned_entries else STATUS_NO_SLOT
        plan_digest = self._digest(
            request_id=request_id,
            outage_order_id=outage_order_id,
            vehicle_id=request.vehicle_id,
            shift_start_iso=shift_start_iso,
            shift_end_iso=shift_end_iso,
            planned=planned_entries,
            status_code=status_code,
        )

        plan = BackfillPlan(
            request_id=request_id,
            outage_order_id=outage_order_id,
            vehicle_id=request.vehicle_id,
            active_gen_id=active_gen_id,
            gen_version=gen_version,
            config_hash=config_hash,
            status_code=status_code,
            idempotent_replay=False,
            shift_start_utc=shift_start_iso,
            shift_end_utc=shift_end_iso,
            planned_entries=tuple(planned_entries),
            actions=tuple(actions),
            displaced_slot_ids=displaced_sorted,
            retained_slot_ids=retained_ids,
            refill_slot_ids=refill_ids,
            re_prepare_slot_ids=re_prepare_sorted,
            blocked_reschedule_slot_ids=blocked_sorted,
            revoked_slot_ids=revoked_sorted,
            total_grind_passes=total_passes,
            retained_count=len(retained_ids),
            refill_count=len(refill_ids),
            re_prepare_count=len(re_prepare_sorted),
            plan_digest=plan_digest,
        )
        self._committed_plans[request_id] = plan
        self._order_request_index.setdefault(outage_order_id, request_id)
        return plan

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _as_replay(existing: BackfillPlan) -> BackfillPlan:
        return BackfillPlan(
            request_id=existing.request_id,
            outage_order_id=existing.outage_order_id,
            vehicle_id=existing.vehicle_id,
            active_gen_id=existing.active_gen_id,
            gen_version=existing.gen_version,
            config_hash=existing.config_hash,
            status_code=STATUS_IDEMPOTENT_REPLAY,
            idempotent_replay=True,
            shift_start_utc=existing.shift_start_utc,
            shift_end_utc=existing.shift_end_utc,
            planned_entries=existing.planned_entries,
            actions=existing.actions,
            displaced_slot_ids=existing.displaced_slot_ids,
            retained_slot_ids=existing.retained_slot_ids,
            refill_slot_ids=existing.refill_slot_ids,
            re_prepare_slot_ids=existing.re_prepare_slot_ids,
            blocked_reschedule_slot_ids=existing.blocked_reschedule_slot_ids,
            revoked_slot_ids=existing.revoked_slot_ids,
            total_grind_passes=existing.total_grind_passes,
            retained_count=existing.retained_count,
            refill_count=existing.refill_count,
            re_prepare_count=existing.re_prepare_count,
            plan_digest=existing.plan_digest,
        )

    @staticmethod
    def _digest(
        *,
        request_id: str,
        outage_order_id: str,
        vehicle_id: str,
        shift_start_iso: str,
        shift_end_iso: str,
        planned: list[PlannedShiftEntry],
        status_code: str,
    ) -> str:
        payload = {
            "request_id": request_id,
            "outage_order_id": outage_order_id,
            "vehicle_id": vehicle_id,
            "shift": [shift_start_iso, shift_end_iso],
            "status_code": status_code,
            "entries": [
                {
                    "seq": e.sequence_no,
                    "slot_id": e.slot_id,
                    "window": [e.window_start_utc, e.window_end_utc],
                    "passes": e.grind_passes,
                    "origin": e.origin,
                }
                for e in planned
            ],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:20]


def plan_to_dict(plan: BackfillPlan) -> dict[str, Any]:
    """Serialize a BackfillPlan to plain JSON-compatible dictionaries."""
    from dataclasses import asdict

    return asdict(plan)
