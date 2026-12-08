"""Data contracts for grinder skylight-window delta ingestion."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class IngestPolicy:
    min_km: float = 0.0
    max_km: float = 2400.0
    allowed_rail_profiles: tuple[str, ...] = ("60kg", "75kg")
    allowed_stone_counts: tuple[int, ...] = (24, 48, 96)
    max_grind_passes: int = 12
    line_alias_pairs: tuple[tuple[str, str], ...] = ()
    station_alias_pairs: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_dict(cls, raw: dict) -> IngestPolicy:
        bounds = raw.get("corridor_bounds_km") or {}
        return cls(
            min_km=float(bounds.get("min_km", 0.0)),
            max_km=float(bounds.get("max_km", 2400.0)),
            allowed_rail_profiles=tuple(raw.get("allowed_rail_profiles", ("60kg", "75kg"))),
            allowed_stone_counts=tuple(int(v) for v in raw.get("allowed_stone_counts", (24, 48, 96))),
            max_grind_passes=int(raw.get("max_grind_passes", 12)),
            line_alias_pairs=tuple(
                (str(a), str(b)) for a, b in raw.get("line_alias_pairs", ())
            ),
            station_alias_pairs=tuple(
                (str(a), str(b)) for a, b in raw.get("station_alias_pairs", ())
            ),
        )


@dataclass(frozen=True)
class SkylightSlotRecord:
    slot_id: str
    sequence_no: int
    line_code: str
    start_station: str
    end_station: str
    km_start: float
    km_end: float
    rail_profile: str
    stone_count: int
    in_tunnel: bool
    grind_passes: int
    window_start_utc: str
    window_end_utc: str
    curve_turnout_tags: tuple[str, ...]
    base_priority: float = 0.5
    exposure_position: int = 1
    raw_line_code: str = ""
    raw_start_station: str = ""
    raw_end_station: str = ""


@dataclass(frozen=True)
class RejectedDeltaRecord:
    slot_id: str
    sequence_no: int | None
    reason_code: str
    detail: str


@dataclass(frozen=True)
class DeltaIngestReport:
    accepted: tuple[SkylightSlotRecord, ...]
    rejected: tuple[RejectedDeltaRecord, ...]
    canonical_line_map: dict[str, str] = field(default_factory=dict)
    canonical_station_map: dict[str, str] = field(default_factory=dict)
    duplicate_count: int = 0
