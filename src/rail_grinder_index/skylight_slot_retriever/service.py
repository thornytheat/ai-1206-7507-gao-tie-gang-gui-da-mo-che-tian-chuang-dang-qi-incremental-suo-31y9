"""Multi-signal retrieval fusing inverted km-corridor match and sparse curve/turnout cosine via RRF."""

from __future__ import annotations

import math

from ..catenary_revoker.service import CatenaryRevokerService, half_open_overlaps, parse_utc_epoch
from ..grinder_delta_ingestor.contracts import SkylightSlotRecord
from ..km_corridor_inv_idx.contracts import CorridorPostingsQuery
from ..km_corridor_inv_idx.service import KmCorridorIndexService
from .contracts import FusedSlotCandidate, SlotRetrievalResult, SlotSearchRequest


class SkylightSlotRetrieverService:
    """Fuses inverted corridor matches and sparse curve/turnout cosine similarity using RRF + IPS."""

    def __init__(
        self,
        index_service: KmCorridorIndexService,
        revoker_service: CatenaryRevokerService,
        rrf_k: int = 60,
        weight_inv: float = 0.62,
        weight_sparse: float = 0.38,
        ips_gamma: float = 0.35,
        initial_config_hash: str = "init-digest",
    ) -> None:
        self.index_service = index_service
        self.revoker_service = revoker_service
        self.rrf_k = max(1, int(rrf_k))
        self.weight_inv = float(weight_inv)
        self.weight_sparse = float(weight_sparse)
        self.ips_gamma = float(ips_gamma)
        self._active_config_hash = initial_config_hash
        self._cache: dict[tuple, SlotRetrievalResult] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.invalidation_events = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    def invalidate_cache(self, new_config_hash: str) -> int:
        cleared = len(self._cache)
        self._cache.clear()
        self._active_config_hash = new_config_hash
        self.invalidation_events += 1
        return cleared

    @staticmethod
    def _build_idf(slots: dict[str, SkylightSlotRecord]) -> dict[str, float]:
        n_docs = max(1, len(slots))
        df: dict[str, int] = {}
        for rec in slots.values():
            for tag in set(rec.curve_turnout_tags):
                df[tag] = df.get(tag, 0) + 1
        return {tag: math.log((n_docs + 1.0) / (freq + 1.0)) + 1.0 for tag, freq in df.items()}

    @staticmethod
    def _sparse_cosine(
        query_tags: tuple[str, ...],
        slot_tags: tuple[str, ...],
        idf_map: dict[str, float],
    ) -> float:
        q_clean = {t.strip().lower() for t in query_tags if t.strip()}
        s_clean = set(slot_tags)
        if not q_clean or not s_clean:
            return 0.0
        dot = 0.0
        q_norm_sq = 0.0
        s_norm_sq = 0.0
        for t in q_clean:
            w = idf_map.get(t, 1.0)
            q_norm_sq += w * w
            if t in s_clean:
                dot += w * w
        for t in s_clean:
            w = idf_map.get(t, 1.0)
            s_norm_sq += w * w
        denom = math.sqrt(q_norm_sq) * math.sqrt(s_norm_sq)
        return (dot / denom) if denom > 0.0 else 0.0

    def _window_compatible(self, rec: SkylightSlotRecord, req: SlotSearchRequest) -> bool:
        if not req.window_start_utc or not req.window_end_utc:
            return True
        _, r_start = parse_utc_epoch(req.window_start_utc)
        _, r_end = parse_utc_epoch(req.window_end_utc)
        _, s_start = parse_utc_epoch(rec.window_start_utc)
        _, s_end = parse_utc_epoch(rec.window_end_utc)
        return half_open_overlaps(s_start, s_end, r_start, r_end)

    def retrieve(
        self,
        request: SlotSearchRequest,
        config_hash: str | None = None,
        inv_scale_multiplier: float = 1.0,
        sparse_scale_multiplier: float = 1.0,
        use_cache: bool = True,
    ) -> SlotRetrievalResult:
        effective_hash = config_hash or self._active_config_hash
        if effective_hash != self._active_config_hash:
            self.invalidate_cache(effective_hash)

        key = request.cache_key(effective_hash)
        if use_cache and inv_scale_multiplier == 1.0 and sparse_scale_multiplier == 1.0:
            cached = self._cache.get(key)
            if cached is not None:
                self.cache_hits += 1
                return SlotRetrievalResult(
                    config_hash=cached.config_hash,
                    candidates=cached.candidates,
                    revoked_excluded_ids=cached.revoked_excluded_ids,
                    cache_hit=True,
                    total_eligible=cached.total_eligible,
                )

        self.cache_misses += 1
        inv_query = CorridorPostingsQuery(
            line_code=request.line_code,
            km_start=request.km_start,
            km_end=request.km_end,
            rail_profile=request.rail_profile,
            stone_count=request.stone_count,
            in_tunnel=request.in_tunnel,
            query_tags=request.curve_turnout_tags,
            limit=max(50, request.top_k * 4),
        )
        inv_result = self.index_service.query_inverted(inv_query, config_hash=effective_hash)
        all_slots = self.index_service.all_slots_snapshot()
        idf_map = self._build_idf(all_slots)

        eligible_hits: list[tuple[SkylightSlotRecord, float, float, tuple[str, ...]]] = []
        revoked_ids: list[str] = []

        for hit in inv_result.hits:
            rec = hit.slot
            revoked, _ = self.revoker_service.is_window_revoked(
                rec.slot_id, rec.line_code, rec.window_start_utc, rec.window_end_utc
            )
            if revoked:
                revoked_ids.append(rec.slot_id)
                continue
            if not self._window_compatible(rec, request):
                continue
            raw_inv = hit.inv_score * inv_scale_multiplier
            raw_sparse = self._sparse_cosine(request.curve_turnout_tags, rec.curve_turnout_tags, idf_map)
            if not request.curve_turnout_tags:
                raw_sparse = rec.base_priority
            raw_sparse *= sparse_scale_multiplier
            eligible_hits.append((rec, raw_inv, raw_sparse, hit.matched_facets))

        if not eligible_hits:
            empty_res = SlotRetrievalResult(
                config_hash=effective_hash,
                candidates=(),
                revoked_excluded_ids=tuple(sorted(revoked_ids)),
                cache_hit=False,
                total_eligible=0,
            )
            if use_cache and inv_scale_multiplier == 1.0 and sparse_scale_multiplier == 1.0:
                self._cache[key] = empty_res
            return empty_res

        inv_ordered = sorted(eligible_hits, key=lambda x: (-x[1], x[0].slot_id))
        sparse_ordered = sorted(eligible_hits, key=lambda x: (-x[2], x[0].slot_id))
        inv_rank_map = {item[0].slot_id: idx + 1 for idx, item in enumerate(inv_ordered)}
        sparse_rank_map = {item[0].slot_id: idx + 1 for idx, item in enumerate(sparse_ordered)}

        fused_list: list[FusedSlotCandidate] = []
        for rec, raw_inv, raw_sparse, facets in eligible_hits:
            r_inv = inv_rank_map[rec.slot_id]
            r_sp = sparse_rank_map[rec.slot_id]
            rrf = (self.weight_inv / (self.rrf_k + r_inv)) + (
                self.weight_sparse / (self.rrf_k + r_sp)
            )
            ips_w = min(2.5, max(1.0, float(rec.exposure_position) ** self.ips_gamma))
            fused = rrf * ips_w
            fused_list.append(
                FusedSlotCandidate(
                    slot=rec,
                    inv_score=round(raw_inv, 8),
                    sparse_cosine=round(raw_sparse, 8),
                    inv_rank=r_inv,
                    sparse_rank=r_sp,
                    rrf_score=round(rrf, 10),
                    ips_weight=round(ips_w, 6),
                    fused_score=round(fused, 10),
                    matched_facets=facets,
                )
            )

        fused_list.sort(key=lambda c: (-c.fused_score, c.slot.slot_id))
        final_cands = tuple(fused_list[: max(1, request.top_k)])
        res = SlotRetrievalResult(
            config_hash=effective_hash,
            candidates=final_cands,
            revoked_excluded_ids=tuple(sorted(revoked_ids)),
            cache_hit=False,
            total_eligible=len(eligible_hits),
        )
        if use_cache and inv_scale_multiplier == 1.0 and sparse_scale_multiplier == 1.0:
            self._cache[key] = res
        return res
