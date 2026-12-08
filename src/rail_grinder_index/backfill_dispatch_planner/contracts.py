"""Data contracts for catenary-revocation driven grinder backfill dispatch planning."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CrewShiftArrangement:
    """One arrangement already confirmed with the maintenance crew for tonight's shift."""

    slot_id: str
    crew_team: str = ""
    confirmed: bool = True
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "CrewShiftArrangement":
        return cls(
            slot_id=str(raw["slot_id"]),
            crew_team=str(raw.get("crew_team", "")),
            confirmed=bool(raw.get("confirmed", True)),
            note=str(raw.get("note", "")),
        )


@dataclass(frozen=True)
class RescheduleEntry:
    """A schedule-version change moving a skylight slot to a new half-open UTC window."""

    slot_id: str
    new_window_start_utc: str
    new_window_end_utc: str
    version_id: str = ""
    reason: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "RescheduleEntry":
        return cls(
            slot_id=str(raw["slot_id"]),
            new_window_start_utc=str(raw["new_window_start_utc"]),
            new_window_end_utc=str(raw["new_window_end_utc"]),
            version_id=str(raw.get("version_id", "")),
            reason=str(raw.get("reason", "")),
        )


@dataclass(frozen=True)
class BackfillRequest:
    """Request to adjudicate one backfill dispatch order after a catenary revocation."""

    request_id: str
    outage_order_id: str
    shift_start_utc: str
    shift_end_utc: str
    vehicle_id: str = "GRINDER-CAR-01"
    required_rail_profile: str = ""
    required_stone_count: int | None = None
    crew_arrangements: tuple[CrewShiftArrangement, ...] = ()
    reschedules: tuple[RescheduleEntry, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict) -> "BackfillRequest":
        return cls(
            request_id=str(raw["request_id"]),
            outage_order_id=str(raw["outage_order_id"]),
            shift_start_utc=str(raw["shift_start_utc"]),
            shift_end_utc=str(raw["shift_end_utc"]),
            vehicle_id=str(raw.get("vehicle_id", "GRINDER-CAR-01")),
            required_rail_profile=str(raw.get("required_rail_profile", "")).strip().lower(),
            required_stone_count=(
                int(raw["required_stone_count"]) if raw.get("required_stone_count") is not None else None
            ),
            crew_arrangements=tuple(
                CrewShiftArrangement.from_dict(item)
                for item in raw.get("crew_arrangements", ())
                if isinstance(item, dict)
            ),
            reschedules=tuple(
                RescheduleEntry.from_dict(item)
                for item in raw.get("reschedules", ())
                if isinstance(item, dict)
            ),
        )


@dataclass(frozen=True)
class BackfillAction:
    """A single adjudication decision made while rebuilding tonight's shift."""

    action_kind: str
    slot_id: str
    window_start_utc: str
    window_end_utc: str
    reason_code: str
    detail: str
    grind_passes: int = 0
    base_priority: float = 0.0
    crew_team: str = ""


@dataclass(frozen=True)
class PlannedShiftEntry:
    """One runnable slot in the final conflict-free shift handed to the grinder car."""

    slot_id: str
    sequence_no: int
    window_start_utc: str
    window_end_utc: str
    line_code: str
    km_start: float
    km_end: float
    rail_profile: str
    stone_count: int
    grind_passes: int
    base_priority: float
    origin: str
    crew_team: str


@dataclass(frozen=True)
class BackfillPlan:
    """The adjudicated backfill dispatch order: what to move, re-prepare, and run."""

    request_id: str
    outage_order_id: str
    vehicle_id: str
    active_gen_id: str
    gen_version: int
    config_hash: str
    status_code: str
    idempotent_replay: bool
    shift_start_utc: str
    shift_end_utc: str
    planned_entries: tuple[PlannedShiftEntry, ...]
    actions: tuple[BackfillAction, ...]
    displaced_slot_ids: tuple[str, ...]
    retained_slot_ids: tuple[str, ...]
    refill_slot_ids: tuple[str, ...]
    re_prepare_slot_ids: tuple[str, ...]
    blocked_reschedule_slot_ids: tuple[str, ...]
    revoked_slot_ids: tuple[str, ...]
    total_grind_passes: int
    retained_count: int
    refill_count: int
    re_prepare_count: int
    plan_digest: str
