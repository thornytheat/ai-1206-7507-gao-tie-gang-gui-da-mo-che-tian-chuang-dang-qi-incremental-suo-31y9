"""Data contracts for generation atomic switch, rollback, and cache broadcast."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GenerationSwitchCommand:
    target_gen_id: str
    expected_version: int
    actor_unit: str = "dispatcher"
    reason_note: str = "scheduled skylight generation publish"
    compact_segments: bool = True


@dataclass(frozen=True)
class GenerationRollbackCommand:
    target_gen_id: str
    expected_version: int
    actor_unit: str = "dispatcher"
    reason_note: str = "catenary outage rollback"
    restore_catenary: bool = True


@dataclass(frozen=True)
class GenerationTransitionResult:
    committed: bool
    action_kind: str
    active_gen_id: str
    gen_version: int
    config_hash: str
    status_code: str
    invalidated_modules: tuple[str, ...] = ()
    cleared_cache_entries: dict[str, int] = field(default_factory=dict)
    degraded_storage: bool = False
    storage_status: str = "OK"
