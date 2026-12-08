"""Data contracts for batch-invariant pass-yield slot scoring."""

from __future__ import annotations

from dataclasses import dataclass

from ..skylight_slot_retriever.contracts import FusedSlotCandidate


@dataclass(frozen=True)
class CandidateFeatureRow:
    slot_id: str
    fused_score: float = 0.0
    grind_passes: int = 1
    stone_count: int = 48
    base_priority: float = 0.5
    in_tunnel: bool = False
    is_pad: bool = False
    logit_override: float | None = None

    @classmethod
    def from_fused(cls, cand: FusedSlotCandidate) -> CandidateFeatureRow:
        return cls(
            slot_id=cand.slot.slot_id,
            fused_score=cand.fused_score,
            grind_passes=cand.slot.grind_passes,
            stone_count=cand.slot.stone_count,
            base_priority=cand.slot.base_priority,
            in_tunnel=cand.slot.in_tunnel,
            is_pad=False,
        )


@dataclass(frozen=True)
class ScoredCandidateRow:
    slot_id: str
    raw_logit: float
    calibrated_prob: float
    rank: int
    yield_score: float


@dataclass(frozen=True)
class BatchRankingResponse:
    query_id: str
    ranked: tuple[ScoredCandidateRow, ...]
    logsumexp: float
    free_energy: float
    valid_count: int
    padded_count: int
    status_code: str
    rejected_ood: bool
