"""Data contracts for corridor km-post inverted segment index."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..grinder_delta_ingestor.contracts import SkylightSlotRecord


@dataclass(frozen=True)
class CorridorSegment:
    segment_id: str
    gen_id: str
    slots: dict[str, SkylightSlotRecord]
    by_rail_profile: dict[str, frozenset[str]]
    by_stone_count: dict[int, frozenset[str]]
    by_tunnel_flag: dict[bool, frozenset[str]]
    by_line_code: dict[str, frozenset[str]]
    by_km_bucket: dict[int, frozenset[str]]
    by_tag: dict[str, frozenset[str]]


@dataclass(frozen=True)
class CorridorPostingsQuery:
    line_code: str = ""
    km_start: float = 0.0
    km_end: float = 2400.0
    rail_profile: str = ""
    stone_count: int | None = None
    in_tunnel: bool | None = None
    query_tags: tuple[str, ...] = ()
    limit: int = 20

    def cache_key(self, config_hash: str) -> tuple:
        return (
            config_hash,
            self.line_code,
            round(self.km_start, 4),
            round(self.km_end, 4),
            self.rail_profile,
            self.stone_count,
            self.in_tunnel,
            tuple(sorted(self.query_tags)),
            self.limit,
        )


@dataclass(frozen=True)
class InvertedCandidateHit:
    slot: SkylightSlotRecord
    inv_score: float
    km_overlap_km: float
    matched_facets: tuple[str, ...]


@dataclass(frozen=True)
class SegmentSearchResult:
    config_hash: str
    gen_id: str
    hits: tuple[InvertedCandidateHit, ...]
    cache_hit: bool
    segment_count: int


@dataclass(frozen=True)
class SegmentMergeReport:
    gen_id: str
    config_hash: str
    prior_segment_count: int
    merged_segment_id: str
    total_unique_slots: int
    superseded_slots: int = 0
    invalidated_entries: int = 0
    details: dict[str, int] = field(default_factory=dict)
