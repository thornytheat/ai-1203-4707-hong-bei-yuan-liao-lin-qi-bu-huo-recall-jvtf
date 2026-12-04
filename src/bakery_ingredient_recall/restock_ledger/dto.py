from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

from bakery_ingredient_recall.coldchain_ban_gate import BanDecision
from bakery_ingredient_recall.shelf_life_fusion import FusedCandidate


class LedgerError(RuntimeError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error_code": self.error_code, "message": self.message}


@dataclass(frozen=True, slots=True)
class RestockPlanLine:
    line_no: int
    query_text: str
    requested_display: str
    top_candidates: Tuple[FusedCandidate, ...]
    blocked_count: int
    status: str

    def to_dict(self) -> dict[str, object]:
        return {
            "line_no": self.line_no,
            "query_text": self.query_text,
            "requested_display": self.requested_display,
            "status": self.status,
            "blocked_count": self.blocked_count,
            "top_candidates": [cand.to_dict() for cand in self.top_candidates],
        }


@dataclass(frozen=True, slots=True)
class DispatchReceipt:
    dispatch_id: str
    order_id: str
    store_id: str
    created_at: str
    demand_digest: str
    blacklist_revision: int
    blacklist_digest: str
    batch_expiry_digest: str
    fusion_policy_hash: str
    status: str
    plan_lines: Tuple[RestockPlanLine, ...]
    blocked_decisions: Tuple[BanDecision, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "dispatch_id": self.dispatch_id,
            "order_id": self.order_id,
            "store_id": self.store_id,
            "created_at": self.created_at,
            "demand_digest": self.demand_digest,
            "blacklist_revision": self.blacklist_revision,
            "blacklist_digest": self.blacklist_digest,
            "batch_expiry_digest": self.batch_expiry_digest,
            "fusion_policy_hash": self.fusion_policy_hash,
            "status": self.status,
            "line_count": len(self.plan_lines),
            "blocked_total": len(self.blocked_decisions),
            "plan_lines": [line.to_dict() for line in self.plan_lines],
            "blocked_decisions": [dec.to_dict() for dec in self.blocked_decisions],
        }


@dataclass(frozen=True, slots=True)
class SnapshotReceipt:
    snapshot_path: str
    exported_at: str
    record_count: int
    latest_blacklist_revision: int
    snapshot_sha256: str
    journal_mode: str

    def to_dict(self) -> dict[str, object]:
        return {
            "snapshot_path": self.snapshot_path,
            "exported_at": self.exported_at,
            "record_count": self.record_count,
            "latest_blacklist_revision": self.latest_blacklist_revision,
            "snapshot_sha256": self.snapshot_sha256,
            "journal_mode": self.journal_mode,
        }


@dataclass(frozen=True, slots=True)
class LedgerSummary:
    db_path: str
    journal_mode: str
    total_dispatches: int
    total_blocked_events: int
    latest_blacklist_revision: int
    recent_dispatch_ids: Tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "db_path": self.db_path,
            "journal_mode": self.journal_mode,
            "total_dispatches": self.total_dispatches,
            "total_blocked_events": self.total_blocked_events,
            "latest_blacklist_revision": self.latest_blacklist_revision,
            "recent_dispatch_ids": list(self.recent_dispatch_ids),
        }
