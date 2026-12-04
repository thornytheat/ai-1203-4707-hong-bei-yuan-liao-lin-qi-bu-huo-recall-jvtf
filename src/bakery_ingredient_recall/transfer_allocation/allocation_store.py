"""M8 调拨台账 SQLite WAL 存储：占用强约束与回执状态机。

所有“读占用 -> 校验容量 -> 写回执/分配行”的关键路径都在
``BEGIN IMMEDIATE`` 写事务内完成，配合 SQLite 的写锁串行化，
保证多线程/多进程并发签发时 ``active 占用合计 + 本单数量 <= 批次实存``。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from .dto import (
    ACTIVE_ALLOCATION_STATES,
    ZERO_QTY,
    AdjudicationDecision,
    AllocationError,
    AllocationErrorCode,
    AllocationLineState,
    AllocationRequest,
    BatchStock,
    OccupancyRow,
    ReceiptNotFoundError,
    ReceiptStatus,
    TransferReceipt,
    canonical_json,
    now_iso,
    qty_to_text,
)


@dataclass(frozen=True, slots=True)
class HolderReservation:
    """某批次上一条活跃分配（用于争抢裁定）。"""

    receipt_id: str
    order_id: str
    receipt_status: str
    qty: Decimal
    created_at: str


class TransferAllocationStore:
    """调拨清单与批次占用台账（与召回台账共用同一个 SQLite 库文件）。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS transfer_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    demand_digest TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    receipt_version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    source_dispatch_id TEXT NOT NULL DEFAULT '',
                    blacklist_revision INTEGER NOT NULL DEFAULT 0,
                    policy_hash TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    pick_started_at TEXT NOT NULL DEFAULT '',
                    picked_at TEXT NOT NULL DEFAULT '',
                    supersedes_receipt_id TEXT NOT NULL DEFAULT '',
                    superseded_by_receipt_id TEXT NOT NULL DEFAULT '',
                    adjudication_json TEXT NOT NULL DEFAULT '{}',
                    payload_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_transfer_receipts_order
                    ON transfer_receipts(order_id, demand_digest, created_at DESC);

                CREATE UNIQUE INDEX IF NOT EXISTS ux_transfer_receipts_idem_key
                    ON transfer_receipts(idempotency_key) WHERE idempotency_key <> '';

                CREATE TABLE IF NOT EXISTS transfer_allocations (
                    allocation_id TEXT PRIMARY KEY,
                    receipt_id TEXT NOT NULL,
                    receipt_version INTEGER NOT NULL,
                    order_id TEXT NOT NULL,
                    demand_digest TEXT NOT NULL,
                    line_no INTEGER NOT NULL,
                    pick_seq INTEGER NOT NULL,
                    sku_id TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    qty_decimal TEXT NOT NULL,
                    rank INTEGER NOT NULL DEFAULT 0,
                    candidate_score REAL NOT NULL DEFAULT 0,
                    remaining_shelf_hours INTEGER NOT NULL DEFAULT 0,
                    storage_zone TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (receipt_id) REFERENCES transfer_receipts(receipt_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_transfer_alloc_batch_state
                    ON transfer_allocations(batch_id, state);
                CREATE INDEX IF NOT EXISTS idx_transfer_alloc_receipt
                    ON transfer_allocations(receipt_id);
                CREATE INDEX IF NOT EXISTS idx_transfer_alloc_order
                    ON transfer_allocations(order_id, demand_digest);

                CREATE TABLE IF NOT EXISTS transfer_order_pointer (
                    order_id TEXT NOT NULL,
                    demand_digest TEXT NOT NULL,
                    current_receipt_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (order_id, demand_digest)
                );

                CREATE TABLE IF NOT EXISTS transfer_order_guard (
                    order_id TEXT NOT NULL,
                    demand_digest TEXT NOT NULL,
                    first_receipt_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (order_id, demand_digest)
                );

                CREATE TABLE IF NOT EXISTS transfer_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    from_status TEXT NOT NULL DEFAULT '',
                    to_status TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_transfer_events_receipt
                    ON transfer_events(receipt_id, event_id);
                """
            )

    def journal_mode(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    # ------------------------------------------------------------------ 序列化

    @staticmethod
    def _envelope(receipt: TransferReceipt, request: AllocationRequest | None) -> str:
        doc = {
            "schema": "bakery-transfer-receipt-v1",
            "receipt": receipt.to_dict(),
            "request": request.to_dict() if request is not None else None,
        }
        return canonical_json(doc)

    @staticmethod
    def _receipt_from_payload(payload_json: str) -> TransferReceipt:
        doc = json.loads(payload_json)
        receipt_doc = doc.get("receipt") if isinstance(doc, dict) else None
        if not isinstance(receipt_doc, dict):
            # 兼容直接落 receipt dict 的情况
            return TransferReceipt.from_dict(doc)
        return TransferReceipt.from_dict(receipt_doc)

    @staticmethod
    def _request_from_payload(payload_json: str) -> AllocationRequest | None:
        doc = json.loads(payload_json)
        request_doc = doc.get("request") if isinstance(doc, dict) else None
        return AllocationRequest.from_mapping(request_doc) if isinstance(request_doc, dict) else None

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        *,
        receipt_id: str,
        order_id: str,
        event_type: str,
        from_status: str = "",
        to_status: str = "",
        detail: Mapping[str, object] | None = None,
        created_at: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO transfer_events
                (receipt_id, order_id, event_type, from_status, to_status, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt_id,
                order_id,
                event_type,
                from_status,
                to_status,
                json.dumps(dict(detail or {}), ensure_ascii=False, sort_keys=True),
                created_at or now_iso(),
            ),
        )

    def _insert_receipt_rows(
        self,
        conn: sqlite3.Connection,
        *,
        receipt: TransferReceipt,
        request: AllocationRequest,
    ) -> None:
        conn.execute(
            """
            INSERT INTO transfer_receipts (
                receipt_id, order_id, store_id, demand_digest, idempotency_key,
                receipt_version, status, source_dispatch_id, blacklist_revision,
                policy_hash, created_at, updated_at, pick_started_at, picked_at,
                supersedes_receipt_id, superseded_by_receipt_id,
                adjudication_json, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.receipt_id,
                receipt.order_id,
                receipt.store_id,
                receipt.demand_digest,
                receipt.idempotency_key,
                receipt.receipt_version,
                receipt.status,
                receipt.source_dispatch_id,
                receipt.blacklist_revision,
                receipt.policy_hash,
                receipt.created_at,
                receipt.updated_at,
                receipt.pick_started_at,
                receipt.picked_at,
                receipt.supersedes_receipt_id,
                receipt.superseded_by_receipt_id,
                json.dumps(
                    receipt.adjudication.to_dict() if receipt.adjudication else {},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                self._envelope(receipt, request),
            ),
        )
        for line in receipt.lines:
            conn.execute(
                """
                INSERT INTO transfer_allocations (
                    allocation_id, receipt_id, receipt_version, order_id, demand_digest,
                    line_no, pick_seq, sku_id, batch_id, unit, qty_decimal,
                    rank, candidate_score, remaining_shelf_hours, storage_zone,
                    state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    line.allocation_id,
                    receipt.receipt_id,
                    receipt.receipt_version,
                    receipt.order_id,
                    receipt.demand_digest,
                    line.line_no,
                    line.pick_seq,
                    line.sku_id,
                    line.batch_id,
                    line.unit,
                    qty_to_text(line.qty),
                    line.rank,
                    line.score,
                    line.remaining_shelf_hours,
                    line.storage_zone,
                    line.state,
                    receipt.created_at,
                    receipt.updated_at,
                ),
            )

    def _upsert_pointer(
        self,
        conn: sqlite3.Connection,
        *,
        order_id: str,
        demand_digest: str,
        receipt_id: str,
        updated_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO transfer_order_pointer (order_id, demand_digest, current_receipt_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(order_id, demand_digest) DO UPDATE SET
                current_receipt_id = excluded.current_receipt_id,
                updated_at = excluded.updated_at
            """,
            (order_id, demand_digest, receipt_id, updated_at),
        )

    # ------------------------------------------------------------------ 容量

    def active_occupancy_map(
        self, conn: sqlite3.Connection | None = None, batch_ids: Sequence[str] | None = None
    ) -> dict[str, Decimal]:
        """汇总 active 状态分配行的批次占用（Decimal 精确求和）。"""

        def _query(connection: sqlite3.Connection) -> dict[str, Decimal]:
            if batch_ids:
                if not batch_ids:
                    return {}
                placeholders = ",".join("?" for _ in batch_ids)
                rows = connection.execute(
                    f"""
                    SELECT batch_id, qty_decimal FROM transfer_allocations
                    WHERE state IN ({",".join("?" for _ in ACTIVE_ALLOCATION_STATES)})
                      AND batch_id IN ({placeholders})
                    """,
                    (*ACTIVE_ALLOCATION_STATES, *batch_ids),
                ).fetchall()
            else:
                rows = connection.execute(
                    f"""
                    SELECT batch_id, qty_decimal FROM transfer_allocations
                    WHERE state IN ({",".join("?" for _ in ACTIVE_ALLOCATION_STATES)})
                    """,
                    ACTIVE_ALLOCATION_STATES,
                ).fetchall()
            totals: dict[str, Decimal] = {}
            for row in rows:
                bid = str(row["batch_id"])
                totals[bid] = totals.get(bid, ZERO_QTY) + Decimal(str(row["qty_decimal"]))
            return totals

        if conn is not None:
            return _query(conn)
        with self._connect() as connection:
            return _query(connection)

    def _assert_capacity(
        self,
        conn: sqlite3.Connection,
        lines: Sequence[object],
        stock: Mapping[str, BatchStock],
    ) -> None:
        incoming_by_batch: dict[str, Decimal] = {}
        for line in lines:
            bid = line.batch_id
            stock_item = stock.get(bid)
            if stock_item is None:
                raise AllocationError(
                    AllocationErrorCode.UNKNOWN_BATCH,
                    f"Batch {bid} is not present in the current stock catalog",
                    details={"batch_id": bid},
                    http_status=400,
                )
            if stock_item.unit and line.unit and stock_item.unit != line.unit:
                raise AllocationError(
                    AllocationErrorCode.ALLOCATION_UNIT_MISMATCH,
                    f"Unit mismatch for batch {bid}: demand {line.unit} vs stock {stock_item.unit}",
                    details={
                        "batch_id": bid,
                        "demand_unit": line.unit,
                        "stock_unit": stock_item.unit,
                    },
                    http_status=400,
                )
            incoming_by_batch[bid] = incoming_by_batch.get(bid, ZERO_QTY) + line.qty

        occupied = self.active_occupancy_map(conn, batch_ids=tuple(incoming_by_batch))
        for bid, incoming_qty in incoming_by_batch.items():
            stock_item = stock[bid]
            occupied_qty = occupied.get(bid, ZERO_QTY)
            if occupied_qty + incoming_qty > stock_item.available_qty:
                from .dto import StockCapacityExceeded

                raise StockCapacityExceeded(
                    batch_id=bid,
                    sku_id=stock_item.sku_id,
                    available_qty=stock_item.available_qty,
                    occupied_qty=occupied_qty,
                    incoming_qty=incoming_qty,
                )

    # ------------------------------------------------------------------ 签发

    def create_receipt(
        self,
        *,
        receipt: TransferReceipt,
        request: AllocationRequest,
        stock: Mapping[str, BatchStock],
    ) -> TransferReceipt:
        """原子签发首版回执并占用批次；幂等守卫拦截同缺口单并发首写。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = now_iso()

            # 1) 同 (order_id, demand_digest) 首写守卫：超时重试/并发重试不重复占货。
            try:
                conn.execute(
                    """
                    INSERT INTO transfer_order_guard
                        (order_id, demand_digest, first_receipt_id, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (receipt.order_id, receipt.demand_digest, receipt.receipt_id, now),
                )
            except sqlite3.IntegrityError as exc:
                pointer_row = conn.execute(
                    """
                    SELECT p.current_receipt_id AS current_id, r.status AS status
                    FROM transfer_order_pointer p
                    LEFT JOIN transfer_receipts r ON r.receipt_id = p.current_receipt_id
                    WHERE p.order_id = ? AND p.demand_digest = ?
                    """,
                    (receipt.order_id, receipt.demand_digest),
                ).fetchone()
                current_id = str(pointer_row["current_id"]) if pointer_row and pointer_row["current_id"] else ""
                current_status = str(pointer_row["status"]) if pointer_row and pointer_row["status"] else ""
                if current_id and current_status != ReceiptStatus.CANCELLED.value:
                    from .dto import OrderAlreadyAllocatedError

                    raise OrderAlreadyAllocatedError(
                        order_id=receipt.order_id,
                        demand_digest=receipt.demand_digest,
                    ) from exc
                # 旧回执已取消：允许为同一缺口单重新签发，守卫行保留首次记录。

            # 2) 客户端幂等键唯一约束的事务内预检。
            if request.idempotency_key:
                key_row = conn.execute(
                    "SELECT receipt_id, order_id, demand_digest FROM transfer_receipts WHERE idempotency_key = ?",
                    (request.idempotency_key,),
                ).fetchone()
                if key_row is not None:
                    from .dto import OrderAlreadyAllocatedError

                    raise OrderAlreadyAllocatedError(
                        order_id=str(key_row["order_id"]),
                        demand_digest=str(key_row["demand_digest"]),
                    )

            # 3) 容量强校验（与写入同一事务）。
            self._assert_capacity(conn, receipt.lines, stock)

            # 4) 落回执、分配行与当前指针。
            self._insert_receipt_rows(conn, receipt=receipt, request=request)
            self._upsert_pointer(
                conn,
                order_id=receipt.order_id,
                demand_digest=receipt.demand_digest,
                receipt_id=receipt.receipt_id,
                updated_at=receipt.updated_at,
            )
            self._insert_event(
                conn,
                receipt_id=receipt.receipt_id,
                order_id=receipt.order_id,
                event_type="TRANSFER_ISSUED",
                to_status=ReceiptStatus.ISSUED.value,
                detail={
                    "line_count": len(receipt.lines),
                    "source_dispatch_id": receipt.source_dispatch_id,
                    "blacklist_revision": receipt.blacklist_revision,
                    "idempotency_key": receipt.idempotency_key,
                },
                created_at=receipt.created_at,
            )
        return receipt

    # ------------------------------------------------------------------ 状态机

    def start_picking(
        self, receipt_id: str, *, operator: str = "warehouse_picker"
    ) -> tuple[TransferReceipt, bool]:
        """ISSUED -> PICKING；一旦进入拣货，批次与数量冻结。重复调用幂等。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                raise ReceiptNotFoundError(receipt_id)
            receipt = self._receipt_from_payload(str(row["payload_json"]))
            request = self._request_from_payload(str(row["payload_json"]))

            if receipt.status == ReceiptStatus.SUPERSEDED.value:
                from .dto import ReceiptSupersededError

                raise ReceiptSupersededError(
                    receipt_id=receipt.receipt_id,
                    current_receipt_id=receipt.superseded_by_receipt_id or "",
                )
            if receipt.status == ReceiptStatus.CANCELLED.value:
                raise AllocationError(
                    AllocationErrorCode.INVALID_RECEIPT_STATE,
                    f"Receipt {receipt_id} is cancelled and cannot start picking",
                    details={"receipt_id": receipt_id, "status": receipt.status},
                    http_status=409,
                )
            if receipt.status in (ReceiptStatus.PICKING.value, ReceiptStatus.PICKED.value):
                return receipt, False

            now = now_iso()
            updated = _replace_receipt(
                receipt,
                status=ReceiptStatus.PICKING.value,
                pick_started_at=receipt.pick_started_at or now,
                updated_at=now,
                lines=_lines_with_state(receipt.lines, AllocationLineState.PICK_LOCKED.value),
            )
            conn.execute(
                "UPDATE transfer_receipts SET status = ?, pick_started_at = ?, updated_at = ?, payload_json = ? WHERE receipt_id = ?",
                (
                    updated.status,
                    updated.pick_started_at,
                    updated.updated_at,
                    self._envelope(updated, request),
                    receipt_id,
                ),
            )
            conn.execute(
                "UPDATE transfer_allocations SET state = ?, updated_at = ? "
                "WHERE receipt_id = ? AND state = ?",
                (AllocationLineState.PICK_LOCKED.value, now, receipt_id, "RESERVED"),
            )
            self._insert_event(
                conn,
                receipt_id=receipt_id,
                order_id=receipt.order_id,
                event_type="PICK_STARTED",
                from_status=ReceiptStatus.ISSUED.value,
                to_status=ReceiptStatus.PICKING.value,
                detail={"operator": operator},
                created_at=now,
            )
        return updated, True

    def confirm_picked(
        self, receipt_id: str, *, operator: str = "warehouse_picker"
    ) -> tuple[TransferReceipt, bool]:
        """PICKING -> PICKED；对已 PICKED 的回执重复确认幂等。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                raise ReceiptNotFoundError(receipt_id)
            receipt = self._receipt_from_payload(str(row["payload_json"]))
            request = self._request_from_payload(str(row["payload_json"]))

            if receipt.status == ReceiptStatus.SUPERSEDED.value:
                from .dto import ReceiptSupersededError

                raise ReceiptSupersededError(
                    receipt_id=receipt.receipt_id,
                    current_receipt_id=receipt.superseded_by_receipt_id or "",
                )
            if receipt.status == ReceiptStatus.PICKED.value:
                return receipt, False
            if receipt.status != ReceiptStatus.PICKING.value:
                raise AllocationError(
                    AllocationErrorCode.INVALID_RECEIPT_STATE,
                    f"Receipt {receipt_id} is {receipt.status}; start picking before confirm",
                    details={"receipt_id": receipt_id, "status": receipt.status},
                    http_status=409,
                )

            now = now_iso()
            updated = _replace_receipt(
                receipt,
                status=ReceiptStatus.PICKED.value,
                picked_at=receipt.picked_at or now,
                updated_at=now,
                lines=_lines_with_state(receipt.lines, "PICKED"),
            )
            conn.execute(
                "UPDATE transfer_receipts SET status = ?, picked_at = ?, updated_at = ?, payload_json = ? WHERE receipt_id = ?",
                (
                    updated.status,
                    updated.picked_at,
                    updated.updated_at,
                    self._envelope(updated, request),
                    receipt_id,
                ),
            )
            conn.execute(
                "UPDATE transfer_allocations SET state = ?, updated_at = ? "
                "WHERE receipt_id = ? AND state = ?",
                ("PICKED", now, receipt_id, "PICK_LOCKED"),
            )
            self._insert_event(
                conn,
                receipt_id=receipt_id,
                order_id=receipt.order_id,
                event_type="PICK_CONFIRMED",
                from_status=ReceiptStatus.PICKING.value,
                to_status=ReceiptStatus.PICKED.value,
                detail={"operator": operator, "line_count": len(receipt.lines)},
                created_at=now,
            )
        return updated, True

    def cancel_receipt(
        self, receipt_id: str, *, operator: str = "dispatcher", reason: str = "manual_cancel"
    ) -> TransferReceipt:
        """仅 ISSUED 回执可取消；取消后释放全部占用。已开始拣货的回执冻结不可取消。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                raise ReceiptNotFoundError(receipt_id)
            receipt = self._receipt_from_payload(str(row["payload_json"]))
            request = self._request_from_payload(str(row["payload_json"]))

            if receipt.status in (ReceiptStatus.PICKING.value, ReceiptStatus.PICKED.value):
                from .dto import PickAlreadyStartedError

                raise PickAlreadyStartedError(receipt_id=receipt_id, status=receipt.status)
            if receipt.status == ReceiptStatus.SUPERSEDED.value:
                raise AllocationError(
                    AllocationErrorCode.RECEIPT_SUPERSEDED,
                    f"Receipt {receipt_id} is already superseded",
                    details={"receipt_id": receipt_id},
                    http_status=409,
                )
            if receipt.status == ReceiptStatus.CANCELLED.value:
                return receipt

            now = now_iso()
            updated = _replace_receipt(
                receipt,
                status=ReceiptStatus.CANCELLED.value,
                updated_at=now,
                lines=_lines_with_state(receipt.lines, "RELEASED"),
            )
            conn.execute(
                "UPDATE transfer_receipts SET status = ?, updated_at = ?, payload_json = ? WHERE receipt_id = ?",
                (updated.status, updated.updated_at, self._envelope(updated, request), receipt_id),
            )
            conn.execute(
                "UPDATE transfer_allocations SET state = ?, updated_at = ? WHERE receipt_id = ? AND state IN (?, ?)",
                ("RELEASED", now, receipt_id, "RESERVED", "PICK_LOCKED"),
            )
            conn.execute(
                "DELETE FROM transfer_order_pointer WHERE order_id = ? AND demand_digest = ? AND current_receipt_id = ?",
                (receipt.order_id, receipt.demand_digest, receipt_id),
            )
            self._insert_event(
                conn,
                receipt_id=receipt_id,
                order_id=receipt.order_id,
                event_type="RECEIPT_CANCELLED",
                from_status=ReceiptStatus.ISSUED.value,
                to_status=ReceiptStatus.CANCELLED.value,
                detail={"operator": operator, "reason": reason},
                created_at=now,
            )
        return updated

    def supersede_and_reissue(
        self,
        *,
        old_receipt_id: str,
        new_receipt: TransferReceipt,
        new_request: AllocationRequest,
        verdict: AdjudicationDecision,
        stock: Mapping[str, BatchStock],
    ) -> TransferReceipt:
        """换批裁定的原子切刀：旧回执作废+旧占用释放，新回执签发+新占用落账。

        整个过程在单个 ``BEGIN IMMEDIATE`` 事务内完成：先把旧分配行置为
        ``SUPERSEDED``（占用随即从 active 汇总中排除），再对新清单做容量校验，
        因此不会出现“旧回执仍有效且新回执也占货”的双占窗口。
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE receipt_id = ?",
                (old_receipt_id,),
            ).fetchone()
            if row is None:
                raise ReceiptNotFoundError(old_receipt_id)
            old_receipt = self._receipt_from_payload(str(row["payload_json"]))
            old_request = self._request_from_payload(str(row["payload_json"]))

            if old_receipt.status in (ReceiptStatus.PICKING.value, ReceiptStatus.PICKED.value):
                from .dto import PickAlreadyStartedError

                raise PickAlreadyStartedError(
                    receipt_id=old_receipt_id, status=old_receipt.status
                )
            if old_receipt.status == ReceiptStatus.SUPERSEDED.value:
                raise AllocationError(
                    AllocationErrorCode.RECEIPT_SUPERSEDED,
                    f"Receipt {old_receipt_id} was already superseded by "
                    f"{old_receipt.superseded_by_receipt_id}",
                    details={
                        "receipt_id": old_receipt_id,
                        "current_receipt_id": old_receipt.superseded_by_receipt_id,
                    },
                    http_status=409,
                )
            if old_receipt.status == ReceiptStatus.CANCELLED.value:
                raise AllocationError(
                    AllocationErrorCode.INVALID_RECEIPT_STATE,
                    f"Receipt {old_receipt_id} is cancelled and cannot be switched",
                    details={"receipt_id": old_receipt_id},
                    http_status=409,
                )

            now = now_iso()

            # 1) 旧回执作废、旧行释放占用。
            conn.execute(
                "UPDATE transfer_allocations SET state = ?, updated_at = ? WHERE receipt_id = ?",
                ("SUPERSEDED", now, old_receipt_id),
            )
            old_updated = _replace_receipt(
                old_receipt,
                status=ReceiptStatus.SUPERSEDED.value,
                superseded_by_receipt_id=new_receipt.receipt_id,
                updated_at=now,
                adjudication=verdict,
                lines=_lines_with_state(old_receipt.lines, "SUPERSEDED"),
            )
            conn.execute(
                "UPDATE transfer_receipts SET status = ?, superseded_by_receipt_id = ?, "
                "updated_at = ?, adjudication_json = ?, payload_json = ? WHERE receipt_id = ?",
                (
                    old_updated.status,
                    new_receipt.receipt_id,
                    now,
                    json.dumps(verdict.to_dict(), ensure_ascii=False, sort_keys=True),
                    self._envelope(old_updated, old_request),
                    old_receipt_id,
                ),
            )
            self._insert_event(
                conn,
                receipt_id=old_receipt_id,
                order_id=old_receipt.order_id,
                event_type="RECEIPT_SUPERSEDED",
                from_status=ReceiptStatus.ISSUED.value,
                to_status=ReceiptStatus.SUPERSEDED.value,
                detail=verdict.to_dict(),
                created_at=now,
            )

            # 2) 新清单容量校验（旧占用已在本事务内释放）。
            self._assert_capacity(conn, new_receipt.lines, stock)

            # 3) 新回执与新分配行落账，指针切到新版本。
            self._insert_receipt_rows(conn, receipt=new_receipt, request=new_request)
            self._upsert_pointer(
                conn,
                order_id=new_receipt.order_id,
                demand_digest=new_receipt.demand_digest,
                receipt_id=new_receipt.receipt_id,
                updated_at=new_receipt.updated_at,
            )
            self._insert_event(
                conn,
                receipt_id=new_receipt.receipt_id,
                order_id=new_receipt.order_id,
                event_type="TRANSFER_ISSUED",
                to_status=ReceiptStatus.ISSUED.value,
                detail={
                    "version": new_receipt.receipt_version,
                    "supersedes": new_receipt.supersedes_receipt_id,
                    "line_count": len(new_receipt.lines),
                },
                created_at=new_receipt.created_at,
            )
            self._insert_event(
                conn,
                receipt_id=new_receipt.receipt_id,
                order_id=new_receipt.order_id,
                event_type="ADJUDICATION_SWITCH",
                to_status=ReceiptStatus.ISSUED.value,
                detail=verdict.to_dict(),
                created_at=now,
            )
        return new_receipt

    # ------------------------------------------------------------------ 查询

    def get_receipt(self, receipt_id: str) -> TransferReceipt | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                return None
            return self._receipt_from_payload(str(row["payload_json"]))

    def get_request(self, receipt_id: str) -> AllocationRequest | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                return None
            return self._request_from_payload(str(row["payload_json"]))

    def get_document(self, receipt_id: str) -> dict[str, object] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(str(row["payload_json"]))

    def find_current(self, order_id: str, demand_digest: str) -> TransferReceipt | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT r.payload_json AS payload_json
                FROM transfer_order_pointer p
                JOIN transfer_receipts r ON r.receipt_id = p.current_receipt_id
                WHERE p.order_id = ? AND p.demand_digest = ?
                """,
                (order_id, demand_digest),
            ).fetchone()
            if row is None:
                return None
            return self._receipt_from_payload(str(row["payload_json"]))

    def find_by_idempotency_key(self, idempotency_key: str) -> TransferReceipt | None:
        if not idempotency_key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM transfer_receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            return self._receipt_from_payload(str(row["payload_json"]))

    def list_receipts(
        self, *, limit: int = 20, order_id: str = ""
    ) -> list[TransferReceipt]:
        limit = max(1, min(int(limit), 200))
        with self._connect() as conn:
            if order_id:
                rows = conn.execute(
                    """
                    SELECT payload_json FROM transfer_receipts
                    WHERE order_id = ?
                    ORDER BY created_at DESC, receipt_id DESC LIMIT ?
                    """,
                    (order_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT payload_json FROM transfer_receipts
                    ORDER BY created_at DESC, receipt_id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._receipt_from_payload(str(row["payload_json"])) for row in rows]

    def holders_on_batch(self, batch_id: str) -> list[HolderReservation]:
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT a.receipt_id AS receipt_id, a.order_id AS order_id,
                       a.qty_decimal AS qty_decimal, r.status AS status,
                       r.created_at AS created_at
                FROM transfer_allocations a
                JOIN transfer_receipts r ON r.receipt_id = a.receipt_id
                WHERE a.batch_id = ?
                  AND a.state IN ({",".join("?" for _ in ACTIVE_ALLOCATION_STATES)})
                ORDER BY r.created_at ASC, a.allocation_id ASC
                """,
                (batch_id, *ACTIVE_ALLOCATION_STATES),
            ).fetchall()
            return [
                HolderReservation(
                    receipt_id=str(row["receipt_id"]),
                    order_id=str(row["order_id"]),
                    receipt_status=str(row["status"]),
                    qty=Decimal(str(row["qty_decimal"])),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            ]

    def occupancy_rows(self, stock: Mapping[str, BatchStock]) -> list[OccupancyRow]:
        occupied = self.active_occupancy_map()
        receipt_ids_by_batch: dict[str, list[str]] = {}
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT batch_id, receipt_id FROM transfer_allocations
                WHERE state IN ({",".join("?" for _ in ACTIVE_ALLOCATION_STATES)})
                ORDER BY receipt_id ASC
                """,
                ACTIVE_ALLOCATION_STATES,
            ).fetchall()
            for row in rows:
                receipt_ids_by_batch.setdefault(str(row["batch_id"]), []).append(
                    str(row["receipt_id"])
                )

        batch_ids = tuple(sorted(set(stock.keys()) | set(occupied.keys())))
        result: list[OccupancyRow] = []
        for bid in batch_ids:
            stock_item = stock.get(bid)
            available = stock_item.available_qty if stock_item is not None else ZERO_QTY
            unit = stock_item.unit if stock_item is not None else ""
            sku = stock_item.sku_id if stock_item is not None else ""
            result.append(
                OccupancyRow(
                    batch_id=bid,
                    sku_id=sku,
                    unit=unit,
                    available_qty=available,
                    occupied_qty=occupied.get(bid, ZERO_QTY),
                    active_receipt_ids=tuple(receipt_ids_by_batch.get(bid, [])),
                )
            )
        return result

    def list_events(self, receipt_id: str) -> list[dict[str, object]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_type, from_status, to_status, detail_json, created_at
                FROM transfer_events WHERE receipt_id = ? ORDER BY event_id ASC
                """,
                (receipt_id,),
            ).fetchall()
            events: list[dict[str, object]] = []
            for row in rows:
                events.append(
                    {
                        "event_type": str(row["event_type"]),
                        "from_status": str(row["from_status"]),
                        "to_status": str(row["to_status"]),
                        "detail": json.loads(str(row["detail_json"])),
                        "created_at": str(row["created_at"]),
                    }
                )
            return events

    def counts(self) -> dict[str, int]:
        with self._connect() as conn:
            receipts = int(conn.execute("SELECT COUNT(*) FROM transfer_receipts").fetchone()[0])
            allocations = int(conn.execute("SELECT COUNT(*) FROM transfer_allocations").fetchone()[0])
            events = int(conn.execute("SELECT COUNT(*) FROM transfer_events").fetchone()[0])
            return {"receipts": receipts, "allocations": allocations, "events": events}


def _replace_receipt(receipt: TransferReceipt, **changes: object) -> TransferReceipt:
    import dataclasses

    return dataclasses.replace(receipt, **changes)  # type: ignore[arg-type]


def _lines_with_state(lines: Sequence[PickLine], state: str) -> tuple[PickLine, ...]:
    import dataclasses

    return tuple(dataclasses.replace(line, state=state) for line in lines)
