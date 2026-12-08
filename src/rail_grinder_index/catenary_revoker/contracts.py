"""Data contracts for catenary power-off revocation and rollback state restore."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class UtcHalfOpenWindow:
    slot_id: str
    corridor_code: str
    window_start_utc: str
    window_end_utc: str


@dataclass(frozen=True)
class CatenaryTombstone:
    order_id: str
    corridor_code: str
    outage_start_utc: str
    outage_end_utc: str
    outage_start_epoch: float
    outage_end_epoch: float
    gen_id: str
    reason: str
    active: bool = True
    affected_slot_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RevocationBatchReport:
    order_id: str
    corridor_code: str
    outage_start_utc: str
    outage_end_utc: str
    revoked_slot_ids: tuple[str, ...]
    unaffected_slot_ids: tuple[str, ...]
    active_tombstone_count: int
    tombstone_digest: str
    status_code: str = "OK"


@dataclass(frozen=True)
class RollbackRestoreReport:
    restored_from_snapshot: str
    target_order_id: str
    restored_tombstone_count: int
    reactivated_slot_ids: tuple[str, ...]
    tombstone_digest: str
    status_code: str = "OK"
    metadata: dict[str, str] = field(default_factory=dict)
