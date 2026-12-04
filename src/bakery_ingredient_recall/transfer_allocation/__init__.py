"""M8 调拨清单与批次占用裁定子包。

公开入口：

* ``TransferAllocationStore``：SQLite WAL 占用台账与回执状态机；
* ``TransferAllocationService``：排序结果 -> 调拨清单规划 + 并发裁定；
* ``AllocationRequest`` / ``LineDemand`` / ``CandidateChoice``：请求契约；
* ``TransferReceipt`` / ``PickLine`` / ``AdjudicationDecision``：回执契约；
* ``AllocationError`` 与错误码：统一错误契约。
"""

from .allocation_service import (
    POLICY_VERSION,
    AllocationPolicy,
    TransferAllocationService,
    REASON_HOLDER_NO_ALTERNATIVE,
    REASON_HOLDER_PICK_LOCKED,
    REASON_INCOMING_HAS_ALTERNATIVE,
    REASON_MANUAL_SWITCH,
    REASON_SUBSTITUTABLE_SWITCH,
)
from .allocation_store import HolderReservation, TransferAllocationStore
from .dto import (
    ACTIVE_ALLOCATION_STATES,
    AdjudicationDecision,
    AllocationError,
    AllocationErrorCode,
    AllocationOutcome,
    AllocationRequest,
    BatchStock,
    CandidateChoice,
    ContentionPolicy,
    LineDemand,
    OccupancyRow,
    OrderAlreadyAllocatedError,
    PickAlreadyStartedError,
    PickLine,
    ReceiptNotFoundError,
    ReceiptStatus,
    ReceiptSupersededError,
    SwitchMove,
    TransferReceipt,
    VerdictKind,
)

__all__ = [
    "ACTIVE_ALLOCATION_STATES",
    "AdjudicationDecision",
    "AllocationError",
    "AllocationErrorCode",
    "AllocationOutcome",
    "AllocationPolicy",
    "AllocationRequest",
    "BatchStock",
    "CandidateChoice",
    "ContentionPolicy",
    "HolderReservation",
    "LineDemand",
    "OccupancyRow",
    "OrderAlreadyAllocatedError",
    "PickAlreadyStartedError",
    "PickLine",
    "POLICY_VERSION",
    "ReceiptNotFoundError",
    "ReceiptStatus",
    "ReceiptSupersededError",
    "REASON_HOLDER_NO_ALTERNATIVE",
    "REASON_HOLDER_PICK_LOCKED",
    "REASON_INCOMING_HAS_ALTERNATIVE",
    "REASON_MANUAL_SWITCH",
    "REASON_SUBSTITUTABLE_SWITCH",
    "SwitchMove",
    "TransferAllocationService",
    "TransferAllocationStore",
    "TransferReceipt",
    "VerdictKind",
]
