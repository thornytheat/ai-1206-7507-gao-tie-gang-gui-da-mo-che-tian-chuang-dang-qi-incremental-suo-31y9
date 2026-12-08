"""Subpackage for batch-invariant candidate slot scoring and shifted Softmax stability."""

from .contracts import BatchRankingResponse, CandidateFeatureRow, ScoredCandidateRow
from .service import (
    PassYieldRankerService,
    compute_candidate_logit,
    decimal_logsumexp_and_softmax,
    stable_logsumexp,
    stable_softmax,
)

__all__ = [
    "BatchRankingResponse",
    "CandidateFeatureRow",
    "PassYieldRankerService",
    "ScoredCandidateRow",
    "compute_candidate_logit",
    "decimal_logsumexp_and_softmax",
    "stable_logsumexp",
    "stable_softmax",
]
