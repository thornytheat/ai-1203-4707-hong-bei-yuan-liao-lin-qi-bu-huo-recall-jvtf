from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Tuple


class BanGateError(ValueError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message

    def to_dict(self) -> dict[str, object]:
        return {"error_code": self.error_code, "message": self.message}


class StaleRevisionError(BanGateError):
    def __init__(self, expected_revision: int, current_revision: int) -> None:
        super().__init__(
            "CONFLICT_STALE_REVISION",
            f"Optimistic lock rejected stale revision {expected_revision}; active revision is {current_revision}",
        )
        self.expected_revision = expected_revision
        self.current_revision = current_revision

    def to_dict(self) -> dict[str, object]:
        return {
            "error_code": self.error_code,
            "message": self.message,
            "expected_revision": self.expected_revision,
            "current_revision": self.current_revision,
        }


@dataclass(frozen=True, slots=True)
class StorageZonePolicy:
    zone_id: str
    min_temp_c: float
    max_temp_c: float
    max_excursion_minutes: int
    min_remaining_shelf_hours: int


@dataclass(frozen=True, slots=True)
class BanEntry:
    batch_id: str
    sku_id: str
    reason_code: str
    detail: str
    severity: str = "HARD_BLOCK"
    effective_until: str = ""

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "BanEntry":
        return cls(
            batch_id=str(payload["batch_id"]).strip(),
            sku_id=str(payload.get("sku_id", "")).strip(),
            reason_code=str(payload.get("reason_code", "MANUAL_HOLD")).strip(),
            detail=str(payload.get("detail", "")).strip(),
            severity=str(payload.get("severity", "HARD_BLOCK")).strip(),
            effective_until=str(payload.get("effective_until", "")).strip(),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "batch_id": self.batch_id,
            "sku_id": self.sku_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "severity": self.severity,
            "effective_until": self.effective_until,
        }


@dataclass(frozen=True, slots=True)
class BatchCandidate:
    sku_id: str
    batch_id: str
    name: str
    storage_zone: str
    base_unit: str
    available_qty: Decimal
    remaining_shelf_hours: int
    max_excursion_minutes: int
    exposure_position: int = 1

    @classmethod
    def from_master_record(cls, record: Mapping[str, object]) -> "BatchCandidate":
        return cls(
            sku_id=str(record["sku_id"]),
            batch_id=str(record["batch_id"]),
            name=str(record["name"]),
            storage_zone=str(record.get("storage_zone", "CHILLED_2_6C")),
            base_unit=str(record.get("base_unit", "g")),
            available_qty=Decimal(str(record.get("available_qty", "0.000"))),
            remaining_shelf_hours=int(record.get("remaining_shelf_hours", 0)),
            max_excursion_minutes=int(record.get("max_excursion_minutes", 0)),
            exposure_position=max(1, int(record.get("exposure_position", 1))),
        )


@dataclass(frozen=True, slots=True)
class BanDecision:
    sku_id: str
    batch_id: str
    allowed: bool
    reason_code: str
    detail: str
    blacklist_revision: int
    remaining_shelf_hours: int

    def to_dict(self) -> dict[str, object]:
        return {
            "sku_id": self.sku_id,
            "batch_id": self.batch_id,
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "blacklist_revision": self.blacklist_revision,
            "remaining_shelf_hours": self.remaining_shelf_hours,
        }


@dataclass(frozen=True, slots=True)
class BanFilterReport:
    blacklist_revision: int
    blacklist_digest: str
    batch_expiry_digest: str
    allowed_batches: Tuple[BatchCandidate, ...]
    blocked_decisions: Tuple[BanDecision, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "blacklist_revision": self.blacklist_revision,
            "blacklist_digest": self.blacklist_digest,
            "batch_expiry_digest": self.batch_expiry_digest,
            "allowed_count": len(self.allowed_batches),
            "blocked_count": len(self.blocked_decisions),
            "blocked_decisions": [dec.to_dict() for dec in self.blocked_decisions],
        }
