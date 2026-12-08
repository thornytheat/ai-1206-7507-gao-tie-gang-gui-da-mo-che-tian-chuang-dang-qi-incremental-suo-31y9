"""Order-independent alias folding and malformed skylight delta validation."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Iterable

from .contracts import (
    DeltaIngestReport,
    IngestPolicy,
    RejectedDeltaRecord,
    SkylightSlotRecord,
)


def normalize_utc_timestamp(raw_ts: object) -> tuple[str | None, float | None]:
    """Parse ISO-8601 timestamp (Z or +HH:MM) and return canonical UTC string + epoch seconds."""
    if not isinstance(raw_ts, str):
        return None, None
    cleaned = raw_ts.strip().lstrip("\ufeff")
    if not cleaned:
        return None, None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None, None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    as_utc = parsed.astimezone(timezone.utc)
    return as_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), as_utc.timestamp()


class AliasEquivalenceFolder:
    """Disjoint-set equivalence class folder independent of pair insertion order."""

    def __init__(self, pairs: Iterable[tuple[str, str]] = ()) -> None:
        self._parent: dict[str, str] = {}
        self.add_pairs(pairs)

    @staticmethod
    def _clean_token(token: str) -> str:
        return token.strip().lstrip("\ufeff").upper() if token.isascii() else token.strip().lstrip("\ufeff")

    def add_pairs(self, pairs: Iterable[tuple[str, str]]) -> None:
        for raw_a, raw_b in pairs:
            tok_a = self._clean_token(str(raw_a))
            tok_b = self._clean_token(str(raw_b))
            if not tok_a or not tok_b:
                continue
            self._union(tok_a, tok_b)

    def _find(self, item: str) -> str:
        if item not in self._parent:
            self._parent[item] = item
            return item
        root = item
        while self._parent[root] != root:
            root = self._parent[root]
        cur = item
        while cur != root:
            nxt = self._parent[cur]
            self._parent[cur] = root
            cur = nxt
        return root

    def _union(self, a: str, b: str) -> None:
        ra = self._find(a)
        rb = self._find(b)
        if ra != rb:
            if ra < rb:
                self._parent[rb] = ra
            else:
                self._parent[ra] = rb

    def representative_map(self) -> dict[str, str]:
        groups: dict[str, list[str]] = {}
        for token in sorted(self._parent):
            root = self._find(token)
            groups.setdefault(root, []).append(token)
        mapping: dict[str, str] = {}
        for members in groups.values():
            # Representative depends solely on class membership, never arrival order.
            rep = min(members, key=lambda val: (0 if val.isascii() else 1, len(val), val))
            for member in members:
                mapping[member] = rep
        return mapping

    def resolve(self, raw_token: str) -> str:
        cleaned = self._clean_token(str(raw_token))
        if not cleaned:
            return ""
        rep_map = self.representative_map()
        return rep_map.get(cleaned, cleaned)


class GrinderDeltaIngestorService:
    """Validates, deduplicates, and folds incremental skylight-window deltas."""

    def __init__(self, policy: IngestPolicy | None = None) -> None:
        self.policy = policy or IngestPolicy()
        self._seen_sequences: set[int] = set()
        self._line_folder = AliasEquivalenceFolder(self.policy.line_alias_pairs)
        self._station_folder = AliasEquivalenceFolder(self.policy.station_alias_pairs)

    def reset_sequence_watermark(self) -> None:
        self._seen_sequences.clear()

    def register_aliases(
        self,
        line_pairs: Iterable[tuple[str, str]] = (),
        station_pairs: Iterable[tuple[str, str]] = (),
    ) -> None:
        self._line_folder.add_pairs(line_pairs)
        self._station_folder.add_pairs(station_pairs)

    def resolve_line_code(self, raw_line: str) -> str:
        return self._line_folder.resolve(raw_line)

    def resolve_station_code(self, raw_station: str) -> str:
        return self._station_folder.resolve(raw_station)

    def _parse_finite_float(self, val: object) -> float | None:
        if isinstance(val, bool):
            return None
        try:
            num = float(val)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) else None

    def _parse_strict_int(self, val: object) -> int | None:
        if isinstance(val, bool) or not isinstance(val, int):
            if isinstance(val, str) and val.strip().lstrip("-").isdigit():
                return int(val.strip())
            return None
        return val

    def validate_single(self, raw: dict) -> tuple[SkylightSlotRecord | None, RejectedDeltaRecord | None]:
        slot_id = str(raw.get("slot_id", "")).strip().lstrip("\ufeff")
        seq_no = self._parse_strict_int(raw.get("sequence_no"))
        if not slot_id:
            return None, RejectedDeltaRecord("", seq_no, "MISSING_SLOT_ID", "slot_id is required")
        if seq_no is None or seq_no < 1:
            return None, RejectedDeltaRecord(slot_id, seq_no, "INVALID_SEQUENCE_NO", "sequence_no must be >= 1")
        if seq_no in self._seen_sequences:
            return None, RejectedDeltaRecord(slot_id, seq_no, "DUPLICATE_SEQUENCE_NO", f"duplicate sequence {seq_no}")

        km_start = self._parse_finite_float(raw.get("km_start"))
        km_end = self._parse_finite_float(raw.get("km_end"))
        if km_start is None or km_end is None or km_start >= km_end:
            return None, RejectedDeltaRecord(
                slot_id,
                seq_no,
                "INVALID_KM_SPAN",
                f"invalid km range [{raw.get('km_start')}, {raw.get('km_end')})",
            )
        if km_start < self.policy.min_km or km_end > self.policy.max_km:
            return None, RejectedDeltaRecord(
                slot_id,
                seq_no,
                "OUT_OF_CORRIDOR",
                f"km [{km_start}, {km_end}) outside [{self.policy.min_km}, {self.policy.max_km}]",
            )

        grind_passes = self._parse_strict_int(raw.get("grind_passes"))
        if grind_passes is None or grind_passes < 1 or grind_passes > self.policy.max_grind_passes:
            return None, RejectedDeltaRecord(
                slot_id,
                seq_no,
                "INVALID_GRIND_PASS",
                f"grind_passes={raw.get('grind_passes')} out of [1, {self.policy.max_grind_passes}]",
            )

        rail_profile = str(raw.get("rail_profile", "")).strip().lower()
        stone_count = self._parse_strict_int(raw.get("stone_count"))
        if (
            rail_profile not in self.policy.allowed_rail_profiles
            or stone_count not in self.policy.allowed_stone_counts
        ):
            return None, RejectedDeltaRecord(
                slot_id,
                seq_no,
                "INVALID_RAIL_PROFILE",
                f"rail_profile={rail_profile} stone_count={stone_count}",
            )

        start_iso, start_epoch = normalize_utc_timestamp(raw.get("window_start_utc"))
        end_iso, end_epoch = normalize_utc_timestamp(raw.get("window_end_utc"))
        if start_iso is None or end_iso is None or start_epoch is None or end_epoch is None or start_epoch >= end_epoch:
            return None, RejectedDeltaRecord(
                slot_id,
                seq_no,
                "INVALID_UTC_WINDOW",
                f"window [{raw.get('window_start_utc')}, {raw.get('window_end_utc')})",
            )

        base_priority = self._parse_finite_float(raw.get("base_priority", 0.5))
        if base_priority is None or not (0.0 <= base_priority <= 1.0):
            return None, RejectedDeltaRecord(
                slot_id, seq_no, "INVALID_PRIORITY", f"base_priority={raw.get('base_priority')}"
            )
        exposure_pos = self._parse_strict_int(raw.get("exposure_position", 1))
        if exposure_pos is None or exposure_pos < 1:
            exposure_pos = 1

        raw_line = str(raw.get("line_code", "")).strip()
        raw_start_st = str(raw.get("start_station", "")).strip()
        raw_end_st = str(raw.get("end_station", "")).strip()
        if not raw_line or not raw_start_st or not raw_end_st:
            return None, RejectedDeltaRecord(slot_id, seq_no, "MISSING_CORRIDOR_META", "line/station missing")

        tags_raw = raw.get("curve_turnout_tags") or ()
        tags = tuple(sorted({str(t).strip().lower() for t in tags_raw if str(t).strip()}))

        record = SkylightSlotRecord(
            slot_id=slot_id,
            sequence_no=seq_no,
            line_code=self._line_folder.resolve(raw_line),
            start_station=self._station_folder.resolve(raw_start_st),
            end_station=self._station_folder.resolve(raw_end_st),
            km_start=round(km_start, 4),
            km_end=round(km_end, 4),
            rail_profile=rail_profile,
            stone_count=stone_count,
            in_tunnel=bool(raw.get("in_tunnel", False)),
            grind_passes=grind_passes,
            window_start_utc=start_iso,
            window_end_utc=end_iso,
            curve_turnout_tags=tags,
            base_priority=round(base_priority, 6),
            exposure_position=exposure_pos,
            raw_line_code=raw_line,
            raw_start_station=raw_start_st,
            raw_end_station=raw_end_st,
        )
        return record, None

    def ingest_batch(
        self,
        raw_deltas: Iterable[dict],
        extra_line_aliases: Iterable[tuple[str, str]] = (),
        extra_station_aliases: Iterable[tuple[str, str]] = (),
    ) -> DeltaIngestReport:
        self.register_aliases(extra_line_aliases, extra_station_aliases)
        accepted: list[SkylightSlotRecord] = []
        rejected: list[RejectedDeltaRecord] = []
        dup_count = 0

        for item in raw_deltas:
            if not isinstance(item, dict):
                rejected.append(RejectedDeltaRecord("", None, "MALFORMED_RECORD", "delta item must be dict"))
                continue
            record, err = self.validate_single(item)
            if err is not None:
                if err.reason_code == "DUPLICATE_SEQUENCE_NO":
                    dup_count += 1
                rejected.append(err)
                continue
            assert record is not None
            self._seen_sequences.add(record.sequence_no)
            accepted.append(record)

        accepted.sort(key=lambda r: (r.sequence_no, r.slot_id))
        return DeltaIngestReport(
            accepted=tuple(accepted),
            rejected=tuple(rejected),
            canonical_line_map=self._line_folder.representative_map(),
            canonical_station_map=self._station_folder.representative_map(),
            duplicate_count=dup_count,
        )
