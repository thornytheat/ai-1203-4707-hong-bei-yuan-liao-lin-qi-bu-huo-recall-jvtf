from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from bakery_ingredient_recall.bakery_demand_norm import DemandParseError
from bakery_ingredient_recall.coldchain_ban_gate import StaleRevisionError
from bakery_ingredient_recall.orchestrator import BakeryRecallOrchestrator, ServicePaths
from bakery_ingredient_recall.transfer_allocation import AllocationError
from bakery_ingredient_recall.web_api import build_http_server


def _emit_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _resolve_order_input(args: argparse.Namespace) -> tuple[str, str, list[dict[str, object]]]:
    """从 CLI 参数解析缺口单（临时查询或样例订单文件下标）。"""
    if getattr(args, "query", None):
        lines = [
            {
                "line_no": 1,
                "query_text": args.query,
                "quantity": args.quantity,
                "unit": args.unit,
                "anchor_sku": args.anchor_sku,
            }
        ]
        order_id = getattr(args, "order_id", None) or "CLI-ADHOC-01"
        store_id = getattr(args, "store_id", None) or "STORE-CLI"
        return order_id, store_id, lines
    order_path = Path(args.order_file) if args.order_file else (
        ServicePaths.resolve(data_dir=getattr(args, "data_dir", None)).data_dir
        / "store_shortage_orders.json"
    )
    orders = json.loads(order_path.read_text(encoding="utf-8"))
    selected = orders[args.order_index]
    return str(selected["order_id"]), str(selected["store_id"]), selected["lines"]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bakery-recall",
        description="Central bakery near-expiry ingredient recall and cold-chain ban linkage CLI",
    )
    parser.add_argument("--db", dest="db_path", default=None, help="SQLite WAL state database path")
    parser.add_argument("--data-dir", dest="data_dir", default=None, help="Sample data directory")
    parser.add_argument("--config-dir", dest="config_dir", default=None, help="Configuration directory")

    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="Initialize SQLite WAL state from sample data")
    p_seed.add_argument("--force", action="store_true", help="Overwrite existing seeded rows")

    p_recall = sub.add_parser("recall", help="Run multi-channel recall for a store shortage order")
    p_recall.add_argument("--order-file", default=None, help="JSON file containing shortage orders")
    p_recall.add_argument("--order-index", type=int, default=0, help="Order index inside order file")
    p_recall.add_argument("--query", default=None, help="Ad-hoc single-line ingredient query")
    p_recall.add_argument("--quantity", default="5.0", help="Ad-hoc quantity value")
    p_recall.add_argument("--unit", default="kg", help="Ad-hoc quantity unit (g/kg/mL/L)")
    p_recall.add_argument("--anchor-sku", default="", help="Optional seed SKU for co-occurrence recall")
    p_recall.add_argument("--top-k", type=int, default=5, help="Top candidates to return per line")

    p_ban = sub.add_parser("ban-update", help="Update cold-chain blacklist with optimistic locking")
    p_ban.add_argument("--expected-revision", type=int, required=True, help="Expected blacklist revision")
    p_ban.add_argument("--batch-id", required=True, help="Batch ID to add to blacklist")
    p_ban.add_argument("--sku-id", required=True, help="SKU ID of the batch")
    p_ban.add_argument("--reason", default="COLDCHAIN_EXCURSION", help="Ban reason code")
    p_ban.add_argument("--detail", default="Manual cold-chain quarantine", help="Detailed ban note")
    p_ban.add_argument("--operator", default="cli_dispatcher", help="Operator name")

    sub.add_parser("dirty-check", help="Run dirty-data and trap resilience verification suite")

    p_exp = sub.add_parser("ledger-export", help="Inspect ledger status and write atomic JSON snapshot")
    p_exp.add_argument("--snapshot-out", required=True, help="Destination path for atomic JSON snapshot")

    p_serve = sub.add_parser("serve", help="Start the standard-library HTTP API server")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port")

    p_alloc = sub.add_parser(
        "allocate",
        help="Run multi-channel recall and issue a warehouse pick transfer list with occupancy adjudication",
    )
    p_alloc.add_argument("--order-file", default=None, help="JSON file containing shortage orders")
    p_alloc.add_argument("--order-index", type=int, default=0, help="Order index inside order file")
    p_alloc.add_argument("--query", default=None, help="Ad-hoc single-line ingredient query")
    p_alloc.add_argument("--quantity", default="5.0", help="Ad-hoc quantity value")
    p_alloc.add_argument("--unit", default="kg", help="Ad-hoc quantity unit (g/kg/mL/L)")
    p_alloc.add_argument("--anchor-sku", default="", help="Optional seed SKU for co-occurrence recall")
    p_alloc.add_argument("--top-k", type=int, default=5, help="Top candidates per line")
    p_alloc.add_argument("--order-id", default=None, help="Override order id (ad-hoc defaults to CLI-ADHOC-01)")
    p_alloc.add_argument("--store-id", default=None, help="Override store id")
    p_alloc.add_argument("--idempotency-key", default="", help="Optional client idempotency key")
    p_alloc.add_argument("--no-adjudicate", action="store_true", help="Reject contention instead of auto-switching")

    p_pick_start = sub.add_parser("pick-start", help="Warehouse starts picking a transfer receipt (freeze batch/qty)")
    p_pick_start.add_argument("--receipt-id", required=True, help="Transfer receipt id")
    p_pick_start.add_argument("--operator", default="warehouse_picker", help="Picker/operator id")

    p_pick_confirm = sub.add_parser("pick-confirm", help="Confirm picking completed for a transfer receipt")
    p_pick_confirm.add_argument("--receipt-id", required=True, help="Transfer receipt id")
    p_pick_confirm.add_argument("--operator", default="warehouse_picker", help="Picker/operator id")

    p_adj = sub.add_parser("adjudicate", help="Adjudicate keep-vs-switch for an issued transfer receipt")
    p_adj.add_argument("--receipt-id", required=True, help="Transfer receipt id to adjudicate")
    p_adj.add_argument("--batch-id", default="", help="Contested batch id (defaults to first pick line batch)")
    p_adj.add_argument("--dry-run", action="store_true", help="Return verdict without cutting over the receipt")
    p_adj.add_argument("--operator", default="cli_dispatcher", help="Dispatcher operator id")

    p_tlist = sub.add_parser("transfer-list", help="List transfer receipts or show one receipt with events")
    p_tlist.add_argument("--receipt-id", default=None, help="Show a single receipt")
    p_tlist.add_argument("--order-id", default="", help="Filter by shortage order id")
    p_tlist.add_argument("--limit", type=int, default=20, help="Max receipts to list")

    p_occ = sub.add_parser("occupancy", help="Show batch stock vs active reservation occupancy")
    p_occ.add_argument("--batch-id", default="", help="Filter a single batch id")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    paths = ServicePaths.resolve(
        db_path=args.db_path,
        data_dir=args.data_dir,
        config_dir=args.config_dir,
    )
    orchestrator = BakeryRecallOrchestrator(paths)

    if args.command == "seed":
        _emit_json({"ok": True, "state": orchestrator.bootstrap(force=args.force)})
        return 0

    if args.command == "recall":
        if args.query:
            lines = [
                {
                    "line_no": 1,
                    "query_text": args.query,
                    "quantity": args.quantity,
                    "unit": args.unit,
                    "anchor_sku": args.anchor_sku,
                }
            ]
            order_id = "CLI-ADHOC-01"
            store_id = "STORE-CLI"
        else:
            order_path = Path(args.order_file) if args.order_file else (paths.data_dir / "store_shortage_orders.json")
            orders = json.loads(order_path.read_text(encoding="utf-8"))
            selected = orders[args.order_index]
            order_id = str(selected["order_id"])
            store_id = str(selected["store_id"])
            lines = selected["lines"]
        try:
            result = orchestrator.process_shortage_order(
                order_id=order_id,
                store_id=store_id,
                lines=lines,
                top_k=args.top_k,
            )
            _emit_json({"ok": True, **result})
            return 0
        except DemandParseError as exc:
            _emit_json({"ok": False, **exc.to_dict()})
            return 2

    if args.command == "ban-update":
        try:
            updated = orchestrator.update_blacklist(
                expected_revision=args.expected_revision,
                add_entries=[
                    {
                        "batch_id": args.batch_id,
                        "sku_id": args.sku_id,
                        "reason_code": args.reason,
                        "detail": args.detail,
                    }
                ],
                updated_by=args.operator,
            )
            _emit_json({"ok": True, "blacklist": updated})
            return 0
        except StaleRevisionError as exc:
            _emit_json({"ok": False, **exc.to_dict()})
            return 3

    if args.command == "dirty-check":
        report = orchestrator.run_dirty_diagnostics()
        _emit_json({"ok": bool(report["all_passed"]), **report})
        return 0 if report["all_passed"] else 4

    if args.command == "ledger-export":
        snap = orchestrator.export_snapshot(args.snapshot_out)
        summary = orchestrator.ledger.summary().to_dict()
        _emit_json({"ok": bool(snap["verified"]), "ledger": summary, "snapshot": snap})
        return 0 if snap["verified"] else 5

    if args.command == "allocate":
        order_id, store_id, lines = _resolve_order_input(args)
        try:
            result = orchestrator.allocate_transfer_list(
                order_id=args.order_id or order_id,
                store_id=args.store_id or store_id,
                lines=lines,
                top_k=args.top_k,
                idempotency_key=args.idempotency_key,
                auto_adjudicate=not args.no_adjudicate,
            )
            _emit_json(result)
            return 0
        except DemandParseError as exc:
            _emit_json({"ok": False, **exc.to_dict()})
            return 2
        except AllocationError as exc:
            _emit_json(exc.to_dict())
            if exc.http_status == 404:
                return 8
            return 3 if exc.http_status == 409 else 6

    if args.command == "pick-start":
        try:
            _emit_json(orchestrator.start_transfer_picking(
                args.receipt_id, operator=args.operator
            ))
            return 0
        except AllocationError as exc:
            _emit_json(exc.to_dict())
            return 8 if exc.http_status == 404 else 3

    if args.command == "pick-confirm":
        try:
            _emit_json(orchestrator.confirm_transfer_picked(
                args.receipt_id, operator=args.operator
            ))
            return 0
        except AllocationError as exc:
            _emit_json(exc.to_dict())
            return 8 if exc.http_status == 404 else 3

    if args.command == "adjudicate":
        try:
            _emit_json(orchestrator.adjudicate_transfer(
                args.receipt_id,
                batch_id=args.batch_id,
                dry_run=args.dry_run,
                operator=args.operator,
            ))
            return 0
        except AllocationError as exc:
            _emit_json(exc.to_dict())
            return 8 if exc.http_status == 404 else 3

    if args.command == "transfer-list":
        if args.receipt_id:
            receipt = orchestrator.get_transfer_receipt(args.receipt_id)
            if receipt is None:
                _emit_json({
                    "ok": False,
                    "error_code": "TRANSFER_RECEIPT_NOT_FOUND",
                    "message": f"Transfer receipt not found: {args.receipt_id}",
                })
                return 8
            _emit_json({
                "ok": True,
                "transfer_receipt": receipt,
                "events": orchestrator.transfer_events(args.receipt_id),
            })
            return 0
        _emit_json({
            "ok": True,
            "transfer_receipts": orchestrator.list_transfer_receipts(
                limit=args.limit, order_id=args.order_id
            ),
        })
        return 0

    if args.command == "occupancy":
        _emit_json({"ok": True, "occupancy": orchestrator.transfer_occupancy(batch_id=args.batch_id)})
        return 0

    if args.command == "serve":
        server = build_http_server(args.host, args.port, paths=paths)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
