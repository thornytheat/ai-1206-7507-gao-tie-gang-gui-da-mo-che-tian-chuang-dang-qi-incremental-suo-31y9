"""Data contracts for offline skylight retrieval evaluation harness."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EvalQueryCase:
    query_id: str
    predicted_ids: tuple[str, ...]
    relevant_ids: frozenset[str]

    @classmethod
    def from_dict(cls, raw: dict) -> EvalQueryCase:
        return cls(
            query_id=str(raw.get("query_id", "")),
            predicted_ids=tuple(str(x) for x in raw.get("predicted_ids", ())),
            relevant_ids=frozenset(str(x) for x in raw.get("relevant_ids", ())),
        )


@dataclass(frozen=True)
class QueryEvalOutcome:
    query_id: str
    status_code: str
    mrr: float
    ndcg: float
    recall: float
    hit_count: int
    relevant_count: int
    predicted_count: int


@dataclass(frozen=True)
class BucketEvalSummary:
    k: int
    total_queries: int
    ok_count: int
    empty_relevant_count: int
    empty_predictions_count: int
    all_negative_count: int
    macro_mrr_all: float
    macro_ndcg_all: float
    macro_recall_all: float
    valid_mrr: float
    valid_ndcg: float
    valid_recall: float
    outcomes: tuple[QueryEvalOutcome, ...] = ()
    status_counts: dict[str, int] = field(default_factory=dict)
