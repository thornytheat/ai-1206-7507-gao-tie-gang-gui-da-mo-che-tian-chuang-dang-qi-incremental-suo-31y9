"""Subpackage for incremental skylight-window delta ingestion and alias folding."""

from .contracts import (
    DeltaIngestReport,
    IngestPolicy,
    RejectedDeltaRecord,
    SkylightSlotRecord,
)
from .service import AliasEquivalenceFolder, GrinderDeltaIngestorService

__all__ = [
    "AliasEquivalenceFolder",
    "DeltaIngestReport",
    "GrinderDeltaIngestorService",
    "IngestPolicy",
    "RejectedDeltaRecord",
    "SkylightSlotRecord",
]
