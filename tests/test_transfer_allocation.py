"""M8 transfer_allocation 测试：

覆盖：排序结果 -> 库房拣货清单、批次占用不超实存、并发抢批串行化、
缺口单重试幂等不重复占货、拣货开始后批次数量冻结、
回执保留/换批裁定（含“可替代单让出唯一临期货源”的完整叙事）、
旧回执作废后库房拒拣、以及编排/HTTP/CLI 集成。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path

from bakery_ingredient_recall.commands import main as cli_main
from bakery_ingredient_recall.orchestrator import BakeryRecallOrchestrator, ServicePaths
from bakery_ingredient_recall.transfer_allocation import (
    AllocationError,
    AllocationRequest,
    BatchStock,
    ContentionPolicy,
    ReceiptStatus,
    ReceiptSupersededError,
    TransferAllocationService,
    TransferAllocationStore,
    VerdictKind,
)
from bakery_ingredient_recall.web_api import BakeryApiApplication

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "sample_data"
CFG_DIR = PROJECT_ROOT / "configs"
SCENARIO_PATH = DATA_DIR / "allocation_contention_scenario.json"

ZERO = Decimal("0.000")


def stock(batch_id: str, qty: str, sku: str = "SKU-X", unit: str = "g", hours: int = 48) -> BatchStock:
    return BatchStock(
        batch_id=batch_id,
        sku_id=sku,
        name=f"批次{batch_id}",
        unit=unit,
        available_qty=Decimal(qty),
        remaining_shelf_hours=hours,
        storage_zone="CHILLED_2_6C",
    )


def make_service(tmpdir: str, stock_map: dict[str, BatchStock], *, policy=None):
    store = TransferAllocationStore(Path(tmpdir) / "transfer.db")
    service = TransferAllocationService(store, stock_map, policy=policy)
    return store, service


def simple_request(
    order_id: str = "ORD-1",
    *,
    digest: str | None = None,
    qty: str = "100",
    unit: str = "g",
    batch_id: str = "LOT-X",
    candidates: list[dict] | None = None,
    idempotency_key: str = "",
) -> AllocationRequest:
    cand = candidates if candidates is not None else [{"batch_id": batch_id, "rank": 1, "unit": unit}]
    return AllocationRequest.from_mapping(
        {
            "order_id": order_id,
            "store_id": "STORE-TEST",
            "demand_digest": digest or f"digest-{order_id}",
            "idempotency_key": idempotency_key,
            "lines": [
                {
                    "line_no": 1,
                    "query_text": "测试原料",
                    "quantity": qty,
                    "unit": unit,
                    "candidates": cand,
                }
            ],
        }
    )


def load_scenario() -> dict:
    return json.loads(SCENARIO_PATH.read_text(encoding="utf-8"))


def scenario_stock(doc: dict) -> dict[str, BatchStock]:
    return {item["batch_id"]: BatchStock.from_mapping(item) for item in doc["stock_batches"]}


class TestTransferListPlanning(unittest.TestCase):
    def test_wal_mode_and_pick_list_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, svc = make_service(tmp, {"LOT-X": stock("LOT-X", "500")})
            self.assertEqual(store.journal_mode(), "wal")
            out = svc.allocate(simple_request(qty="12.500"))
            receipt = out.receipt
            self.assertEqual(receipt.status, ReceiptStatus.ISSUED.value)
            self.assertEqual(len(receipt.lines), 1)
            line = receipt.lines[0]
            self.assertEqual(line.batch_id, "LOT-X")
            self.assertEqual(line.qty, Decimal("12.500"))
            self.assertEqual(line.pick_seq, 1)
            doc = receipt.to_dict()
            self.assertIn("调拨拣货单", doc["warehouse_document"])
            self.assertIn("LOT-X", doc["warehouse_document"])
            self.assertEqual(doc["total_qty_by_unit"]["g"], "12.500")
            self.assertTrue(doc["pick_lines"][0]["pick_instruction"])

    def test_split_across_batches_follows_rank_and_decimal_precision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {
                "LOT-RANK1": stock("LOT-RANK1", "400.000", hours=30),
                "LOT-RANK2": stock("LOT-RANK2", "1000.000", hours=72),
            }
            _store, svc = make_service(tmp, stock_map)
            req = simple_request(
                qty="1000.000",
                candidates=[
                    {"batch_id": "LOT-RANK1", "rank": 1, "unit": "g", "remaining_shelf_hours": 30},
                    {"batch_id": "LOT-RANK2", "rank": 2, "unit": "g", "remaining_shelf_hours": 72},
                ],
            )
            receipt = svc.allocate(req).receipt
            by_batch = {line.batch_id: line.qty for line in receipt.lines}
            self.assertEqual(by_batch["LOT-RANK1"], Decimal("400.000"))
            self.assertEqual(by_batch["LOT-RANK2"], Decimal("600.000"))
            # FEFO 拣货序：临期批在前。
            self.assertEqual(
                [line.batch_id for line in sorted(receipt.lines, key=lambda l: l.pick_seq)],
                ["LOT-RANK1", "LOT-RANK2"],
            )
            self.assertEqual(
                sum((line.qty for line in receipt.lines), ZERO), Decimal("1000.000")
            )

    def test_unknown_batch_and_unit_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, svc = make_service(tmp, {"LOT-X": stock("LOT-X", "1000", unit="g")})
            req_unknown = simple_request(batch_id="LOT-GHOST", candidates=[{"batch_id": "LOT-GHOST", "rank": 1, "unit": "g"}])
            with self.assertRaises(AllocationError) as ctx:
                svc.allocate(req_unknown)
            self.assertEqual(ctx.exception.error_code.value, "UNKNOWN_BATCH")

            req_unit = simple_request(
                qty="100", unit="mL",
                candidates=[{"batch_id": "LOT-X", "rank": 1, "unit": "mL"}],
            )
            with self.assertRaises(AllocationError) as ctx2:
                svc.allocate(req_unit)
            self.assertEqual(ctx2.exception.error_code.value, "ALLOCATION_UNIT_MISMATCH")

    def test_multi_line_same_batch_accumulates_within_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "2000")}
            store, svc = make_service(tmp, stock_map)
            req = AllocationRequest.from_mapping(
                {
                    "order_id": "ORD-MULTI-OK",
                    "store_id": "S",
                    "demand_digest": "d-multi-ok",
                    "lines": [
                        {"line_no": 1, "quantity": "1200", "unit": "g",
                         "candidates": [{"batch_id": "LOT-X", "rank": 1, "unit": "g"}]},
                        {"line_no": 2, "quantity": "800", "unit": "g",
                         "candidates": [{"batch_id": "LOT-X", "rank": 1, "unit": "g"}]},
                    ],
                }
            )
            receipt = svc.allocate(req).receipt
            self.assertEqual(
                sum((line.qty for line in receipt.lines), ZERO), Decimal("2000.000")
            )
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("2000.000"))

            # 两行合计超过实存时给出干净的冲突错误，而不是重试死循环。
            stock_map_tight = {"LOT-X": stock("LOT-X", "1000")}
            tight_store = TransferAllocationStore(Path(tmp) / "tight.db")
            svc_tight = TransferAllocationService(tight_store, stock_map_tight)
            req_tight = AllocationRequest.from_mapping(
                {
                    "order_id": "ORD-MULTI-TIGHT",
                    "store_id": "S",
                    "demand_digest": "d-multi-tight",
                    "lines": [
                        {"line_no": 1, "quantity": "600", "unit": "g",
                         "candidates": [{"batch_id": "LOT-X", "rank": 1, "unit": "g"}]},
                        {"line_no": 2, "quantity": "600", "unit": "g",
                         "candidates": [{"batch_id": "LOT-X", "rank": 1, "unit": "g"}]},
                    ],
                }
            )
            with self.assertRaises(AllocationError) as ctx:
                svc_tight.allocate(req_tight)
            self.assertEqual(ctx.exception.error_code.value, "BATCH_CONTENTION")
            self.assertEqual(tight_store.counts()["receipts"], 0)

    def test_invalid_quantity_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, svc = make_service(tmp, {"LOT-X": stock("LOT-X", "1000")})
            for bad in ("0", "-3", "abc"):
                with self.assertRaises(AllocationError):
                    AllocationRequest.from_mapping(
                        {
                            "order_id": f"ORD-BAD-{bad}",
                            "store_id": "S",
                            "demand_digest": f"d-{bad}",
                            "lines": [{"line_no": 1, "quantity": bad, "unit": "g",
                                       "candidates": [{"batch_id": "LOT-X"}]}],
                        }
                    )
            # 服务入口对零量同样拒绝（构造期量化即拦截）。
            with self.assertRaises(AllocationError):
                simple_request(qty="0.000")
            # 正常小数量可以通过。
            out = svc.allocate(simple_request(qty="0.001"))
            self.assertEqual(out.receipt.lines[0].qty, Decimal("0.001"))


class TestOccupancyInvariantAndConcurrency(unittest.TestCase):
    def test_sequential_contention_never_exceeds_actual_stock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "1000")}
            store, svc = make_service(tmp, stock_map)
            for i in range(3):
                out = svc.allocate(simple_request(f"ORD-SEQ-{i}", digest=f"d-seq-{i}", qty="300"))
                self.assertEqual(out.receipt.status, "ISSUED")
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("900.000"))
            with self.assertRaises(AllocationError) as ctx:
                svc.allocate(
                    simple_request("ORD-SEQ-3", digest="d-seq-3", qty="300"),
                    contention_policy=ContentionPolicy.REJECT,
                )
            self.assertIn(ctx.exception.error_code.value, {"INSUFFICIENT_STOCK", "BATCH_CONTENTION"})
            rows = {row.batch_id: row for row in store.occupancy_rows(stock_map)}
            self.assertLessEqual(rows["LOT-X"].occupied_qty, rows["LOT-X"].available_qty)

    def test_two_threads_race_same_batch_exactly_one_wins_no_oversell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "1000")}
            store, svc = make_service(tmp, stock_map)
            barrier = threading.Barrier(2)
            winners: list[str] = []
            losers: list[str] = []
            lock = threading.Lock()

            def worker(order_id: str) -> None:
                barrier.wait()
                req = simple_request(order_id, digest=f"d-race-{order_id}", qty="800")
                try:
                    out = svc.allocate(req, contention_policy=ContentionPolicy.REJECT)
                    with lock:
                        winners.append(out.receipt.receipt_id)
                except AllocationError as exc:
                    with lock:
                        losers.append(exc.error_code.value)

            threads = [threading.Thread(target=worker, args=("ORD-RACE-A",)),
                       threading.Thread(target=worker, args=("ORD-RACE-B",))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)
            self.assertEqual(len(winners), 1, f"winners={winners} losers={losers}")
            self.assertEqual(len(losers), 1)
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("800.000"))
            rows = {row.batch_id: row for row in store.occupancy_rows(stock_map)}
            self.assertLessEqual(rows["LOT-X"].occupied_qty, rows["LOT-X"].available_qty)

    def test_eight_threads_300_against_1000_stock_exactly_three_occupy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "1000")}
            store, svc = make_service(tmp, stock_map)
            barrier = threading.Barrier(8)
            winner_ids: list[str] = []
            lock = threading.Lock()

            def worker(i: int) -> None:
                barrier.wait()
                req = simple_request(f"ORD-MANY-{i}", digest=f"d-many-{i}", qty="300")
                try:
                    out = svc.allocate(req, contention_policy=ContentionPolicy.REJECT)
                    with lock:
                        winner_ids.append(out.receipt.receipt_id)
                except AllocationError:
                    pass

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=20)
            self.assertEqual(len(winner_ids), 3)
            self.assertEqual(len(set(winner_ids)), 3)
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("900.000"))

    def test_occupancy_released_after_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "1000")}
            store, svc = make_service(tmp, stock_map)
            receipt = svc.allocate(simple_request(qty="400")).receipt
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("400.000"))
            cancelled = svc.cancel_receipt(receipt.receipt_id)
            self.assertEqual(cancelled.status, ReceiptStatus.CANCELLED.value)
            self.assertEqual(store.active_occupancy_map().get("LOT-X", ZERO), ZERO)
            # 取消后同一缺口单可以重新签发，且不与旧回执叠加占用。
            again = svc.allocate(simple_request(qty="400"))
            self.assertFalse(again.replayed)
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("400.000"))


class TestIdempotentRetry(unittest.TestCase):
    def test_same_order_digest_retry_replays_without_double_occupation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "10000")}
            store, svc = make_service(tmp, stock_map)
            req = simple_request("ORD-DUP", digest="digest-dup", qty="100")
            first = svc.allocate(req)
            self.assertFalse(first.replayed)
            for _ in range(3):
                replay = svc.allocate(req)
                self.assertTrue(replay.replayed)
                self.assertEqual(replay.receipt.receipt_id, first.receipt.receipt_id)
            self.assertEqual(store.counts()["receipts"], 1)
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("100.000"))

    def test_concurrent_identical_retries_produce_one_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "10000")}
            store, svc = make_service(tmp, stock_map)
            req = simple_request("ORD-DUP-CONC", digest="digest-dup-conc", qty="100")
            barrier = threading.Barrier(8)
            ids: list[str] = []
            lock = threading.Lock()

            def worker() -> None:
                barrier.wait()
                out = svc.allocate(req)
                with lock:
                    ids.append(out.receipt.receipt_id)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=20)
            self.assertEqual(len(ids), 8)
            self.assertEqual(set(ids), {ids[0]})
            self.assertEqual(store.counts()["receipts"], 1)
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("100.000"))

    def test_client_idempotency_key_replays_across_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "10000")}
            _store, svc = make_service(tmp, stock_map)
            first = svc.allocate(simple_request("ORD-K1", digest="d-k1", idempotency_key="CLIENT-KEY-1"))
            second = svc.allocate(simple_request("ORD-K2", digest="d-k2", idempotency_key="CLIENT-KEY-1"))
            self.assertTrue(second.replayed)
            self.assertEqual(second.receipt.receipt_id, first.receipt.receipt_id)

    def test_reopen_store_preserves_receipt_and_decimal_qty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "1000")}
            store1, svc1 = make_service(tmp, stock_map)
            receipt_id = svc1.allocate(simple_request(qty="333.500")).receipt.receipt_id
            del svc1, store1
            store2 = TransferAllocationStore(Path(tmp) / "transfer.db")
            svc2 = TransferAllocationService(store2, stock_map)
            loaded = svc2.get_receipt(receipt_id)
            assert loaded is not None
            self.assertEqual(loaded.lines[0].qty, Decimal("333.500"))
            self.assertEqual(store2.active_occupancy_map()["LOT-X"], Decimal("333.500"))
            current = store2.find_current("ORD-1", "digest-ORD-1")
            self.assertIsNotNone(current)
            self.assertEqual(current.receipt_id, receipt_id)


class TestPickLifecycleLock(unittest.TestCase):
    def test_start_picking_freezes_lines_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-X": stock("LOT-X", "1000")}
            store, svc = make_service(tmp, stock_map)
            receipt = svc.allocate(simple_request(qty="200")).receipt
            started = svc.start_picking(receipt.receipt_id, operator="pda-01")
            self.assertEqual(started.status, ReceiptStatus.PICKING.value)
            self.assertTrue(all(line.state == "PICK_LOCKED" for line in started.lines))
            # 重复开始不产生重复事件。
            svc.start_picking(receipt.receipt_id, operator="pda-01")
            events = store.list_events(receipt.receipt_id)
            self.assertEqual([e["event_type"] for e in events].count("PICK_STARTED"), 1)
            picked = svc.confirm_picked(receipt.receipt_id)
            self.assertEqual(picked.status, ReceiptStatus.PICKED.value)
            self.assertTrue(all(line.state == "PICKED" for line in picked.lines))
            svc.confirm_picked(receipt.receipt_id)
            self.assertEqual(
                [e["event_type"] for e in store.list_events(receipt.receipt_id)].count("PICK_CONFIRMED"), 1
            )
            # 已拣货占用仍计入 active，防止超卖。
            self.assertEqual(store.active_occupancy_map()["LOT-X"], Decimal("200.000"))

    def test_start_picking_superseded_receipt_rejected_with_current_id(self) -> None:
        doc = load_scenario()
        with tempfile.TemporaryDirectory() as tmp:
            store, svc = make_service(tmp, scenario_stock(doc))
            req_a = AllocationRequest.from_mapping(doc["orders"][0])
            req_b = AllocationRequest.from_mapping(doc["orders"][1])
            a_v1 = svc.allocate(req_a).receipt
            b_out = svc.allocate(req_b)
            new_a_id = b_out.adjudication.new_receipt_id
            with self.assertRaises(ReceiptSupersededError) as ctx:
                svc.start_picking(a_v1.receipt_id)
            self.assertEqual(ctx.exception.error_code.value, "RECEIPT_SUPERSEDED")
            self.assertEqual(ctx.exception.current_receipt_id, new_a_id)
            # 现行新回执可以正常开工。
            started = svc.start_picking(new_a_id)
            self.assertEqual(started.status, "PICKING")

    def test_picking_started_before_contention_forces_keep(self) -> None:
        doc = load_scenario()
        with tempfile.TemporaryDirectory() as tmp:
            store, svc = make_service(tmp, scenario_stock(doc))
            req_a = AllocationRequest.from_mapping(doc["orders"][0])
            req_b = AllocationRequest.from_mapping(doc["orders"][1])
            a_v1 = svc.allocate(req_a).receipt
            svc.start_picking(a_v1.receipt_id)  # A 已开始拣货 -> 冻结
            with self.assertRaises(AllocationError) as ctx:
                svc.allocate(req_b)
            self.assertEqual(ctx.exception.error_code.value, "BATCH_CONTENTION")
            verdict = ctx.exception.details["verdict"]
            self.assertEqual(verdict["verdict"], VerdictKind.KEEP_ORIGINAL.value)
            self.assertEqual(verdict["reason_code"], "HOLDER_PICK_LOCKED")
            # A 的回执与占用原封不动；B 没有拿到任何回执。
            self.assertEqual(store.counts()["receipts"], 1)
            self.assertEqual(store.active_occupancy_map()["LOT-NEAR-BUTTER-38H"], Decimal("1500.000"))
            self.assertEqual(store.list_receipts(order_id=doc["orders"][1]["order_id"]), [])
            # 对已拣货回执执行人工换批也必须被拒绝。
            with self.assertRaises(AllocationError) as ctx2:
                svc.adjudicate_receipt(a_v1.receipt_id, batch_id="LOT-NEAR-BUTTER-38H")
            self.assertEqual(ctx2.exception.error_code.value, "PICK_ALREADY_STARTED")


class TestAdjudicationScenario(unittest.TestCase):
    def test_headline_switch_cutover_occupancy_and_audit_trail(self) -> None:
        doc = load_scenario()
        expected = doc["expected"]
        with tempfile.TemporaryDirectory() as tmp:
            store, svc = make_service(tmp, scenario_stock(doc))
            req_a = AllocationRequest.from_mapping(doc["orders"][0])
            req_b = AllocationRequest.from_mapping(doc["orders"][1])

            a_out = svc.allocate(req_a)
            a_v1 = a_out.receipt
            self.assertEqual(a_v1.lines[0].batch_id, expected["a_first_receipt_batch"])
            self.assertEqual(a_v1.lines[0].qty, Decimal(expected["a_first_qty"]))
            self.assertFalse(a_out.replayed)

            # A 的超时重试不重复占货。
            a_retry = svc.allocate(req_a)
            self.assertTrue(a_retry.replayed)
            self.assertEqual(a_retry.receipt.receipt_id, a_v1.receipt_id)

            b_out = svc.allocate(req_b)
            verdict = b_out.adjudication
            assert verdict is not None
            self.assertEqual(verdict.verdict, VerdictKind.SWITCH_BATCH.value)
            self.assertEqual(
                verdict.reason_code, "SUBSTITUTABLE_HOLDER_SWITCHES_TO_ALTERNATIVE"
            )
            self.assertEqual(verdict.contested_batch_id, "LOT-NEAR-BUTTER-38H")
            self.assertEqual(verdict.holder_receipt_id, a_v1.receipt_id)
            self.assertEqual(verdict.new_receipt_id, verdict.new_receipt_id)
            self.assertEqual(len(verdict.moves), 1)
            move = verdict.moves[0]
            self.assertEqual(move.from_batch_id, "LOT-NEAR-BUTTER-38H")
            self.assertEqual(move.to_batch_id, expected["after_adjudication"]["a_current_batch"])
            self.assertEqual(move.qty, Decimal(expected["after_adjudication"]["a_current_qty"]))
            feasible_alt = [a for a in verdict.alternatives if a.feasible]
            self.assertTrue(any(a.batch_id == "LOT-FRESH-BUTTER-54H" for a in feasible_alt))

            # B 拿到争议临期批。
            b_receipt = b_out.receipt
            self.assertEqual(b_receipt.order_id, doc["orders"][1]["order_id"])
            self.assertEqual(b_receipt.lines[0].batch_id, "LOT-NEAR-BUTTER-38H")
            self.assertEqual(b_receipt.lines[0].qty, Decimal(expected["b_qty"]))

            # A 原回执原子作废，新版本指向替代批。
            a_old = svc.get_receipt(a_v1.receipt_id)
            a_new = svc.get_receipt(verdict.new_receipt_id)
            assert a_old is not None and a_new is not None
            self.assertEqual(a_old.status, ReceiptStatus.SUPERSEDED.value)
            self.assertEqual(a_old.superseded_by_receipt_id, a_new.receipt_id)
            self.assertEqual(a_new.status, ReceiptStatus.ISSUED.value)
            self.assertEqual(a_new.receipt_version, 2)
            self.assertEqual(a_new.supersedes_receipt_id, a_v1.receipt_id)
            self.assertEqual(a_new.lines[0].batch_id, "LOT-FRESH-BUTTER-54H")
            self.assertEqual(a_new.lines[0].qty, Decimal("1500.000"))
            self.assertEqual(a_new.adjudication.verdict, VerdictKind.SWITCH_BATCH.value)

            # 占用对账：临期批只被 B 占 1000，新批被 A v2 占 1500；旧 A 占用释放。
            occupancy = store.active_occupancy_map()
            self.assertEqual(occupancy["LOT-NEAR-BUTTER-38H"], Decimal("1000.000"))
            self.assertEqual(occupancy["LOT-FRESH-BUTTER-54H"], Decimal("1500.000"))
            self.assertNotIn("LOT-ALT-BUTTER-72H", occupancy)
            rows = {row.batch_id: row for row in store.occupancy_rows(scenario_stock(doc))}
            self.assertLessEqual(rows["LOT-NEAR-BUTTER-38H"].occupied_qty,
                                 rows["LOT-NEAR-BUTTER-38H"].available_qty)

            # 换批后 A 的重试回放当前 v2，而不是已作废的 v1。
            a_after = svc.allocate(req_a)
            self.assertTrue(a_after.replayed)
            self.assertEqual(a_after.receipt.receipt_id, a_new.receipt_id)

            # 审计事件完整。
            old_events = [(e["event_type"], e["to_status"]) for e in store.list_events(a_v1.receipt_id)]
            new_events = [(e["event_type"], e["to_status"]) for e in store.list_events(a_new.receipt_id)]
            self.assertIn(("TRANSFER_ISSUED", "ISSUED"), old_events)
            self.assertIn(("RECEIPT_SUPERSEDED", "SUPERSEDED"), old_events)
            self.assertIn(("ADJUDICATION_SWITCH", "ISSUED"), new_events)

            # 库房照旧回执拣货会被拒，并得到新回执号。
            with self.assertRaises(ReceiptSupersededError):
                svc.start_picking(a_v1.receipt_id)
            # 库房照新回执与 B 回执都能开工。
            self.assertEqual(svc.start_picking(a_new.receipt_id).status, "PICKING")
            self.assertEqual(svc.start_picking(b_receipt.receipt_id).status, "PICKING")

    def test_reject_policy_leaves_holder_receipt_untouched(self) -> None:
        doc = load_scenario()
        with tempfile.TemporaryDirectory() as tmp:
            store, svc = make_service(tmp, scenario_stock(doc))
            req_a = AllocationRequest.from_mapping(doc["orders"][0])
            req_b = AllocationRequest.from_mapping(doc["orders"][1])
            a_v1 = svc.allocate(req_a).receipt
            with self.assertRaises(AllocationError):
                svc.allocate(req_b, contention_policy=ContentionPolicy.REJECT)
            self.assertEqual(store.counts()["receipts"], 1)
            a_again = svc.get_receipt(a_v1.receipt_id)
            self.assertEqual(a_again.status, "ISSUED")
            self.assertEqual(a_again.lines[0].batch_id, "LOT-NEAR-BUTTER-38H")
            self.assertEqual(store.active_occupancy_map()["LOT-NEAR-BUTTER-38H"], Decimal("1500.000"))

    def test_holder_without_alternative_keeps_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-NEAR": stock("LOT-NEAR", "2000", hours=30)}
            store, svc = make_service(tmp, stock_map)
            req_a = simple_request(
                "ORD-A-NOALT", digest="d-a-noalt", qty="1500", batch_id="LOT-NEAR",
                candidates=[{"batch_id": "LOT-NEAR", "rank": 1, "unit": "g", "remaining_shelf_hours": 30}],
            )
            req_b = simple_request(
                "ORD-B-NEAR", digest="d-b-near", qty="1000", batch_id="LOT-NEAR",
                candidates=[{"batch_id": "LOT-NEAR", "rank": 1, "unit": "g", "remaining_shelf_hours": 30}],
            )
            a_v1 = svc.allocate(req_a).receipt
            with self.assertRaises(AllocationError) as ctx:
                svc.allocate(req_b)
            verdict = ctx.exception.details["verdict"]
            self.assertEqual(verdict["verdict"], VerdictKind.KEEP_ORIGINAL.value)
            self.assertEqual(verdict["reason_code"], "HOLDER_NO_FEASIBLE_ALTERNATIVE")
            self.assertEqual(store.counts()["receipts"], 1)
            self.assertEqual(svc.get_receipt(a_v1.receipt_id).status, "ISSUED")

    def test_manual_adjudicate_dry_run_then_execute_switch(self) -> None:
        doc = load_scenario()
        with tempfile.TemporaryDirectory() as tmp:
            _store, svc = make_service(tmp, scenario_stock(doc))
            req_a = AllocationRequest.from_mapping(doc["orders"][0])
            a_v1 = svc.allocate(req_a).receipt

            verdict_dry, new_dry = svc.adjudicate_receipt(
                a_v1.receipt_id, batch_id="LOT-NEAR-BUTTER-38H", dry_run=True
            )
            self.assertEqual(verdict_dry.verdict, VerdictKind.SWITCH_BATCH.value)
            self.assertIsNone(new_dry)
            # dry-run 不改动库内回执。
            still_v1 = svc.get_receipt(a_v1.receipt_id)
            self.assertEqual(still_v1.status, "ISSUED")
            self.assertEqual(still_v1.lines[0].batch_id, "LOT-NEAR-BUTTER-38H")

            verdict, new_receipt = svc.adjudicate_receipt(
                a_v1.receipt_id, batch_id="LOT-NEAR-BUTTER-38H", operator="林周"
            )
            self.assertEqual(verdict.reason_code, "MANUAL_OPERATOR_BATCH_SWITCH")
            self.assertIsNotNone(new_receipt)
            self.assertEqual(new_receipt.receipt_version, 2)
            self.assertEqual(new_receipt.lines[0].batch_id, "LOT-FRESH-BUTTER-54H")
            old = svc.get_receipt(a_v1.receipt_id)
            self.assertEqual(old.status, "SUPERSEDED")
            self.assertEqual(old.superseded_by_receipt_id, new_receipt.receipt_id)

    def test_manual_adjudicate_without_alternative_keeps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stock_map = {"LOT-ONLY": stock("LOT-ONLY", "9999")}
            _store, svc = make_service(tmp, stock_map)
            req = simple_request(batch_id="LOT-ONLY",
                                 candidates=[{"batch_id": "LOT-ONLY", "rank": 1, "unit": "g"}])
            receipt = svc.allocate(req).receipt
            verdict, new_receipt = svc.adjudicate_receipt(receipt.receipt_id, batch_id="LOT-ONLY")
            self.assertEqual(verdict.verdict, VerdictKind.KEEP_ORIGINAL.value)
            self.assertIsNone(new_receipt)
            self.assertEqual(svc.get_receipt(receipt.receipt_id).status, "ISSUED")


class TestOrchestratorAndApiIntegration(unittest.TestCase):
    def _paths(self, tmpdir: str) -> ServicePaths:
        return ServicePaths(
            db_path=Path(tmpdir) / "bakery_m8.db",
            data_dir=DATA_DIR,
            config_dir=CFG_DIR,
        )

    def test_real_recall_ranking_becomes_pick_list_and_retry_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = BakeryRecallOrchestrator(self._paths(tmpdir))
            orch.bootstrap(force=True)
            orders = load_orders()
            order = orders[0]
            result = orch.allocate_transfer_list(
                order_id=order["order_id"],
                store_id=order["store_id"],
                lines=order["lines"],
                top_k=5,
            )
            self.assertTrue(result["ok"])
            self.assertFalse(result["replayed"])
            receipt = result["transfer_receipt"]
            self.assertEqual(receipt["status"], "ISSUED")
            banned = {"LOT-20261202-B09", "LOT-20261201-C12"}
            for line in receipt["pick_lines"]:
                self.assertNotIn(line["batch_id"], banned)
                self.assertGreater(line["pick_seq"], 0)

            # 每行分配量合计与归一化需求量（Decimal 精确）一致。
            requested = {
                line["line_no"]: Decimal(line["quantity"]["canonical_value"])
                for line in result["demand_summary"]["lines"]
            }
            allocated: dict[int, Decimal] = {}
            for line in receipt["pick_lines"]:
                allocated[line["line_no"]] = allocated.get(line["line_no"], ZERO) + Decimal(line["quantity"])
            for line_no, qty in requested.items():
                self.assertEqual(allocated[line_no], qty, f"line {line_no} conservation")

            seqs = sorted(line["pick_seq"] for line in receipt["pick_lines"])
            self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

            # 重试回放同一回执。
            again = orch.allocate_transfer_list(
                order_id=order["order_id"],
                store_id=order["store_id"],
                lines=order["lines"],
                top_k=5,
            )
            self.assertTrue(again["replayed"])
            self.assertEqual(again["transfer_receipt"]["receipt_id"], receipt["receipt_id"])

            # 占用永不超过实存。
            for row in orch.transfer_occupancy():
                self.assertLessEqual(Decimal(row["occupied_qty"]), Decimal(row["available_qty"]))

            # 库房开始拣货。
            started = orch.start_transfer_picking(receipt["receipt_id"], operator="pda-sh-01")
            self.assertEqual(started["transfer_receipt"]["status"], "PICKING")
            self.assertTrue(
                all(line["state"] == "PICK_LOCKED"
                    for line in started["transfer_receipt"]["pick_lines"])
            )

    def test_http_api_allocations_pick_and_409_superseded_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = BakeryRecallOrchestrator(self._paths(tmpdir))
            orch.bootstrap(force=True)
            app = BakeryApiApplication(orch)

            status, body = app.dispatch(
                "POST", "/api/v1/allocations",
                {
                    "order_id": "HTTP-M8-1",
                    "store_id": "STORE-HTTP",
                    "lines": [
                        {
                            "line_no": 1,
                            "query_text": "动物淡奶油 裱花打发",
                            "quantity": "12",
                            "unit": "L",
                            "anchor_sku": "ING-CREAM-35A",
                            "target_vector": [0.36, 0.57, 0.03, 0.04, 0.28, 0.95, 0.95, 0.00],
                        }
                    ],
                    "top_k": 5,
                },
            )
            self.assertEqual(status, 200, body)
            self.assertTrue(body["ok"])
            rid = body["transfer_receipt"]["receipt_id"]

            status, body = app.dispatch(
                "POST", "/api/v1/allocations/pick-start", {"receipt_id": rid, "operator": "api-picker"}
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body["transfer_receipt"]["status"], "PICKING")

            status, body = app.dispatch("GET", "/api/v1/allocations?limit=10", {})
            self.assertEqual(status, 200)
            self.assertGreaterEqual(len(body["transfer_receipts"]), 1)

            status, body = app.dispatch("GET", f"/api/v1/allocations?receipt_id={rid}", {})
            self.assertEqual(status, 200)
            self.assertEqual(body["transfer_receipt"]["receipt_id"], rid)
            self.assertTrue(any(e["event_type"] == "PICK_STARTED" for e in body["events"]))

            status, body = app.dispatch("GET", "/api/v1/occupancy", {})
            self.assertEqual(status, 200)
            self.assertTrue(body["occupancy"])

            # 不存在的回执 -> 404。
            status, body = app.dispatch(
                "POST", "/api/v1/allocations/pick-start", {"receipt_id": "TRF-NOPE"}
            )
            self.assertEqual(status, 404)
            self.assertEqual(body["error_code"], "TRANSFER_RECEIPT_NOT_FOUND")

            # 用场景夹具驱动同一编排器的服务，验证旧回执拣货经 HTTP 映射为 409。
            doc = load_scenario()
            orch.allocation_service._stock_provider = scenario_stock(doc)  # type: ignore[attr-defined]
            req_a = AllocationRequest.from_mapping(doc["orders"][0])
            req_b = AllocationRequest.from_mapping(doc["orders"][1])
            a_v1 = orch.allocation_service.allocate(req_a).receipt
            b_out = orch.allocation_service.allocate(req_b)
            new_a_id = b_out.adjudication.new_receipt_id
            status, body = app.dispatch(
                "POST", "/api/v1/allocations/pick-start", {"receipt_id": a_v1.receipt_id}
            )
            self.assertEqual(status, 409)
            self.assertEqual(body["error_code"], "RECEIPT_SUPERSEDED")
            self.assertEqual(body["details"]["current_receipt_id"], new_a_id)

            # 裁定接口 dry-run。
            status, body = app.dispatch(
                "POST", "/api/v1/allocations/adjudicate",
                {"receipt_id": new_a_id, "batch_id": "LOT-FRESH-BUTTER-54H", "dry_run": True},
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(body["adjudication"]["verdict"], VerdictKind.SWITCH_BATCH.value)

    def test_cli_allocate_retry_pick_list_occupancy_and_adjudicate(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli_m8.db")
            common = ["--db", db_path, "--data-dir", str(DATA_DIR), "--config-dir", str(CFG_DIR)]
            with redirect_stdout(io.StringIO()):
                rc_seed = cli_main(common + ["seed"])
            self.assertEqual(rc_seed, 0)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(common + ["allocate", "--order-index", "0", "--top-k", "4"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            receipt_id = payload["transfer_receipt"]["receipt_id"]
            self.assertTrue(payload["transfer_receipt"]["pick_lines"])

            # 重试：CLI 层回放同一回执。
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_retry = cli_main(common + ["allocate", "--order-index", "0", "--top-k", "4"])
            self.assertEqual(rc_retry, 0)
            retry_payload = json.loads(buf.getvalue())
            self.assertTrue(retry_payload["replayed"])
            self.assertEqual(retry_payload["transfer_receipt"]["receipt_id"], receipt_id)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_pick = cli_main(common + ["pick-start", "--receipt-id", receipt_id, "--operator", "cli-pda"])
            self.assertEqual(rc_pick, 0)
            self.assertEqual(json.loads(buf.getvalue())["transfer_receipt"]["status"], "PICKING")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_list = cli_main(common + ["transfer-list", "--limit", "5"])
            self.assertEqual(rc_list, 0)
            self.assertGreaterEqual(len(json.loads(buf.getvalue())["transfer_receipts"]), 1)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_occ = cli_main(common + ["occupancy"])
            self.assertEqual(rc_occ, 0)
            self.assertTrue(json.loads(buf.getvalue())["occupancy"])

            # 对已开始拣货的回执裁定换批 -> 退出码 3（冲突）。
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_adj = cli_main(common + ["adjudicate", "--receipt-id", receipt_id])
            self.assertEqual(rc_adj, 3)
            err = json.loads(buf.getvalue())
            self.assertEqual(err["error_code"], "PICK_ALREADY_STARTED")

    def test_cli_pick_start_superseded_receipt_exit_3(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli_scenario.db")
            common = ["--db", db_path, "--data-dir", str(DATA_DIR), "--config-dir", str(CFG_DIR)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli_main(common + ["seed"]), 0)
            orch = BakeryRecallOrchestrator(ServicePaths(
                db_path=Path(db_path), data_dir=DATA_DIR, config_dir=CFG_DIR
            ))
            doc = load_scenario()
            orch.allocation_service._stock_provider = scenario_stock(doc)  # type: ignore[attr-defined]
            req_a = AllocationRequest.from_mapping(doc["orders"][0])
            req_b = AllocationRequest.from_mapping(doc["orders"][1])
            old_id = orch.allocation_service.allocate(req_a).receipt.receipt_id
            orch.allocation_service.allocate(req_b)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(common + ["pick-start", "--receipt-id", old_id])
            self.assertEqual(rc, 3)
            body = json.loads(buf.getvalue())
            self.assertEqual(body["error_code"], "RECEIPT_SUPERSEDED")

    def test_scenario_demo_script_reproduces_adjudication_narrative(self) -> None:
        import subprocess
        import sys

        script = PROJECT_ROOT / "scripts" / "allocation_scenario_demo.py"
        proc = subprocess.run(
            [sys.executable, "-I", str(script)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SWITCH_BATCH", proc.stdout)
        self.assertIn("RECEIPT_SUPERSEDED", proc.stdout)
        self.assertIn("LOT-FRESH-BUTTER-54H", proc.stdout)
        self.assertIn("LOT-NEAR-BUTTER-38H", proc.stdout)


def load_orders() -> list[dict]:
    return json.loads((DATA_DIR / "store_shortage_orders.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
