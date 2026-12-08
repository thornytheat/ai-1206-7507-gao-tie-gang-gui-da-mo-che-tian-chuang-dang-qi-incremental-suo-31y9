"""Unit tests for grinder_eval_harness subpackage."""

from __future__ import annotations

import math
import unittest

from rail_grinder_index.grinder_eval_harness import (
    EvalQueryCase,
    GrinderEvalHarnessService,
)


class TestGrinderEvalHarness(unittest.TestCase):
    def test_perfect_hit_computes_exact_mrr_ndcg_recall(self) -> None:
        harness = GrinderEvalHarnessService()
        case = EvalQueryCase("Q1", ("SL-1", "SL-2", "SL-3"), frozenset({"SL-1", "SL-2"}))
        out = harness.evaluate_query(case, k=3)
        self.assertEqual(out.status_code, "OK")
        self.assertEqual(out.mrr, 1.0)
        self.assertEqual(out.ndcg, 1.0)
        self.assertEqual(out.recall, 1.0)

    def test_partial_hit_at_rank_2_math(self) -> None:
        harness = GrinderEvalHarnessService()
        case = EvalQueryCase("Q2", ("SL-X", "SL-1", "SL-Y"), frozenset({"SL-1", "SL-2"}))
        out = harness.evaluate_query(case, k=3)
        expected_dcg = 1.0 / math.log2(3.0)
        expected_idcg = (1.0 / math.log2(2.0)) + (1.0 / math.log2(3.0))
        self.assertEqual(out.status_code, "OK")
        self.assertAlmostEqual(out.mrr, 0.5, places=6)
        self.assertAlmostEqual(out.ndcg, expected_dcg / expected_idcg, places=6)
        self.assertAlmostEqual(out.recall, 0.5, places=6)

    def test_empty_relevant_empty_predictions_and_all_negative_buckets(self) -> None:
        harness = GrinderEvalHarnessService()
        cases = [
            EvalQueryCase("Q-HIT", ("SL-1", "SL-2"), frozenset({"SL-1"})),
            EvalQueryCase("Q-EMPTY-REL", ("SL-1", "SL-2"), frozenset()),
            EvalQueryCase("Q-EMPTY-PRED", (), frozenset({"SL-1"})),
            EvalQueryCase("Q-ALL-NEG", ("SL-8", "SL-9"), frozenset({"SL-1"})),
        ]
        summary = harness.evaluate_suite(cases, k=3)
        self.assertEqual(summary.total_queries, 4)
        self.assertEqual(summary.ok_count, 1)
        self.assertEqual(summary.empty_relevant_count, 1)
        self.assertEqual(summary.empty_predictions_count, 1)
        self.assertEqual(summary.all_negative_count, 1)
        self.assertEqual(
            [o.status_code for o in summary.outcomes],
            ["OK", "EMPTY_RELEVANT_SET", "EMPTY_PREDICTIONS", "ALL_NEGATIVE_BUCKET"],
        )
        self.assertAlmostEqual(summary.macro_mrr_all, 0.25, places=6)
        self.assertAlmostEqual(summary.valid_mrr, 1.0 / 3.0, places=6)

    def test_empty_suite_returns_zero_metrics_without_division_error(self) -> None:
        harness = GrinderEvalHarnessService()
        summary = harness.evaluate_suite([], k=3)
        self.assertEqual(summary.total_queries, 0)
        self.assertEqual(summary.macro_mrr_all, 0.0)
        self.assertEqual(summary.valid_ndcg, 0.0)

    def test_duplicate_predictions_deduplicated_before_cutoff(self) -> None:
        harness = GrinderEvalHarnessService()
        case = EvalQueryCase("Q-DUP", ("SL-1", "SL-1", "SL-2"), frozenset({"SL-1", "SL-2"}))
        out = harness.evaluate_query(case, k=2)
        self.assertEqual(out.hit_count, 2)
        self.assertEqual(out.recall, 1.0)
        self.assertEqual(out.ndcg, 1.0)

    def test_invalid_k_raises_value_error(self) -> None:
        harness = GrinderEvalHarnessService()
        with self.assertRaises(ValueError):
            harness.evaluate_suite([], k=0)
