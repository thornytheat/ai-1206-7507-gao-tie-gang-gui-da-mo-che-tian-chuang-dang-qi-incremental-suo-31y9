"""Corridor km-post inverted segment index with config_hash caching and atomic merge."""

from __future__ import annotations

import math
from typing import Iterable

from ..grinder_delta_ingestor.contracts import SkylightSlotRecord
from .contracts import (
    CorridorPostingsQuery,
    CorridorSegment,
    InvertedCandidateHit,
    SegmentMergeReport,
    SegmentSearchResult,
)


class KmCorridorIndexService:
    """Builds and merges inverted skylight segments keyed by rail profile, stones, tunnel, and km buckets."""

    def __init__(self, km_bucket_size: float = 10.0, initial_config_hash: str = "init-digest") -> None:
        if km_bucket_size <= 0:
            raise ValueError("km_bucket_size must be positive")
        self.km_bucket_size = float(km_bucket_size)
        self._active_config_hash = initial_config_hash
        self._active_gen_id = "gen-20261206-00"
        self._segments: tuple[CorridorSegment, ...] = ()
        self._segment_seq = 0
        self._query_cache: dict[tuple, SegmentSearchResult] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.invalidation_events = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def segment_count(self) -> int:
        return len(self._segments)

    def _km_buckets_for(self, km_start: float, km_end: float) -> range:
        b_start = int(math.floor(km_start / self.km_bucket_size))
        b_end = int(math.floor(max(km_start, km_end - 1e-9) / self.km_bucket_size))
        return range(b_start, b_end + 1)

    def _build_segment(self, records: Iterable[SkylightSlotRecord], gen_id: str, seg_id: str) -> CorridorSegment:
        slots: dict[str, SkylightSlotRecord] = {}
        by_profile: dict[str, set[str]] = {}
        by_stone: dict[int, set[str]] = {}
        by_tunnel: dict[bool, set[str]] = {}
        by_line: dict[str, set[str]] = {}
        by_bucket: dict[int, set[str]] = {}
        by_tag: dict[str, set[str]] = {}

        for rec in records:
            prev = slots.get(rec.slot_id)
            if prev is not None and prev.sequence_no > rec.sequence_no:
                continue
            slots[rec.slot_id] = rec

        for sid, rec in slots.items():
            by_profile.setdefault(rec.rail_profile, set()).add(sid)
            by_stone.setdefault(rec.stone_count, set()).add(sid)
            by_tunnel.setdefault(rec.in_tunnel, set()).add(sid)
            by_line.setdefault(rec.line_code, set()).add(sid)
            for b in self._km_buckets_for(rec.km_start, rec.km_end):
                by_bucket.setdefault(b, set()).add(sid)
            for tag in rec.curve_turnout_tags:
                by_tag.setdefault(tag, set()).add(sid)

        return CorridorSegment(
            segment_id=seg_id,
            gen_id=gen_id,
            slots=slots,
            by_rail_profile={k: frozenset(v) for k, v in by_profile.items()},
            by_stone_count={k: frozenset(v) for k, v in by_stone.items()},
            by_tunnel_flag={k: frozenset(v) for k, v in by_tunnel.items()},
            by_line_code={k: frozenset(v) for k, v in by_line.items()},
            by_km_bucket={k: frozenset(v) for k, v in by_bucket.items()},
            by_tag={k: frozenset(v) for k, v in by_tag.items()},
        )

    def append_delta_segment(
        self,
        records: Iterable[SkylightSlotRecord],
        gen_id: str | None = None,
        config_hash: str | None = None,
    ) -> CorridorSegment:
        rec_list = list(records)
        self._segment_seq += 1
        target_gen = gen_id or self._active_gen_id
        seg_id = f"seg-{self._segment_seq:04d}"
        segment = self._build_segment(rec_list, target_gen, seg_id)
        self._segments = (*self._segments, segment)
        self._active_gen_id = target_gen
        if config_hash:
            self.invalidate_cache(config_hash, gen_id=target_gen)
        else:
            self._query_cache.clear()
        return segment

    def merge_segments_atomic(self, gen_id: str, config_hash: str) -> SegmentMergeReport:
        prior_count = len(self._segments)
        merged_slots: dict[str, SkylightSlotRecord] = {}
        total_raw = 0
        for seg in self._segments:
            for sid, rec in seg.slots.items():
                total_raw += 1
                existing = merged_slots.get(sid)
                if existing is None or rec.sequence_no >= existing.sequence_no:
                    merged_slots[sid] = rec

        self._segment_seq += 1
        merged_seg_id = f"seg-merged-{self._segment_seq:04d}"
        compacted = self._build_segment(merged_slots.values(), gen_id, merged_seg_id)
        # Atomic reference swap to compacted immutable segment tuple.
        self._segments = (compacted,) if merged_slots else ()
        cleared = len(self._query_cache)
        self.invalidate_cache(config_hash, gen_id=gen_id)
        return SegmentMergeReport(
            gen_id=gen_id,
            config_hash=config_hash,
            prior_segment_count=prior_count,
            merged_segment_id=merged_seg_id,
            total_unique_slots=len(merged_slots),
            superseded_slots=max(0, total_raw - len(merged_slots)),
            invalidated_entries=cleared,
            details={
                "profile_buckets": len(compacted.by_rail_profile),
                "km_buckets": len(compacted.by_km_bucket),
            },
        )

    def invalidate_cache(self, new_config_hash: str, gen_id: str | None = None) -> int:
        cleared = len(self._query_cache)
        self._query_cache.clear()
        self._active_config_hash = new_config_hash
        if gen_id is not None:
            self._active_gen_id = gen_id
        self.invalidation_events += 1
        return cleared

    def all_slots_snapshot(self) -> dict[str, SkylightSlotRecord]:
        latest: dict[str, SkylightSlotRecord] = {}
        for seg in self._segments:
            for sid, rec in seg.slots.items():
                cur = latest.get(sid)
                if cur is None or rec.sequence_no >= cur.sequence_no:
                    latest[sid] = rec
        return latest

    def _score_slot_in_segment(
        self,
        rec: SkylightSlotRecord,
        query: CorridorPostingsQuery,
    ) -> InvertedCandidateHit | None:
        overlap = min(rec.km_end, query.km_end) - max(rec.km_start, query.km_start)
        if overlap <= 0.0:
            return None
        if query.line_code and rec.line_code != query.line_code:
            return None
        if query.rail_profile and rec.rail_profile != query.rail_profile:
            return None
        if query.stone_count is not None and rec.stone_count != query.stone_count:
            return None
        if query.in_tunnel is not None and rec.in_tunnel != query.in_tunnel:
            return None

        facets: list[str] = ["km_overlap"]
        query_span = max(1e-6, query.km_end - query.km_start)
        slot_span = max(1e-6, rec.km_end - rec.km_start)
        iou = overlap / (query_span + slot_span - overlap)
        score = 2.0 * iou + 0.5 * rec.base_priority

        if query.rail_profile:
            facets.append(f"rail:{rec.rail_profile}")
            score += 0.6
        if query.stone_count is not None:
            facets.append(f"stones:{rec.stone_count}")
            score += 0.4
        if query.in_tunnel is not None:
            facets.append(f"tunnel:{rec.in_tunnel}")
            score += 0.35
        if query.query_tags:
            qset = {t.strip().lower() for t in query.query_tags if t.strip()}
            matched_tags = qset & set(rec.curve_turnout_tags)
            if matched_tags:
                facets.append(f"tags:{len(matched_tags)}")
                score += 0.45 * (len(matched_tags) / len(qset))

        return InvertedCandidateHit(
            slot=rec,
            inv_score=round(score, 8),
            km_overlap_km=round(overlap, 4),
            matched_facets=tuple(facets),
        )

    def query_inverted(
        self,
        query: CorridorPostingsQuery,
        config_hash: str | None = None,
    ) -> SegmentSearchResult:
        effective_hash = config_hash or self._active_config_hash
        if effective_hash != self._active_config_hash:
            self.invalidate_cache(effective_hash)

        key = query.cache_key(effective_hash)
        cached = self._query_cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return SegmentSearchResult(
                config_hash=cached.config_hash,
                gen_id=cached.gen_id,
                hits=cached.hits,
                cache_hit=True,
                segment_count=len(self._segments),
            )

        self.cache_misses += 1
        query_buckets = set(self._km_buckets_for(query.km_start, query.km_end))
        latest_slots: dict[str, SkylightSlotRecord] = {}

        for seg in self._segments:
            cand_ids: set[str] = set()
            for b in query_buckets:
                cand_ids |= seg.by_km_bucket.get(b, frozenset())
            if query.rail_profile:
                cand_ids &= seg.by_rail_profile.get(query.rail_profile, frozenset())
            if query.stone_count is not None:
                cand_ids &= seg.by_stone_count.get(query.stone_count, frozenset())
            if query.in_tunnel is not None:
                cand_ids &= seg.by_tunnel_flag.get(query.in_tunnel, frozenset())
            if query.line_code:
                cand_ids &= seg.by_line_code.get(query.line_code, frozenset())
            for sid in cand_ids:
                rec = seg.slots[sid]
                prev = latest_slots.get(sid)
                if prev is None or rec.sequence_no >= prev.sequence_no:
                    latest_slots[sid] = rec

        hits: list[InvertedCandidateHit] = []
        for rec in latest_slots.values():
            hit = self._score_slot_in_segment(rec, query)
            if hit is not None:
                hits.append(hit)

        hits.sort(key=lambda h: (-h.inv_score, h.slot.km_start, h.slot.slot_id))
        limited = tuple(hits[: max(1, query.limit)])
        result = SegmentSearchResult(
            config_hash=effective_hash,
            gen_id=self._active_gen_id,
            hits=limited,
            cache_hit=False,
            segment_count=len(self._segments),
        )
        self._query_cache[key] = result
        return result
