from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from bakery_ingredient_recall.commands import main as cli_main
from bakery_ingredient_recall.orchestrator import BakeryRecallOrchestrator, ServicePaths
from bakery_ingredient_recall.web_api import build_http_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "sample_data"
CFG_DIR = PROJECT_ROOT / "configs"


class TestEndToEndPipeline(unittest.TestCase):
    def _make_paths(self, tmpdir: str) -> ServicePaths:
        return ServicePaths(
            db_path=Path(tmpdir) / "bakery_e2e.db",
            data_dir=DATA_DIR,
            config_dir=CFG_DIR,
        )

    def test_full_shortage_order_recall_filters_banned_lots_and_writes_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = BakeryRecallOrchestrator(self._make_paths(tmpdir))
            orch.bootstrap(force=True)
            orders = json.loads((DATA_DIR / "store_shortage_orders.json").read_text(encoding="utf-8"))
            order = orders[0]
            result = orch.process_shortage_order(
                order_id=order["order_id"],
                store_id=order["store_id"],
                lines=order["lines"],
                top_k=5,
            )
            demand = result["demand_summary"]
            receipt = result["dispatch_receipt"]

            self.assertEqual(demand["totals_by_group"]["ING-BUTTER-84A"]["display"], "13250.000 g")
            self.assertEqual(demand["totals_by_group"]["ING-CREAM-35A"]["display"], "18500.000 mL")
            self.assertEqual(receipt["status"], "OK")
            self.assertEqual(receipt["blacklist_revision"], 3)
            self.assertGreaterEqual(receipt["blocked_total"], 2)

            for line in receipt["plan_lines"]:
                returned_batches = {c["batch_id"] for c in line["top_candidates"]}
                self.assertNotIn("LOT-20261202-B09", returned_batches)
                self.assertNotIn("LOT-20261201-C12", returned_batches)

    def test_blacklist_revision_bump_immediately_blocks_newly_quarantined_lot(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = BakeryRecallOrchestrator(self._make_paths(tmpdir))
            orch.bootstrap(force=True)

            updated = orch.update_blacklist(
                expected_revision=3,
                add_entries=[
                    {
                        "batch_id": "LOT-20261203-B01",
                        "sku_id": "ING-BUTTER-84A",
                        "reason_code": "MICROBIAL_HOLD",
                        "detail": "厂内留样抽检待复核",
                    }
                ],
                updated_by="qa_director",
            )
            self.assertEqual(updated["revision"], 4)

            res = orch.process_shortage_order(
                order_id="ORD-POST-BAN",
                store_id="STORE-SH-01",
                lines=[
                    {
                        "line_no": 1,
                        "query_text": "发酵片油 84%",
                        "quantity": "10",
                        "unit": "kg",
                        "anchor_sku": "ING-BUTTER-84A",
                    }
                ],
                top_k=5,
            )
            receipt = res["dispatch_receipt"]
            self.assertEqual(receipt["blacklist_revision"], 4)
            returned = [c["batch_id"] for c in receipt["plan_lines"][0]["top_candidates"]]
            self.assertNotIn("LOT-20261203-B01", returned)
            self.assertIn("LOT-20261204-B14", returned)

    def test_cli_seed_recall_dirty_check_and_snapshot_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli.db")
            snap_path = str(Path(tmpdir) / "snap.json")
            common = ["--db", db_path, "--data-dir", str(DATA_DIR), "--config-dir", str(CFG_DIR)]

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_seed = cli_main(common + ["seed"])
            self.assertEqual(rc_seed, 0)
            self.assertEqual(json.loads(buf.getvalue())["state"]["journal_mode"], "wal")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_recall = cli_main(common + ["recall", "--order-index", "0", "--top-k", "4"])
            self.assertEqual(rc_recall, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_dirty = cli_main(common + ["dirty-check"])
            self.assertEqual(rc_dirty, 0)
            self.assertTrue(json.loads(buf.getvalue())["all_passed"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_exp = cli_main(common + ["ledger-export", "--snapshot-out", snap_path])
            self.assertEqual(rc_exp, 0)
            exp_payload = json.loads(buf.getvalue())
            self.assertTrue(exp_payload["snapshot"]["verified"])

    def test_cli_ban_update_stale_revision_returns_nonzero_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli_lock.db")
            common = ["--db", db_path, "--data-dir", str(DATA_DIR), "--config-dir", str(CFG_DIR)]
            with redirect_stdout(io.StringIO()):
                cli_main(common + ["seed"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    common
                    + [
                        "ban-update",
                        "--expected-revision",
                        "1",
                        "--batch-id",
                        "LOT-STALE",
                        "--sku-id",
                        "ING-STALE",
                    ]
                )
            self.assertEqual(rc, 3)
            out = json.loads(buf.getvalue())
            self.assertFalse(out["ok"])
            self.assertEqual(out["error_code"], "CONFLICT_STALE_REVISION")

    def test_http_api_healthz_recall_and_optimistic_lock_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            server = build_http_server("127.0.0.1", 0, paths=self._make_paths(tmpdir))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["journal_mode"], "wal")

                req_body = json.dumps(
                    {
                        "order_id": "HTTP-ORD-1",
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
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"{base_url}/api/v1/recall",
                    data=req_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    recall_out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(recall_out["ok"])
                self.assertEqual(recall_out["dispatch_receipt"]["status"], "OK")

                stale_req = urllib.request.Request(
                    f"{base_url}/api/v1/blacklist/update",
                    data=json.dumps({"expected_revision": 0, "add_entries": []}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as http_err:
                    urllib.request.urlopen(stale_req, timeout=5)
                self.assertEqual(http_err.exception.code, 409)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
