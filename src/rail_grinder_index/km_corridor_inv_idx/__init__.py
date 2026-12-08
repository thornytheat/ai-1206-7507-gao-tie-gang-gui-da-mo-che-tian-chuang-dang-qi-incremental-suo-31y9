"""Subpackage for corridor km-post inverted segment index."""

from .contracts import (
    CorridorPostingsQuery,
    CorridorSegment,
    InvertedCandidateHit,
    SegmentMergeReport,
    SegmentSearchResult,
)
from .service import KmCorridorIndexService

__all__ = [
    "CorridorPostingsQuery",
    "CorridorSegment",
    "InvertedCandidateHit",
    "KmCorridorIndexService",
    "SegmentMergeReport",
    "SegmentSearchResult",
]
