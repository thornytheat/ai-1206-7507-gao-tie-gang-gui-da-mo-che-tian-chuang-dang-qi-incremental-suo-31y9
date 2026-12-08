"""Subpackage for offline MRR, NDCG@k, Recall@k retrieval evaluation."""

from .contracts import BucketEvalSummary, EvalQueryCase, QueryEvalOutcome
from .service import GrinderEvalHarnessService

__all__ = [
    "BucketEvalSummary",
    "EvalQueryCase",
    "GrinderEvalHarnessService",
    "QueryEvalOutcome",
]
