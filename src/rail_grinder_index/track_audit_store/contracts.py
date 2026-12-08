"""Data contracts for hash-chained track audit log and atomic JSON export."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AuditChainEntry:
    chain_seq: int
    event_kind: str
    gen_id: str
    config_hash: str
    prev_sha256: str
    entry_sha256: str
    detail: dict[str, Any]
    ts_utc: str


@dataclass(frozen=True)
class AuditVerifyResult:
    valid: bool
    entry_count: int
    broken_seq: int | None = None
    reason: str = "OK"


@dataclass(frozen=True)
class AuditSnapshotView:
    config_hash: str
    entry_count: int
    latest_sha256: str
    chain_valid: bool
    cache_hit: bool
    entries: tuple[AuditChainEntry, ...] = ()


@dataclass(frozen=True)
class AuditExportResult:
    target_path: str
    written_to_disk: bool
    degraded: bool
    status_code: str
    entry_count: int
    config_hash: str
    payload: dict[str, Any] = field(default_factory=dict)
    error_detail: str = ""
