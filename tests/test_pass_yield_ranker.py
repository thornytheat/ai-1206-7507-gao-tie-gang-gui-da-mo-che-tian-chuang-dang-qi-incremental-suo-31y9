"""Unit tests for pass_yield_ranker subpackage."""

from __future__ import annotations

import math
import unittest

from rail_grinder_index.pass_yield_ranker import (
    CandidateFeatureRow,
    PassYieldRankerService,
    decimal_logsumexp_and_softmax,
    stable_logsumexp,
    stable_softmax,
)


class TestPassYieldRanker(unittest.TestCase):
    def test_shifted_logsumexp_and_softmax_plus_minus_500_decimal_parity(self) -> None:
        extreme_logits = [500.0, 498.5, -500.0, 495.25, -499.0]
        temp = 1.25

        lse = stable_logsumexp(extreme_logits)
        probs = stable_softmax(extreme_logits, temperature=temp)
        ref_lse, ref_probs = decimal_logsumexp_and_softmax(extreme_logits, temperature=temp, prec=50)

        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(lse, ref_lse, delta=1e-6)
        self.assertAlmostEqual(sum(probs), 1.0, places=10)
        for p, rp in zip(probs, ref_probs):
            self.assertTrue(math.isfinite(p))
            self.assertLess(abs(p - rp), 1e-6)

    def test_batch_1_equals_mixed_length_padded_batch_8(self) -> None:
        ranker = PassYieldRankerService(temperature=1.25, ood_energy_threshold=-0.1)
        target_rows = [
            CandidateFeatureRow("SL-1", fused_score=0.032, grind_passes=6, stone_count=96, base_priority=0.92),
            CandidateFeatureRow("SL-2", fused_score=0.025, grind_passes=4, stone_count=48, base_priority=0.81),
            CandidateFeatureRow("SL-3", fused_score=0.019, grind_passes=2, stone_count=24, base_priority=0.70),
        ]
        pad_slot = CandidateFeatureRow("PAD", is_pad=True, logit_override=999.0)

        single_res = ranker.score_batch([target_rows], query_ids=["q-target"])[0]

        padded_batch_8 = [
            target_rows + [pad_slot] * 5,
            [CandidateFeatureRow("Q1-A", fused_score=0.04, grind_passes=8)] + [pad_slot] * 7,
            [
                CandidateFeatureRow("Q2-A", fused_score=0.01, grind_passes=1),
                CandidateFeatureRow("Q2-B", fused_score=0.02, grind_passes=3),
            ]
            + [pad_slot] * 6,
            [CandidateFeatureRow("Q3-A", logit_override=450.0), CandidateFeatureRow("Q3-B", logit_override=-450.0)]
            + [pad_slot] * 6,
            [CandidateFeatureRow("Q4-A", fused_score=0.03, grind_passes=5)] * 4 + [pad_slot] * 4,
            [CandidateFeatureRow("Q5-A", fused_score=0.02)] * 6 + [pad_slot] * 2,
            [CandidateFeatureRow("Q6-A", fused_score=0.05)] * 8,
            [CandidateFeatureRow("Q7-A", fused_score=0.015)] + [pad_slot] * 7,
        ]
        batch_res = ranker.score_batch(padded_batch_8)[0]

        self.assertEqual(single_res.valid_count, 3)
        self.assertEqual(batch_res.valid_count, 3)
        self.assertEqual(batch_res.padded_count, 5)
        self.assertLess(abs(single_res.logsumexp - batch_res.logsumexp), 1e-9)
        self.assertLess(abs(single_res.free_energy - batch_res.free_energy), 1e-9)
        self.assertEqual([r.slot_id for r in single_res.ranked], [r.slot_id for r in batch_res.ranked])
        for r1, r2 in zip(single_res.ranked, batch_res.ranked):
            self.assertLess(abs(r1.calibrated_prob - r2.calibrated_prob), 1e-9)
            self.assertLess(abs(r1.yield_score - r2.yield_score), 1e-9)

    def test_ood_free_energy_rejects_low_confidence_candidates(self) -> None:
        ranker = PassYieldRankerService(temperature=1.0, ood_energy_threshold=-2.0)
        ood_row = CandidateFeatureRow("OOD-SLOT", logit_override=-8.0)
        res = ranker.score_single_query([ood_row], query_id="ood")
        self.assertTrue(res.rejected_ood)
        self.assertEqual(res.status_code, "OOD_CORRIDOR_REJECTED")
        self.assertAlmostEqual(res.ranked[0].calibrated_prob, 1.0, places=9)

    def test_all_padded_query_returns_empty_candidates_status(self) -> None:
        ranker = PassYieldRankerService()
        pads = [CandidateFeatureRow("PAD-1", is_pad=True), CandidateFeatureRow("PAD-2", is_pad=True)]
        res = ranker.score_single_query(pads, query_id="all-pad")
        self.assertEqual(res.status_code, "EMPTY_CANDIDATES")
        self.assertEqual(res.valid_count, 0)
        self.assertEqual(res.padded_count, 2)
        self.assertTrue(res.rejected_ood)

    def test_non_finite_logit_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            stable_logsumexp([1.0, float("nan")])
        with self.assertRaises(ValueError):
            stable_softmax([1.0, 2.0], temperature=0.0)

    def test_shift_invariance_of_softmax(self) -> None:
        logits = [1.2, 3.4, -0.5]
        shifted = [z + 400.0 for z in logits]
        p1 = stable_softmax(logits, temperature=1.5)
        p2 = stable_softmax(shifted, temperature=1.5)
        for a, b in zip(p1, p2):
            self.assertLess(abs(a - b), 1e-12)
