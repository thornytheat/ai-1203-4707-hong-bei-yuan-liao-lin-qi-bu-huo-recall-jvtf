"""M8 调拨清单与批次占用裁定（transfer_allocation）。

把 M1-M6 多路召回融合后的排序结果落成库房可照单拣货的调拨清单，
并在 SQLite WAL 台账上提供：

* 批次级库存占用（active reservation）强一致约束：``占用 + 本单 <= 实存``；
* 同一缺口单 ``(order_id, demand_digest)`` 超时重试幂等，不重复占货；
* 回执生命周期 ``ISSUED -> PICKING -> PICKED``，一旦开始拣货，批次与数量冻结；
* 并发争抢同一批次时的回执裁定：``KEEP_ORIGINAL``（保留原回执）或
  ``SWITCH_BATCH``（可替代单换批、原回执原子作废、新回执接管）。

本包只依赖 Python 标准库与同项目的基础 DTO 约定，不反向依赖编排层。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import Mapping, Sequence, Tuple

QUANTUM = Decimal("0.001")
ZERO_QTY = Decimal("0.000")

#: 计入“当前占用”的分配行状态：预占、拣货冻结、已拣货都不能再被别的单挪用。
ACTIVE_ALLOCATION_STATES: Tuple[str, ...] = ("RESERVED", "PICK_LOCKED", "PICKED")


class ReceiptStatus(str, Enum):
    """调拨回执（拣货单）生命周期状态。"""

    ISSUED = "ISSUED"        # 回执已签发，库房尚未开始拣货；允许裁定换批
    PICKING = "PICKING"      # 库房已开始拣货，批次/数量冻结
    PICKED = "PICKED"        # 拣货完成
    SUPERSEDED = "SUPERSEDED"  # 被换批裁定作废，由 superseded_by 指向新回执
    CANCELLED = "CANCELLED"  # 人工取消，占用释放


class AllocationLineState(str, Enum):
    RESERVED = "RESERVED"          # 已预占，等待库房拣货
    PICK_LOCKED = "PICK_LOCKED"    # 库房开始拣货，冻结
    PICKED = "PICKED"              # 已拣货
    SUPERSEDED = "SUPERSEDED"      # 随原回执换批作废，占用释放
    RELEASED = "RELEASED"          # 随回执取消释放


class ContentionPolicy(str, Enum):
    """并发争抢处理策略。"""

    ADJUDICATE = "ADJUDICATE"  # 服务自动裁定保留/换批（默认）
    REJECT = "REJECT"          # 只做容量校验，冲突直接报错，不改动任何回执


class VerdictKind(str, Enum):
    KEEP_ORIGINAL = "KEEP_ORIGINAL"          # 原回执保留，竞争方不能占用该批
    SWITCH_BATCH = "SWITCH_BATCH"            # 持有方可换批，原回执作废并签发新回执
    NO_FEASIBLE_RESOLUTION = "NO_FEASIBLE_RESOLUTION"  # 双方都无替代，需人工介入


class AllocationErrorCode(str, Enum):
    UNKNOWN_BATCH = "UNKNOWN_BATCH"
    ALLOCATION_UNIT_MISMATCH = "ALLOCATION_UNIT_MISMATCH"
    INVALID_ALLOCATION_QUANTITY = "INVALID_ALLOCATION_QUANTITY"
    INSUFFICIENT_STOCK = "INSUFFICIENT_STOCK"
    BATCH_CONTENTION = "BATCH_CONTENTION"
    TRANSFER_RECEIPT_NOT_FOUND = "TRANSFER_RECEIPT_NOT_FOUND"
    RECEIPT_SUPERSEDED = "RECEIPT_SUPERSEDED"
    PICK_ALREADY_STARTED = "PICK_ALREADY_STARTED"
    INVALID_RECEIPT_STATE = "INVALID_RECEIPT_STATE"
    ADJUDICATION_BLOCKED = "ADJUDICATION_BLOCKED"
    IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"


def quantize_qty(value: Decimal | str | int) -> Decimal:
    """统一按 0.001 刻度 ROUND_HALF_UP 量化，杜绝浮点漂移。"""
    if isinstance(value, Decimal):
        amount = value
    else:
        try:
            amount = Decimal(str(value).replace(",", ""))
        except InvalidOperation as exc:
            raise AllocationError(
                AllocationErrorCode.INVALID_ALLOCATION_QUANTITY,
                f"Cannot parse allocation quantity {value!r}",
            ) from exc
    if not amount.is_finite():
        raise AllocationError(
            AllocationErrorCode.INVALID_ALLOCATION_QUANTITY,
            f"Allocation quantity must be finite, got {value!r}",
        )
    if amount <= ZERO_QTY:
        raise AllocationError(
            AllocationErrorCode.INVALID_ALLOCATION_QUANTITY,
            f"Allocation quantity must be positive, got {value!r}",
        )
    return amount.quantize(QUANTUM, rounding=ROUND_HALF_UP)


def qty_to_text(value: Decimal) -> str:
    return f"{value.quantize(QUANTUM, rounding=ROUND_HALF_UP):.3f}"


def new_receipt_id() -> str:
    return f"TRF-{uuid.uuid4().hex[:12].upper()}"


def new_allocation_id() -> str:
    return f"ALC-{uuid.uuid4().hex[:12].upper()}"


def now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AllocationError(RuntimeError):
    """调拨占用域错误基类，携带稳定错误码与可序列化明细。"""

    error_code: AllocationErrorCode = AllocationErrorCode.INSUFFICIENT_STOCK
    http_status: int = 409

    def __init__(
        self,
        code: AllocationErrorCode | str,
        message: str,
        *,
        details: Mapping[str, object] | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        if isinstance(code, AllocationErrorCode):
            self.error_code = code
        else:
            try:
                self.error_code = AllocationErrorCode(code)
            except ValueError:
                self.error_code = AllocationErrorCode.ADJUDICATION_BLOCKED
        self.message = message
        self.details: dict[str, object] = dict(details or {})
        if http_status is not None:
            self.http_status = http_status

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": False,
            "error_code": self.error_code.value,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class StockCapacityExceeded(AllocationError):
    def __init__(
        self,
        *,
        batch_id: str,
        sku_id: str,
        available_qty: Decimal,
        occupied_qty: Decimal,
        incoming_qty: Decimal,
    ) -> None:
        free_qty = available_qty - occupied_qty
        super().__init__(
            AllocationErrorCode.INSUFFICIENT_STOCK,
            f"Batch {batch_id} capacity exceeded: available {qty_to_text(available_qty)} "
            f"- occupied {qty_to_text(occupied_qty)} = free {qty_to_text(free_qty)}, "
            f"incoming request {qty_to_text(incoming_qty)}",
            details={
                "batch_id": batch_id,
                "sku_id": sku_id,
                "available_qty": qty_to_text(available_qty),
                "occupied_qty": qty_to_text(occupied_qty),
                "free_qty": qty_to_text(free_qty),
                "incoming_qty": qty_to_text(incoming_qty),
            },
            http_status=409,
        )


class OrderAlreadyAllocatedError(AllocationError):
    """并发首写守卫命中：同一缺口单已有首版回执，调用方应回放当前回执。"""

    def __init__(self, *, order_id: str, demand_digest: str) -> None:
        super().__init__(
            AllocationErrorCode.IDEMPOTENT_REPLAY,
            f"Order {order_id} / digest {demand_digest} already has an allocation receipt",
            details={"order_id": order_id, "demand_digest": demand_digest},
            http_status=200,
        )


class ReceiptNotFoundError(AllocationError):
    def __init__(self, receipt_id: str) -> None:
        super().__init__(
            AllocationErrorCode.TRANSFER_RECEIPT_NOT_FOUND,
            f"Transfer receipt not found: {receipt_id}",
            details={"receipt_id": receipt_id},
            http_status=404,
        )


class ReceiptSupersededError(AllocationError):
    def __init__(self, *, receipt_id: str, current_receipt_id: str) -> None:
        super().__init__(
            AllocationErrorCode.RECEIPT_SUPERSEDED,
            f"Receipt {receipt_id} has been superseded by {current_receipt_id}; "
            "warehouse must pick against the current receipt",
            details={"receipt_id": receipt_id, "current_receipt_id": current_receipt_id},
            http_status=409,
        )
        self.current_receipt_id = current_receipt_id


class PickAlreadyStartedError(AllocationError):
    def __init__(self, *, receipt_id: str, status: str) -> None:
        super().__init__(
            AllocationErrorCode.PICK_ALREADY_STARTED,
            f"Receipt {receipt_id} is already {status}; batch and quantity are frozen "
            "and cannot be switched or transferred",
            details={"receipt_id": receipt_id, "status": status},
            http_status=409,
        )


@dataclass(frozen=True, slots=True)
class BatchStock:
    """批次实存快照（调拨占用的事实来源）。"""

    batch_id: str
    sku_id: str
    name: str
    unit: str
    available_qty: Decimal
    remaining_shelf_hours: int = 0
    storage_zone: str = ""

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "BatchStock":
        return cls(
            batch_id=str(payload["batch_id"]).strip(),
            sku_id=str(payload.get("sku_id", "")).strip(),
            name=str(payload.get("name", "")),
            unit=str(payload.get("unit") or payload.get("base_unit") or "").strip(),
            available_qty=Decimal(str(payload.get("available_qty", "0.000"))),
            remaining_shelf_hours=int(payload.get("remaining_shelf_hours", 0) or 0),
            storage_zone=str(payload.get("storage_zone", "")),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "sku_id": self.sku_id,
            "name": self.name,
            "unit": self.unit,
            "available_qty": qty_to_text(self.available_qty),
            "remaining_shelf_hours": self.remaining_shelf_hours,
            "storage_zone": self.storage_zone,
        }


@dataclass(frozen=True, slots=True)
class CandidateChoice:
    """一路/融合排序后的批次候选（分配器只消费排序结果，不重算召回）。"""

    batch_id: str
    sku_id: str = ""
    name: str = ""
    unit: str = ""
    rank: int = 0
    score: float = 0.0
    remaining_shelf_hours: int = 0
    storage_zone: str = ""
    eligible: bool = True
    blocked_reason: str = ""

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "CandidateChoice":
        return cls(
            batch_id=str(payload["batch_id"]).strip(),
            sku_id=str(payload.get("sku_id", "")),
            name=str(payload.get("name", "")),
            unit=str(payload.get("unit") or payload.get("base_unit") or "").strip(),
            rank=int(payload.get("rank", 0) or 0),
            score=float(payload.get("score", payload.get("final_score", 0.0)) or 0.0),
            remaining_shelf_hours=int(payload.get("remaining_shelf_hours", 0) or 0),
            storage_zone=str(payload.get("storage_zone", "")),
            eligible=bool(payload.get("eligible", True)),
            blocked_reason=str(payload.get("blocked_reason", "")),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "sku_id": self.sku_id,
            "name": self.name,
            "unit": self.unit,
            "rank": self.rank,
            "score": round(self.score, 6),
            "remaining_shelf_hours": self.remaining_shelf_hours,
            "storage_zone": self.storage_zone,
            "eligible": self.eligible,
            "blocked_reason": self.blocked_reason,
        }


@dataclass(frozen=True, slots=True)
class LineDemand:
    """一条缺口行的 canonical 需求量与排序候选。"""

    line_no: int
    query_text: str
    quantity: Decimal
    unit: str
    candidates: Tuple[CandidateChoice, ...] = ()

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "LineDemand":
        raw_candidates = payload.get("candidates") or payload.get("top_candidates") or ()
        candidates = tuple(
            CandidateChoice.from_mapping(item)
            for item in raw_candidates
            if isinstance(item, Mapping)
        )
        return cls(
            line_no=int(payload.get("line_no", 1)),
            query_text=str(payload.get("query_text", payload.get("normalized_query", ""))),
            quantity=quantize_qty(str(payload.get("quantity", "0"))),
            unit=str(payload.get("unit") or payload.get("canonical_unit") or "").strip(),
            candidates=candidates,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "line_no": self.line_no,
            "query_text": self.query_text,
            "quantity": qty_to_text(self.quantity),
            "unit": self.unit,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True, slots=True)
class AllocationRequest:
    """一次调拨清单签发请求（绑定缺口单与需求摘要）。"""

    order_id: str
    store_id: str
    lines: Tuple[LineDemand, ...]
    demand_digest: str = ""
    idempotency_key: str = ""
    source_dispatch_id: str = ""
    blacklist_revision: int = 0
    policy_hash: str = ""
    operator: str = "dispatcher"

    def __post_init__(self) -> None:
        if not self.order_id.strip():
            raise AllocationError(
                AllocationErrorCode.INVALID_ALLOCATION_QUANTITY,
                "order_id is required for allocation",
            )
        if not self.lines:
            raise AllocationError(
                AllocationErrorCode.INVALID_ALLOCATION_QUANTITY,
                f"Allocation request {self.order_id} must contain at least one line",
            )
        for line in self.lines:
            if not line.unit.strip():
                raise AllocationError(
                    AllocationErrorCode.ALLOCATION_UNIT_MISMATCH,
                    f"Line {line.line_no} of order {self.order_id} has no canonical unit",
                )
        if not self.demand_digest:
            object.__setattr__(self, "demand_digest", self.compute_demand_digest())

    def compute_demand_digest(self) -> str:
        canonical = {
            "order_id": self.order_id,
            "lines": [
                {
                    "line_no": line.line_no,
                    "qty": qty_to_text(line.quantity),
                    "unit": line.unit,
                    "candidates": [c.batch_id for c in line.candidates],
                }
                for line in sorted(self.lines, key=lambda item: item.line_no)
            ],
        }
        return sha256_text(canonical_json(canonical))[:32]

    def request_fingerprint(self) -> str:
        return sha256_text(canonical_json(self.to_dict()))

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "AllocationRequest":
        raw_lines = payload.get("lines") or ()
        lines = tuple(
            LineDemand.from_mapping(item)
            for item in raw_lines
            if isinstance(item, Mapping)
        )
        return cls(
            order_id=str(payload["order_id"]).strip(),
            store_id=str(payload.get("store_id", "")).strip(),
            lines=lines,
            demand_digest=str(payload.get("demand_digest", "")),
            idempotency_key=str(payload.get("idempotency_key", "")),
            source_dispatch_id=str(payload.get("source_dispatch_id", "")),
            blacklist_revision=int(payload.get("blacklist_revision", 0) or 0),
            policy_hash=str(payload.get("policy_hash", "")),
            operator=str(payload.get("operator", "dispatcher")),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "order_id": self.order_id,
            "store_id": self.store_id,
            "demand_digest": self.demand_digest,
            "idempotency_key": self.idempotency_key,
            "source_dispatch_id": self.source_dispatch_id,
            "blacklist_revision": self.blacklist_revision,
            "policy_hash": self.policy_hash,
            "operator": self.operator,
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass(frozen=True, slots=True)
class PickLine:
    """调拨清单上的一行：库房照此到指定批次拣指定数量。"""

    allocation_id: str
    receipt_id: str
    line_no: int
    pick_seq: int
    sku_id: str
    batch_id: str
    name: str
    unit: str
    qty: Decimal
    rank: int
    score: float
    remaining_shelf_hours: int
    storage_zone: str
    state: str = AllocationLineState.RESERVED.value

    @property
    def pick_instruction(self) -> str:
        return (
            f"到 {self.storage_zone or '指定温区'} 货位拣 {self.name} "
            f"批次 {self.batch_id}，数量 {qty_to_text(self.qty)} {self.unit}"
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "PickLine":
        return cls(
            allocation_id=str(payload["allocation_id"]),
            receipt_id=str(payload["receipt_id"]),
            line_no=int(payload["line_no"]),
            pick_seq=int(payload["pick_seq"]),
            sku_id=str(payload.get("sku_id", "")),
            batch_id=str(payload["batch_id"]),
            name=str(payload.get("name", "")),
            unit=str(payload.get("unit", "")),
            qty=Decimal(str(payload.get("qty", payload.get("quantity", "0.000")))),
            rank=int(payload.get("rank", 0) or 0),
            score=float(payload.get("score", 0.0) or 0.0),
            remaining_shelf_hours=int(payload.get("remaining_shelf_hours", 0) or 0),
            storage_zone=str(payload.get("storage_zone", "")),
            state=str(payload.get("state", AllocationLineState.RESERVED.value)),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "allocation_id": self.allocation_id,
            "receipt_id": self.receipt_id,
            "line_no": self.line_no,
            "pick_seq": self.pick_seq,
            "sku_id": self.sku_id,
            "batch_id": self.batch_id,
            "name": self.name,
            "storage_zone": self.storage_zone,
            "remaining_shelf_hours": self.remaining_shelf_hours,
            "quantity": qty_to_text(self.qty),
            "unit": self.unit,
            "rank": self.rank,
            "score": round(self.score, 6),
            "state": self.state,
            "pick_instruction": (
                f"到 {self.storage_zone or '指定温区'} 货位拣 {self.name} "
                f"批次 {self.batch_id}，数量 {qty_to_text(self.qty)} {self.unit}"
            ),
        }


@dataclass(frozen=True, slots=True)
class SwitchMove:
    line_no: int
    from_batch_id: str
    to_batch_id: str
    qty: Decimal

    def to_dict(self) -> dict[str, object]:
        return {
            "line_no": self.line_no,
            "from_batch_id": self.from_batch_id,
            "to_batch_id": self.to_batch_id,
            "quantity": qty_to_text(self.qty),
        }


@dataclass(frozen=True, slots=True)
class AlternativeConsideration:
    batch_id: str
    feasible: bool
    reason: str
    free_qty: Decimal = ZERO_QTY

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "feasible": self.feasible,
            "reason": self.reason,
            "free_qty": qty_to_text(self.free_qty),
        }


@dataclass(frozen=True, slots=True)
class AdjudicationDecision:
    """服务对“原回执保留还是换批”的裁定记录。"""

    verdict: str
    reason_code: str
    explanation: str
    contested_batch_id: str
    holder_receipt_id: str = ""
    holder_order_id: str = ""
    incoming_order_id: str = ""
    incoming_line_no: int = 0
    new_receipt_id: str = ""
    moves: Tuple[SwitchMove, ...] = ()
    alternatives: Tuple[AlternativeConsideration, ...] = ()
    decided_at: str = field(default_factory=now_iso)
    policy_version: str = "transfer-allocation-v1"

    def to_dict(self) -> dict[str, object]:
        return {
            "verdict": self.verdict,
            "reason_code": self.reason_code,
            "explanation": self.explanation,
            "policy_version": self.policy_version,
            "decided_at": self.decided_at,
            "contested_batch_id": self.contested_batch_id,
            "holder_receipt_id": self.holder_receipt_id,
            "holder_order_id": self.holder_order_id,
            "incoming_order_id": self.incoming_order_id,
            "incoming_line_no": self.incoming_line_no,
            "new_receipt_id": self.new_receipt_id,
            "moves": [move.to_dict() for move in self.moves],
            "alternatives_considered": [alt.to_dict() for alt in self.alternatives],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "AdjudicationDecision":
        return cls(
            verdict=str(payload.get("verdict", VerdictKind.KEEP_ORIGINAL.value)),
            reason_code=str(payload.get("reason_code", "")),
            explanation=str(payload.get("explanation", "")),
            contested_batch_id=str(payload.get("contested_batch_id", "")),
            holder_receipt_id=str(payload.get("holder_receipt_id", "")),
            holder_order_id=str(payload.get("holder_order_id", "")),
            incoming_order_id=str(payload.get("incoming_order_id", "")),
            incoming_line_no=int(payload.get("incoming_line_no", 0) or 0),
            new_receipt_id=str(payload.get("new_receipt_id", "")),
            moves=tuple(
                SwitchMove(
                    line_no=int(m["line_no"]),
                    from_batch_id=str(m["from_batch_id"]),
                    to_batch_id=str(m["to_batch_id"]),
                    qty=Decimal(str(m.get("quantity", "0"))),
                )
                for m in payload.get("moves", ())
                if isinstance(m, Mapping)
            ),
            alternatives=tuple(
                AlternativeConsideration(
                    batch_id=str(a["batch_id"]),
                    feasible=bool(a.get("feasible", False)),
                    reason=str(a.get("reason", "")),
                    free_qty=Decimal(str(a.get("free_qty", "0"))),
                )
                for a in payload.get("alternatives_considered", ())
                if isinstance(a, Mapping)
            ),
            decided_at=str(payload.get("decided_at", now_iso())),
            policy_version=str(payload.get("policy_version", "transfer-allocation-v1")),
        )


@dataclass(frozen=True, slots=True)
class TransferReceipt:
    """调拨清单 / 库房拣货回执（一个缺口单当前生效的版本）。"""

    receipt_id: str
    order_id: str
    store_id: str
    demand_digest: str
    receipt_version: int
    status: str
    created_at: str
    updated_at: str
    lines: Tuple[PickLine, ...]
    idempotency_key: str = ""
    source_dispatch_id: str = ""
    blacklist_revision: int = 0
    policy_hash: str = ""
    pick_started_at: str = ""
    picked_at: str = ""
    supersedes_receipt_id: str = ""
    superseded_by_receipt_id: str = ""
    adjudication: AdjudicationDecision | None = None

    @property
    def is_active(self) -> bool:
        return self.status in (
            ReceiptStatus.ISSUED.value,
            ReceiptStatus.PICKING.value,
            ReceiptStatus.PICKED.value,
        )

    def lines_on_batch(self, batch_id: str, *, states: Sequence[str] | None = None) -> Tuple[PickLine, ...]:
        allowed = tuple(states) if states is not None else ACTIVE_ALLOCATION_STATES
        return tuple(
            line
            for line in self.lines
            if line.batch_id == batch_id and line.state in allowed
        )

    def to_dict(self) -> dict[str, object]:
        qty_by_unit: dict[str, str] = {}
        for line in self.lines:
            current = Decimal(qty_by_unit.get(line.unit, "0.000")) if line.unit in qty_by_unit else ZERO_QTY
            qty_by_unit[line.unit] = qty_to_text(current + line.qty)
        return {
            "receipt_id": self.receipt_id,
            "order_id": self.order_id,
            "store_id": self.store_id,
            "demand_digest": self.demand_digest,
            "receipt_version": self.receipt_version,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "pick_started_at": self.pick_started_at,
            "picked_at": self.picked_at,
            "idempotency_key": self.idempotency_key,
            "source_dispatch_id": self.source_dispatch_id,
            "blacklist_revision": self.blacklist_revision,
            "policy_hash": self.policy_hash,
            "supersedes_receipt_id": self.supersedes_receipt_id,
            "superseded_by_receipt_id": self.superseded_by_receipt_id,
            "line_count": len(self.lines),
            "total_qty_by_unit": qty_by_unit,
            "pick_lines": [line.to_dict() for line in sorted(self.lines, key=lambda l: l.pick_seq)],
            "adjudication": self.adjudication.to_dict() if self.adjudication else None,
            "warehouse_document": self.warehouse_document_text(),
        }

    def warehouse_document_text(self) -> str:
        """生成库房纸质/PDA 拣货单的纯文本视图。"""
        lines = [
            f"调拨拣货单 {self.receipt_id}（v{self.receipt_version}）",
            f"缺口单 {self.order_id} / 门店 {self.store_id or '-'} / 状态 {self.status}",
            f"需求摘要 {self.demand_digest}",
        ]
        if self.superseded_by_receipt_id:
            lines.append(f"⚠ 本单已作废，现行回执：{self.superseded_by_receipt_id}，请勿照本单拣货")
        for line in sorted(self.lines, key=lambda item: item.pick_seq):
            lines.append(
                f"  {line.pick_seq:02d}. [行{line.line_no}] {line.pick_instruction}"
                f"（效期 {line.remaining_shelf_hours}h）"
            )
        return "\n".join(lines)

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "TransferReceipt":
        raw_lines = payload.get("pick_lines") or payload.get("lines") or ()
        lines = tuple(
            PickLine.from_dict(item)
            for item in raw_lines
            if isinstance(item, Mapping)
        )
        raw_adj = payload.get("adjudication")
        adjudication = AdjudicationDecision.from_dict(raw_adj) if isinstance(raw_adj, Mapping) else None
        return cls(
            receipt_id=str(payload["receipt_id"]),
            order_id=str(payload["order_id"]),
            store_id=str(payload.get("store_id", "")),
            demand_digest=str(payload.get("demand_digest", "")),
            receipt_version=int(payload.get("receipt_version", 1) or 1),
            status=str(payload.get("status", ReceiptStatus.ISSUED.value)),
            created_at=str(payload.get("created_at", now_iso())),
            updated_at=str(payload.get("updated_at", now_iso())),
            lines=lines,
            idempotency_key=str(payload.get("idempotency_key", "")),
            source_dispatch_id=str(payload.get("source_dispatch_id", "")),
            blacklist_revision=int(payload.get("blacklist_revision", 0) or 0),
            policy_hash=str(payload.get("policy_hash", "")),
            pick_started_at=str(payload.get("pick_started_at", "")),
            picked_at=str(payload.get("picked_at", "")),
            supersedes_receipt_id=str(payload.get("supersedes_receipt_id", "")),
            superseded_by_receipt_id=str(payload.get("superseded_by_receipt_id", "")),
            adjudication=adjudication,
        )


@dataclass(frozen=True, slots=True)
class AllocationOutcome:
    receipt: TransferReceipt
    replayed: bool = False
    adjudication: AdjudicationDecision | None = None
    contention_report: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": True,
            "replayed": self.replayed,
            "transfer_receipt": self.receipt.to_dict(),
        }
        if self.adjudication is not None:
            payload["adjudication"] = self.adjudication.to_dict()
        if self.contention_report:
            payload["contention"] = dict(self.contention_report)
        return payload


@dataclass(frozen=True, slots=True)
class OccupancyRow:
    batch_id: str
    sku_id: str
    unit: str
    available_qty: Decimal
    occupied_qty: Decimal
    active_receipt_ids: Tuple[str, ...]

    @property
    def free_qty(self) -> Decimal:
        return self.available_qty - self.occupied_qty

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "sku_id": self.sku_id,
            "unit": self.unit,
            "available_qty": qty_to_text(self.available_qty),
            "occupied_qty": qty_to_text(self.occupied_qty),
            "free_qty": qty_to_text(self.free_qty),
            "active_receipt_ids": list(self.active_receipt_ids),
        }
