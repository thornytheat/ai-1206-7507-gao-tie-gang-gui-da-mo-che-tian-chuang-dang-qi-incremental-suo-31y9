"""Batch-invariant candidate slot scoring with shifted LogSumExp/Softmax and OOD rejection."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Sequence

from .contracts import BatchRankingResponse, CandidateFeatureRow, ScoredCandidateRow


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) safely without overflow/underflow for extreme logits."""
    if not logits:
        return float("-inf")
    for val in logits:
        if not math.isfinite(val):
            raise ValueError(f"Non-finite logit encountered: {val}")
    max_z = max(logits)
    acc = 0.0
    for val in logits:
        acc += math.exp(val - max_z)
    return max_z + math.log(acc)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute shifted Softmax probabilities invariant to constant offset and safe at ±500."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"temperature must be finite and > 0, got {temperature}")
    if not logits:
        return []
    scaled = [val / temperature for val in logits]
    max_s = max(scaled)
    exps = [math.exp(val - max_s) for val in scaled]
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        n = len(logits)
        return [1.0 / n] * n
    return [e / denom for e in exps]


def decimal_logsumexp_and_softmax(
    logits: Sequence[float],
    temperature: float = 1.0,
    prec: int = 50,
) -> tuple[float, list[float]]:
    """High-precision Decimal reference oracle for shifted LogSumExp and Softmax parity."""
    if not logits:
        return float("-inf"), []
    if temperature <= 0.0:
        raise ValueError("temperature must be positive")
    with localcontext() as ctx:
        ctx.prec = prec
        d_logits = [Decimal(str(v)) for v in logits]
        d_temp = Decimal(str(temperature))
        d_max = max(d_logits)
        d_exp_sum = sum((v - d_max).exp() for v in d_logits)
        lse = float(d_max + d_exp_sum.ln())

        d_scaled = [v / d_temp for v in d_logits]
        d_s_max = max(d_scaled)
        d_s_exps = [(v - d_s_max).exp() for v in d_scaled]
        d_s_sum = sum(d_s_exps)
        probs = [float(e / d_s_sum) for e in d_s_exps]
        return lse, probs


def compute_candidate_logit(row: CandidateFeatureRow) -> float:
    """Deterministic per-candidate yield logit from corridor fusion and operational features."""
    if row.logit_override is not None:
        if not math.isfinite(row.logit_override):
            raise ValueError(f"Non-finite logit_override for {row.slot_id}")
        return float(row.logit_override)
    stone_bonus = {24: 0.12, 48: 0.35, 96: 0.55}.get(row.stone_count, 0.0)
    pass_term = 0.28 * math.log1p(max(0, row.grind_passes))
    tunnel_adj = 0.14 if row.in_tunnel else 0.05
    logit = (
        18.0 * row.fused_score
        + 1.35 * row.base_priority
        + stone_bonus
        + pass_term
        + tunnel_adj
    )
    return round(logit, 10)


class PassYieldRankerService:
    """Per-request isolated ranker preserving strict batch invariance across padded batches."""

    def __init__(
        self,
        temperature: float = 1.25,
        ood_energy_threshold: float = -0.25,
    ) -> None:
        if temperature <= 0.0:
            raise ValueError("temperature must be positive")
        self.temperature = float(temperature)
        self.ood_energy_threshold = float(ood_energy_threshold)

    def score_single_query(
        self,
        candidates: Sequence[CandidateFeatureRow],
        query_id: str = "q-0",
    ) -> BatchRankingResponse:
        """Score one query independently after stripping all padding slots."""
        valid_rows = [row for row in candidates if not row.is_pad]
        padded_count = len(candidates) - len(valid_rows)
        if not valid_rows:
            return BatchRankingResponse(
                query_id=query_id,
                ranked=(),
                logsumexp=float("-inf"),
                free_energy=float("inf"),
                valid_count=0,
                padded_count=padded_count,
                status_code="EMPTY_CANDIDATES",
                rejected_ood=True,
            )

        logits = [compute_candidate_logit(row) for row in valid_rows]
        lse = stable_logsumexp(logits)
        scaled_logits = [z / self.temperature for z in logits]
        scaled_lse = stable_logsumexp(scaled_logits)
        free_energy = -self.temperature * scaled_lse
        probs = stable_softmax(logits, temperature=self.temperature)

        rejected_ood = free_energy > self.ood_energy_threshold
        status = "OOD_CORRIDOR_REJECTED" if rejected_ood else "OK"

        scored_pairs = []
        for row, logit, prob in zip(valid_rows, logits, probs):
            yield_score = prob * (1.0 + 0.05 * min(12, max(0, row.grind_passes)))
            scored_pairs.append((row.slot_id, logit, prob, yield_score))

        scored_pairs.sort(key=lambda item: (-item[2], -item[1], item[0]))
        ranked = tuple(
            ScoredCandidateRow(
                slot_id=sid,
                raw_logit=logit,
                calibrated_prob=prob,
                rank=idx + 1,
                yield_score=round(yscore, 10),
            )
            for idx, (sid, logit, prob, yscore) in enumerate(scored_pairs)
        )

        return BatchRankingResponse(
            query_id=query_id,
            ranked=ranked,
            logsumexp=lse,
            free_energy=free_energy,
            valid_count=len(valid_rows),
            padded_count=padded_count,
            status_code=status,
            rejected_ood=rejected_ood,
        )

    def score_batch(
        self,
        batch_queries: Sequence[Sequence[CandidateFeatureRow]],
        query_ids: Sequence[str] | None = None,
    ) -> list[BatchRankingResponse]:
        """Score a batch of variable-length padded queries without cross-sample coupling."""
        results: list[BatchRankingResponse] = []
        for idx, query_rows in enumerate(batch_queries):
            qid = query_ids[idx] if query_ids and idx < len(query_ids) else f"q-{idx}"
            results.append(self.score_single_query(query_rows, query_id=qid))
        return results
