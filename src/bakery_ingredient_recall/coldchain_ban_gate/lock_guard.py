from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Iterable, Mapping, Sequence

from bakery_ingredient_recall.bakery_demand_norm import normalize_query_text

from .dto import (
    BanDecision,
    BanEntry,
    BanFilterReport,
    BanGateError,
    BatchCandidate,
    StaleRevisionError,
    StorageZonePolicy,
)

DEFAULT_ZONE_POLICIES: dict[str, StorageZonePolicy] = {
    "CHILLED_2_6C": StorageZonePolicy("CHILLED_2_6C", 2.0, 6.0, 45, 24),
    "FROZEN_M18C": StorageZonePolicy("FROZEN_M18C", -22.0, -16.0, 30, 48),
    "COOL_DRY_15_20C": StorageZonePolicy("COOL_DRY_15_20C", 12.0, 22.0, 180, 36),
}


def load_storage_policies(raw_rules: Mapping[str, object] | None) -> dict[str, StorageZonePolicy]:
    if not raw_rules:
        return dict(DEFAULT_ZONE_POLICIES)
    zones = raw_rules.get("storage_zones")
    if not isinstance(zones, Mapping):
        return dict(DEFAULT_ZONE_POLICIES)
    parsed: dict[str, StorageZonePolicy] = {}
    for zone_id, cfg in zones.items():
        if not isinstance(cfg, Mapping):
            continue
        parsed[str(zone_id)] = StorageZonePolicy(
            zone_id=str(zone_id),
            min_temp_c=float(cfg.get("min_temp_c", 2.0)),
            max_temp_c=float(cfg.get("max_temp_c", 6.0)),
            max_excursion_minutes=int(cfg.get("max_excursion_minutes", 45)),
            min_remaining_shelf_hours=int(cfg.get("min_remaining_shelf_hours", 24)),
        )
    return parsed or dict(DEFAULT_ZONE_POLICIES)


def compute_batch_expiry_digest(candidates: Sequence[BatchCandidate]) -> str:
    canonical = [
        {
            "sku_id": c.sku_id,
            "batch_id": c.batch_id,
            "zone": c.storage_zone,
            "shelf_hours": c.remaining_shelf_hours,
            "excursion_min": c.max_excursion_minutes,
        }
        for c in sorted(candidates, key=lambda item: (item.batch_id, item.sku_id))
    ]
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ColdChainBanGate:
    def __init__(
        self,
        initial_entries: Sequence[BanEntry] = (),
        *,
        revision: int = 1,
        updated_by: str = "system_bootstrap",
        zone_policies: Mapping[str, StorageZonePolicy] | None = None,
    ) -> None:
        if revision < 0:
            raise BanGateError("INVALID_REVISION", f"Revision must be non-negative, got {revision}")
        self._revision: int = int(revision)
        self._updated_by: str = updated_by
        self._updated_at: str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._zone_policies: dict[str, StorageZonePolicy] = (
            dict(zone_policies) if zone_policies else dict(DEFAULT_ZONE_POLICIES)
        )
        self._entries_by_batch: dict[str, BanEntry] = {}
        for entry in initial_entries:
            self._entries_by_batch[entry.batch_id] = entry
        self._history: list[dict[str, object]] = [
            {
                "revision": self._revision,
                "updated_by": self._updated_by,
                "updated_at": self._updated_at,
                "entry_count": len(self._entries_by_batch),
            }
        ]

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def updated_by(self) -> str:
        return self._updated_by

    @property
    def updated_at(self) -> str:
        return self._updated_at

    def active_entries(self) -> tuple[BanEntry, ...]:
        return tuple(self._entries_by_batch[key] for key in sorted(self._entries_by_batch))

    def blacklist_digest(self) -> str:
        payload = {
            "revision": self._revision,
            "entries": [entry.to_dict() for entry in self.active_entries()],
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def revision_history(self) -> tuple[dict[str, object], ...]:
        return tuple(dict(item) for item in self._history)

    def apply_ban_update(
        self,
        *,
        expected_revision: int,
        add_entries: Sequence[BanEntry] = (),
        remove_batch_ids: Sequence[str] = (),
        updated_by: str = "dispatcher",
    ) -> int:
        if expected_revision != self._revision:
            raise StaleRevisionError(
                expected_revision=expected_revision,
                current_revision=self._revision,
            )

        staged = dict(self._entries_by_batch)
        for batch_id in remove_batch_ids:
            cleaned = batch_id.strip()
            staged.pop(cleaned, None)
        for entry in add_entries:
            if not normalize_query_text(entry.batch_id):
                raise BanGateError("INVALID_BATCH_ID", "Ban entry batch_id cannot be empty")
            staged[entry.batch_id] = entry

        self._entries_by_batch = staged
        self._revision += 1
        self._updated_by = updated_by.strip() or "dispatcher"
        self._updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._history.append(
            {
                "revision": self._revision,
                "updated_by": self._updated_by,
                "updated_at": self._updated_at,
                "added": [e.batch_id for e in add_entries],
                "removed": list(remove_batch_ids),
                "entry_count": len(self._entries_by_batch),
            }
        )
        return self._revision

    def evaluate_candidate(self, candidate: BatchCandidate) -> BanDecision:
        explicit = self._entries_by_batch.get(candidate.batch_id)
        if explicit is not None:
            return BanDecision(
                sku_id=candidate.sku_id,
                batch_id=candidate.batch_id,
                allowed=False,
                reason_code=explicit.reason_code,
                detail=explicit.detail or f"Batch {candidate.batch_id} is on cold-chain ban list",
                blacklist_revision=self._revision,
                remaining_shelf_hours=candidate.remaining_shelf_hours,
            )

        zone = self._zone_policies.get(
            candidate.storage_zone,
            DEFAULT_ZONE_POLICIES["CHILLED_2_6C"],
        )
        if candidate.max_excursion_minutes > zone.max_excursion_minutes:
            return BanDecision(
                sku_id=candidate.sku_id,
                batch_id=candidate.batch_id,
                allowed=False,
                reason_code="COLDCHAIN_EXCURSION",
                detail=(
                    f"Excursion {candidate.max_excursion_minutes} min exceeds "
                    f"{zone.zone_id} limit ({zone.max_excursion_minutes} min)"
                ),
                blacklist_revision=self._revision,
                remaining_shelf_hours=candidate.remaining_shelf_hours,
            )

        if candidate.remaining_shelf_hours < zone.min_remaining_shelf_hours:
            return BanDecision(
                sku_id=candidate.sku_id,
                batch_id=candidate.batch_id,
                allowed=False,
                reason_code="SHELF_LIFE_BELOW_SAFETY_FLOOR",
                detail=(
                    f"Remaining shelf life {candidate.remaining_shelf_hours}h below "
                    f"{zone.zone_id} safety floor ({zone.min_remaining_shelf_hours}h)"
                ),
                blacklist_revision=self._revision,
                remaining_shelf_hours=candidate.remaining_shelf_hours,
            )

        if candidate.available_qty <= 0:
            return BanDecision(
                sku_id=candidate.sku_id,
                batch_id=candidate.batch_id,
                allowed=False,
                reason_code="ZERO_AVAILABLE_STOCK",
                detail=f"Batch {candidate.batch_id} has zero dispatchable inventory",
                blacklist_revision=self._revision,
                remaining_shelf_hours=candidate.remaining_shelf_hours,
            )

        return BanDecision(
            sku_id=candidate.sku_id,
            batch_id=candidate.batch_id,
            allowed=True,
            reason_code="CLEARED",
            detail="Passed cold-chain temperature and shelf-life safety checks",
            blacklist_revision=self._revision,
            remaining_shelf_hours=candidate.remaining_shelf_hours,
        )

    def filter_candidates(self, candidates: Iterable[BatchCandidate]) -> BanFilterReport:
        candidate_list = list(candidates)
        allowed: list[BatchCandidate] = []
        blocked: list[BanDecision] = []
        for candidate in candidate_list:
            decision = self.evaluate_candidate(candidate)
            if decision.allowed:
                allowed.append(candidate)
            else:
                blocked.append(decision)
        return BanFilterReport(
            blacklist_revision=self._revision,
            blacklist_digest=self.blacklist_digest(),
            batch_expiry_digest=compute_batch_expiry_digest(candidate_list),
            allowed_batches=tuple(allowed),
            blocked_decisions=tuple(blocked),
        )
