#!/usr/bin/env python3
"""M8 调拨占用裁定：业务叙事复现脚本。

场景（sample_data/allocation_contention_scenario.json）：

1. A 店缺口单先签发回执 TRF-A-v1，按融合排序把 1500g 临期 38h 黄油
   （LOT-NEAR-BUTTER-38H，实存 2000g）占住；A 尚未开始拣货，其排序中
   还有库存充足的 54h 新到批 LOT-FRESH-BUTTER-54H 可换批开工。
2. B 店订单工艺锁定高熔点乳酸卷油，唯一可配发批次就是这批临期油，
   需求 1000g。两张单并发/先后抢同一批货，占用不得超过实存。
3. 服务裁定 SWITCH_BATCH：A 的原回执原子作废、换批到新到批并签发 v2；
   临期批释放给 B；库房若拿 A 的旧回执拣货，会收到 RECEIPT_SUPERSEDED
   与新回执号，防止照失效回执拣错货。
4. 同一缺口单超时重试只回放当前回执，不重复占货。

用法：
    python3 -I scripts/allocation_scenario_demo.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from bakery_ingredient_recall.transfer_allocation import (  # noqa: E402
    AllocationError,
    AllocationRequest,
    BatchStock,
    TransferAllocationService,
    TransferAllocationStore,
)

SCENARIO = ROOT / "sample_data" / "allocation_contention_scenario.json"


def hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def print_receipt(label: str, receipt) -> None:
    print(f"\n[{label}] {receipt.receipt_id} v{receipt.receipt_version} 状态={receipt.status}")
    print(receipt.warehouse_document_text())


def main() -> int:
    doc = json.loads(SCENARIO.read_text(encoding="utf-8"))
    hr(f"场景：{doc['scenario_id']} — {doc['title']}")
    print(doc["description"])

    with tempfile.TemporaryDirectory(prefix="bakery-alloc-demo-") as tmp:
        db_path = Path(tmp) / "allocation_demo.db"
        store = TransferAllocationStore(db_path)
        stock = {item["batch_id"]: BatchStock.from_mapping(item) for item in doc["stock_batches"]}
        service = TransferAllocationService(store, stock)
        print(f"\nSQLite WAL 台账：{db_path}（journal_mode={store.journal_mode()}）")

        req_a = AllocationRequest.from_mapping(doc["orders"][0])
        req_b = AllocationRequest.from_mapping(doc["orders"][1])

        # 步骤 1：A 单签发首版回执（贪心按排序命中临期批）。
        hr("步骤 1｜A 店缺口单发起补货，生成调拨清单（回执 v1）")
        out_a = service.allocate(req_a)
        a_v1 = out_a.receipt
        print_receipt("A 店·首版回执", a_v1)

        # 步骤 2：A 超时重试 —— 必须回放同一回执，不重复占货。
        hr("步骤 2｜A 单超时重试（同一 order_id + demand_digest）")
        retry_a = service.allocate(req_a)
        print(f"replayed={retry_a.replayed}，返回回执 {retry_a.receipt.receipt_id} "
              f"与首版一致={retry_a.receipt.receipt_id == a_v1.receipt_id}")
        print("-> 占用未新增：", store.active_occupancy_map())

        # 步骤 3：B 单争抢同一临期批，服务裁定换批。
        hr("步骤 3｜B 店唯一可用临期批，服务裁定原回执保留/换批")
        out_b = service.allocate(req_b)
        verdict = out_b.adjudication
        assert verdict is not None
        print(f"裁定结论：{verdict.verdict}（{verdict.reason_code}）")
        print(f"裁定说明：{verdict.explanation}")
        print("换批动作：")
        for move in verdict.moves:
            print(f"  - 行{move.line_no}: {move.from_batch_id} -> {move.to_batch_id} "
                  f"{move.qty}")
        print("替代批评估：")
        for alt in verdict.alternatives:
            print(f"  - {alt.batch_id}: feasible={alt.feasible} reason={alt.reason} "
                  f"free={alt.free_qty}")

        print_receipt("B 店·临期批回执", out_b.receipt)
        a_new = service.get_receipt(verdict.new_receipt_id)
        print_receipt("A 店·换批后现行回执 v2（库房应照此拣货）", a_new)
        a_old = service.get_receipt(a_v1.receipt_id)
        print(f"\nA 旧回执 {a_v1.receipt_id} 状态={a_old.status}，"
              f"已被 {a_old.superseded_by_receipt_id} 取代")

        # 步骤 4：库房误拿旧回执开始拣货 —— 必须被拒并引导到新回执。
        hr("步骤 4｜库房拿 A 的失效旧回执扫码开工")
        try:
            service.start_picking(a_v1.receipt_id, operator="PDA-仓管-07")
            print("错误：旧回执竟可开工（不应发生）")
            return 1
        except AllocationError as exc:
            print(f"已拦截：{exc.error_code.value}")
            print(f"  {exc.message}")
            print(f"  现行有效回执：{exc.details.get('current_receipt_id')}")

        # 步骤 5：库房照新回执与 B 回执开工，批次数量冻结。
        hr("步骤 5｜库房照现行回执开工（拣货冻结）")
        started_a = service.start_picking(a_new.receipt_id, operator="PDA-仓管-07")
        started_b = service.start_picking(out_b.receipt.receipt_id, operator="PDA-仓管-07")
        print(f"A v2 {a_new.receipt_id} -> {started_a.status}，"
              f"行状态={[line.state for line in started_a.lines]}")
        print(f"B   {out_b.receipt.receipt_id} -> {started_b.status}，"
              f"行状态={[line.state for line in started_b.lines]}")

        # 步骤 6：最终占用对账。
        hr("步骤 6｜批次实存 vs 总占用对账（总占用 <= 实存）")
        for row in service.occupancy_rows():
            flag = "OK" if row.occupied_qty <= row.available_qty else "OVER!"
            print(f"  [{flag}] {row.batch_id:<24} 实存={row.available_qty:>9} "
                  f"占用={row.occupied_qty:>9} 可用={row.free_qty:>9} "
                  f"回执={row.active_receipt_ids}")

        hr("审计事件链")
        for rid, label in ((a_v1.receipt_id, "A 旧回执"), (a_new.receipt_id, "A 新回执"),
                           (out_b.receipt.receipt_id, "B 回执")):
            print(f"\n{label} {rid}:")
            for event in service.events(rid):
                print(f"  {event['created_at']}  {event['event_type']:<20} "
                      f"{event['from_status']} -> {event['to_status']}")

    hr("演示完成：可替代单已换批让出唯一临期货源，失效回执已作废且库房无法照单拣错货。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
