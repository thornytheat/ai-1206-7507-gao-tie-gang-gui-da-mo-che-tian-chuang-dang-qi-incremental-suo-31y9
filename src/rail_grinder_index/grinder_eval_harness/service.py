"""Offline retrieval evaluator with safe empty-set and all-negative bucket accounting."""

from __future__ import annotations

import math
from typing import Sequence

from .contracts import BucketEvalSummary, EvalQueryCase, QueryEvalOutcome


class GrinderEvalHarnessService:
    """Computes MRR, NDCG@k, Recall@k without ZeroDivisionError on degenerate buckets."""

    @staticmethod
    def _dedup_ordered(items: Sequence[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def evaluate_query(self, case: EvalQueryCase, k: int = 3) -> QueryEvalOutcome:
        if k < 1:
            raise ValueError(f"k must be >= 1, got {k}")
        rel_set = case.relevant_ids
        preds = self._dedup_ordered(case.predicted_ids)[:k]

        if not rel_set:
            return QueryEvalOutcome(
                query_id=case.query_id,
                status_code="EMPTY_RELEVANT_SET",
                mrr=0.0,
                ndcg=0.0,
                recall=0.0,
                hit_count=0,
                relevant_count=0,
                predicted_count=len(preds),
            )

        if not preds:
            return QueryEvalOutcome(
                query_id=case.query_id,
                status_code="EMPTY_PREDICTIONS",
                mrr=0.0,
                ndcg=0.0,
                recall=0.0,
                hit_count=0,
                relevant_count=len(rel_set),
                predicted_count=0,
            )

        first_hit_rank: int | None = None
        dcg = 0.0
        hits = 0
        for rank, slot_id in enumerate(preds, start=1):
            if slot_id in rel_set:
                hits += 1
                if first_hit_rank is None:
                    first_hit_rank = rank
                dcg += 1.0 / math.log2(rank + 1.0)

        if hits == 0:
            return QueryEvalOutcome(
                query_id=case.query_id,
                status_code="ALL_NEGATIVE_BUCKET",
                mrr=0.0,
                ndcg=0.0,
                recall=0.0,
                hit_count=0,
                relevant_count=len(rel_set),
                predicted_count=len(preds),
            )

        ideal_hits = min(len(rel_set), k)
        idcg = sum(1.0 / math.log2(r + 1.0) for r in range(1, ideal_hits + 1))
        ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
        mrr = (1.0 / first_hit_rank) if first_hit_rank is not None else 0.0
        recall = hits / len(rel_set)

        return QueryEvalOutcome(
            query_id=case.query_id,
            status_code="OK",
            mrr=round(mrr, 8),
            ndcg=round(ndcg, 8),
            recall=round(recall, 8),
            hit_count=hits,
            relevant_count=len(rel_set),
            predicted_count=len(preds),
        )

    def evaluate_suite(self, cases: Sequence[EvalQueryCase], k: int = 3) -> BucketEvalSummary:
        if k < 1:
            raise ValueError(f"k must be >= 1, got {k}")
        outcomes = tuple(self.evaluate_query(c, k=k) for c in cases)
        total = len(outcomes)
        status_counts: dict[str, int] = {
            "OK": 0,
            "EMPTY_RELEVANT_SET": 0,
            "EMPTY_PREDICTIONS": 0,
            "ALL_NEGATIVE_BUCKET": 0,
        }
        for out in outcomes:
            status_counts[out.status_code] = status_counts.get(out.status_code, 0) + 1

        if total == 0:
            return BucketEvalSummary(
                k=k,
                total_queries=0,
                ok_count=0,
                empty_relevant_count=0,
                empty_predictions_count=0,
                all_negative_count=0,
                macro_mrr_all=0.0,
                macro_ndcg_all=0.0,
                macro_recall_all=0.0,
                valid_mrr=0.0,
                valid_ndcg=0.0,
                valid_recall=0.0,
                outcomes=(),
                status_counts=status_counts,
            )

        macro_mrr_all = sum(o.mrr for o in outcomes) / total
        macro_ndcg_all = sum(o.ndcg for o in outcomes) / total
        macro_recall_all = sum(o.recall for o in outcomes) / total

        evaluable = [o for o in outcomes if o.status_code != "EMPTY_RELEVANT_SET"]
        if evaluable:
            valid_mrr = sum(o.mrr for o in evaluable) / len(evaluable)
            valid_ndcg = sum(o.ndcg for o in evaluable) / len(evaluable)
            valid_recall = sum(o.recall for o in evaluable) / len(evaluable)
        else:
            valid_mrr = 0.0
            valid_ndcg = 0.0
            valid_recall = 0.0

        return BucketEvalSummary(
            k=k,
            total_queries=total,
            ok_count=status_counts["OK"],
            empty_relevant_count=status_counts["EMPTY_RELEVANT_SET"],
            empty_predictions_count=status_counts["EMPTY_PREDICTIONS"],
            all_negative_count=status_counts["ALL_NEGATIVE_BUCKET"],
            macro_mrr_all=round(macro_mrr_all, 8),
            macro_ndcg_all=round(macro_ndcg_all, 8),
            macro_recall_all=round(macro_recall_all, 8),
            valid_mrr=round(valid_mrr, 8),
            valid_ndcg=round(valid_ndcg, 8),
            valid_recall=round(valid_recall, 8),
            outcomes=outcomes,
            status_counts=status_counts,
        )
