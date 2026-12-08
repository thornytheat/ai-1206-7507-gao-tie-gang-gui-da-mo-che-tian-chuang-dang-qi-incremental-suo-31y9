"""Data contracts for multi-signal skylight slot retrieval."""

from __future__ import annotations

from dataclasses import dataclass

from ..grinder_delta_ingestor.contracts import SkylightSlotRecord


@dataclass(frozen=True)
class SlotSearchRequest:
    line_code: str = ""
    km_start: float = 0.0
    km_end: float = 2400.0
    rail_profile: str = ""
    stone_count: int | None = None
    in_tunnel: bool | None = None
    curve_turnout_tags: tuple[str, ...] = ()
    window_start_utc: str = ""
    window_end_utc: str = ""
    top_k: int = 10

    def cache_key(self, config_hash: str) -> tuple:
        return (
            config_hash,
            self.line_code,
            round(self.km_start, 4),
            round(self.km_end, 4),
            self.rail_profile,
            self.stone_count,
            self.in_tunnel,
            tuple(sorted(self.curve_turnout_tags)),
            self.window_start_utc,
            self.window_end_utc,
            self.top_k,
        )


@dataclass(frozen=True)
class FusedSlotCandidate:
    slot: SkylightSlotRecord
    inv_score: float
    sparse_cosine: float
    inv_rank: int
    sparse_rank: int
    rrf_score: float
    ips_weight: float
    fused_score: float
    matched_facets: tuple[str, ...]


@dataclass(frozen=True)
class SlotRetrievalResult:
    config_hash: str
    candidates: tuple[FusedSlotCandidate, ...]
    revoked_excluded_ids: tuple[str, ...]
    cache_hit: bool
    total_eligible: int
