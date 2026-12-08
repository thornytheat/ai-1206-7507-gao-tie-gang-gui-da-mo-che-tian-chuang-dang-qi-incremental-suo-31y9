"""SHA-256 hash-chained audit store with config_hash caching and atomic fsync+replace export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..corridor_wal_db import CorridorWalDB
from .contracts import (
    AuditChainEntry,
    AuditExportResult,
    AuditSnapshotView,
    AuditVerifyResult,
)

GENESIS_SHA256 = "0" * 64


class TrackAuditStoreService:
    """Maintains tamper-evident SHA-256 audit chain and atomic JSON export."""

    def __init__(
        self,
        wal_db: CorridorWalDB | None = None,
        initial_config_hash: str = "init-digest",
    ) -> None:
        self._wal_db = wal_db
        self._entries: list[AuditChainEntry] = []
        self._active_config_hash = initial_config_hash
        self._view_cache: dict[tuple[str, int], AuditSnapshotView] = {}
        self.invalidation_events = 0
        if self._wal_db is not None:
            self._hydrate_from_wal()

    def _hydrate_from_wal(self) -> None:
        assert self._wal_db is not None
        self._entries.clear()
        for row in self._wal_db.fetch_audit_rows():
            self._entries.append(
                AuditChainEntry(
                    chain_seq=int(row["chain_seq"]),
                    event_kind=str(row["event_kind"]),
                    gen_id=str(row["gen_id"]),
                    config_hash=str(row["config_digest"]),
                    prev_sha256=str(row["prev_sha256"]),
                    entry_sha256=str(row["entry_sha256"]),
                    detail=dict(row["detail"]),
                    ts_utc=str(row["ts_utc"]),
                )
            )

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @staticmethod
    def _compute_entry_hash(
        chain_seq: int,
        event_kind: str,
        gen_id: str,
        config_hash: str,
        prev_sha256: str,
        detail: dict[str, Any],
        ts_utc: str,
    ) -> str:
        body = json.dumps(
            {
                "chain_seq": chain_seq,
                "event_kind": event_kind,
                "gen_id": gen_id,
                "config_hash": config_hash,
                "prev_sha256": prev_sha256,
                "detail": detail,
                "ts_utc": ts_utc,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def invalidate_cache(self, new_config_hash: str) -> int:
        cleared = len(self._view_cache)
        self._view_cache.clear()
        self._active_config_hash = new_config_hash
        self.invalidation_events += 1
        return cleared

    def record_event(
        self,
        event_kind: str,
        gen_id: str,
        config_hash: str,
        detail: dict[str, Any] | None = None,
        ts_utc: str | None = None,
    ) -> AuditChainEntry:
        payload_detail = dict(detail or {})
        stamp = ts_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        prev_hash = self._entries[-1].entry_sha256 if self._entries else GENESIS_SHA256
        next_seq = (self._entries[-1].chain_seq + 1) if self._entries else 1
        entry_hash = self._compute_entry_hash(
            chain_seq=next_seq,
            event_kind=event_kind,
            gen_id=gen_id,
            config_hash=config_hash,
            prev_sha256=prev_hash,
            detail=payload_detail,
            ts_utc=stamp,
        )
        if self._wal_db is not None:
            persisted_seq = self._wal_db.append_audit_row(
                event_kind=event_kind,
                gen_id=gen_id,
                config_digest=config_hash,
                prev_sha256=prev_hash,
                entry_sha256=entry_hash,
                detail=payload_detail,
                ts_utc=stamp,
            )
            if persisted_seq != next_seq:
                next_seq = persisted_seq
                entry_hash = self._compute_entry_hash(
                    chain_seq=next_seq,
                    event_kind=event_kind,
                    gen_id=gen_id,
                    config_hash=config_hash,
                    prev_sha256=prev_hash,
                    detail=payload_detail,
                    ts_utc=stamp,
                )
        entry = AuditChainEntry(
            chain_seq=next_seq,
            event_kind=event_kind,
            gen_id=gen_id,
            config_hash=config_hash,
            prev_sha256=prev_hash,
            entry_sha256=entry_hash,
            detail=payload_detail,
            ts_utc=stamp,
        )
        self._entries.append(entry)
        self._view_cache.clear()
        return entry

    def verify_chain(self) -> AuditVerifyResult:
        expected_prev = GENESIS_SHA256
        for entry in self._entries:
            if entry.prev_sha256 != expected_prev:
                return AuditVerifyResult(
                    valid=False,
                    entry_count=len(self._entries),
                    broken_seq=entry.chain_seq,
                    reason=f"prev_sha256 mismatch at seq {entry.chain_seq}",
                )
            recomputed = self._compute_entry_hash(
                chain_seq=entry.chain_seq,
                event_kind=entry.event_kind,
                gen_id=entry.gen_id,
                config_hash=entry.config_hash,
                prev_sha256=entry.prev_sha256,
                detail=entry.detail,
                ts_utc=entry.ts_utc,
            )
            if recomputed != entry.entry_sha256:
                return AuditVerifyResult(
                    valid=False,
                    entry_count=len(self._entries),
                    broken_seq=entry.chain_seq,
                    reason=f"entry_sha256 tamper detected at seq {entry.chain_seq}",
                )
            expected_prev = entry.entry_sha256
        return AuditVerifyResult(valid=True, entry_count=len(self._entries), broken_seq=None, reason="OK")

    def snapshot_view(self, config_hash: str | None = None, limit: int = 100) -> AuditSnapshotView:
        effective_hash = config_hash or self._active_config_hash
        if effective_hash != self._active_config_hash:
            self.invalidate_cache(effective_hash)
        key = (effective_hash, int(limit))
        cached = self._view_cache.get(key)
        if cached is not None:
            return AuditSnapshotView(
                config_hash=cached.config_hash,
                entry_count=cached.entry_count,
                latest_sha256=cached.latest_sha256,
                chain_valid=cached.chain_valid,
                cache_hit=True,
                entries=cached.entries,
            )
        verify = self.verify_chain()
        tail = tuple(self._entries[-max(1, limit):]) if self._entries else ()
        latest = self._entries[-1].entry_sha256 if self._entries else GENESIS_SHA256
        view = AuditSnapshotView(
            config_hash=effective_hash,
            entry_count=len(self._entries),
            latest_sha256=latest,
            chain_valid=verify.valid,
            cache_hit=False,
            entries=tail,
        )
        self._view_cache[key] = view
        return view

    def export_json_atomic(self, target_path: str | Path, config_hash: str | None = None) -> AuditExportResult:
        effective_hash = config_hash or self._active_config_hash
        verify = self.verify_chain()
        payload = {
            "config_hash": effective_hash,
            "chain_valid": verify.valid,
            "entry_count": len(self._entries),
            "latest_sha256": self._entries[-1].entry_sha256 if self._entries else GENESIS_SHA256,
            "entries": [
                {
                    "chain_seq": e.chain_seq,
                    "event_kind": e.event_kind,
                    "gen_id": e.gen_id,
                    "config_hash": e.config_hash,
                    "prev_sha256": e.prev_sha256,
                    "entry_sha256": e.entry_sha256,
                    "detail": e.detail,
                    "ts_utc": e.ts_utc,
                }
                for e in self._entries
            ],
        }
        target = Path(target_path)
        tmp_path: Path | None = None
        try:
            for ancestor in [target.parent, *target.parent.parents]:
                if ancestor.exists() and ancestor.is_file():
                    raise OSError(f"Export parent path blocked by regular file: {ancestor}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=".audit_export_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
                tmp.write("\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(str(tmp_path), str(target))
            return AuditExportResult(
                target_path=str(target),
                written_to_disk=True,
                degraded=False,
                status_code="OK",
                entry_count=len(self._entries),
                config_hash=effective_hash,
                payload=payload,
            )
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return AuditExportResult(
                target_path=str(target),
                written_to_disk=False,
                degraded=True,
                status_code="DEGRADED_UNWRITABLE_PATH",
                entry_count=len(self._entries),
                config_hash=effective_hash,
                payload=payload,
                error_detail=str(exc),
            )
