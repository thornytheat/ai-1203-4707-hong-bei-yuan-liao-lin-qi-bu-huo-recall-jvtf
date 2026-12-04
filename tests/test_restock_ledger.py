from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bakery_ingredient_recall.coldchain_ban_gate import BanDecision, BanEntry
from bakery_ingredient_recall.restock_ledger import (
    RestockLedgerStore,
    RestockPlanLine,
    verify_snapshot_file,
)
from bakery_ingredient_recall.shelf_life_fusion import ChannelContribution, FusedCandidate


def _sample_candidate() -> FusedCandidate:
    return FusedCandidate(
        sku_id="ING-BUTTER-84A",
        batch_id="LOT-20261203-B01",
        name="法式发酵片状黄油84%",
        base_unit="g",
        remaining_shelf_hours=54,
        exposure_position=1,
        ips_weight=1.0,
        fefo_boost=0.122,
        calibrated_channel_sum=0.76,
        final_score=0.882,
        rank=1,
        channels=(ChannelContribution("bm25", 14.5, 1, 0.032258, 1.0, 1.0),),
    )


class TestRestockLedger(unittest.TestCase):
    def test_sqlite_wal_mode_enabled_on_initialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = RestockLedgerStore(Path(tmpdir) / "ledger.db")
            self.assertEqual(store.journal_mode(), "wal")

    def test_record_and_retrieve_dispatch_binds_version_digests(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = RestockLedgerStore(Path(tmpdir) / "ledger.db")
            line = RestockPlanLine(
                line_no=1,
                query_text="发酵片油",
                requested_display="12500.000 g",
                top_candidates=(_sample_candidate(),),
                blocked_count=1,
                status="OK",
            )
            blocked = (
                BanDecision(
                    sku_id="ING-BUTTER-82B",
                    batch_id="LOT-20261202-B09",
                    allowed=False,
                    reason_code="COLDCHAIN_EXCURSION",
                    detail="excursion 65m",
                    blacklist_revision=3,
                    remaining_shelf_hours=72,
                ),
            )
            receipt = store.record_dispatch(
                order_id="ORD-001",
                store_id="STORE-SH-01",
                demand_digest="dem-hash-01",
                blacklist_revision=3,
                blacklist_digest="ban-hash-03",
                batch_expiry_digest="exp-hash-01",
                fusion_policy_hash="fus-hash-01",
                status="OK",
                plan_lines=[line],
                blocked_decisions=blocked,
            )
            fetched = store.get_dispatch(receipt.dispatch_id)
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertEqual(fetched["blacklist_revision"], 3)
            self.assertEqual(fetched["batch_expiry_digest"], "exp-hash-01")
            self.assertEqual(fetched["blocked_total"], 1)

    def test_atomic_snapshot_export_and_sha256_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "ledger.db"
            snap_file = Path(tmpdir) / "snapshots" / "restock_snapshot.json"
            store = RestockLedgerStore(db_file)
            store.record_blacklist_revision(
                revision=4,
                updated_by="qa_lead",
                updated_at="2026-12-03T07:00:00Z",
                blacklist_digest="digest-v4",
                entries=[BanEntry("LOT-20261202-B09", "ING-BUTTER-82B", "COLDCHAIN_EXCURSION", "hold")],
            )
            store.record_dispatch(
                order_id="ORD-SNAP-1",
                store_id="STORE-HZ-01",
                demand_digest="dem-2",
                blacklist_revision=4,
                blacklist_digest="digest-v4",
                batch_expiry_digest="exp-2",
                fusion_policy_hash="fus-2",
                status="OK",
                plan_lines=[],
                blocked_decisions=[],
            )
            snap_receipt = store.export_atomic_snapshot(snap_file)
            self.assertTrue(snap_file.exists())
            self.assertEqual(snap_receipt.record_count, 1)
            self.assertEqual(snap_receipt.latest_blacklist_revision, 4)
            ok, reason = verify_snapshot_file(snap_file)
            self.assertTrue(ok)
            self.assertEqual(reason, "VERIFIED")

    def test_tampered_snapshot_fails_sha256_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = RestockLedgerStore(Path(tmpdir) / "ledger.db")
            snap_file = Path(tmpdir) / "snap.json"
            store.export_atomic_snapshot(snap_file)
            payload = json.loads(snap_file.read_text(encoding="utf-8"))
            payload["body"]["latest_blacklist_revision"] = 999
            snap_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            ok, reason = verify_snapshot_file(snap_file)
            self.assertFalse(ok)
            self.assertEqual(reason, "CHECKSUM_MISMATCH")

    def test_summary_aggregates_dispatches_and_blocked_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = RestockLedgerStore(Path(tmpdir) / "ledger.db")
            for idx in range(3):
                store.record_dispatch(
                    order_id=f"ORD-{idx}",
                    store_id="STORE-01",
                    demand_digest=f"d-{idx}",
                    blacklist_revision=3,
                    blacklist_digest="b-3",
                    batch_expiry_digest="e-3",
                    fusion_policy_hash="f-3",
                    status="OK",
                    plan_lines=[],
                    blocked_decisions=[
                        BanDecision("ING-X", f"LOT-{idx}", False, "COLDCHAIN_EXCURSION", "temp", 3, 10)
                    ],
                )
            summary = store.summary()
            self.assertEqual(summary.journal_mode, "wal")
            self.assertEqual(summary.total_dispatches, 3)
            self.assertEqual(summary.total_blocked_events, 3)
            self.assertEqual(len(summary.recent_dispatch_ids), 3)

    def test_missing_dispatch_and_missing_snapshot_handled_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = RestockLedgerStore(Path(tmpdir) / "ledger.db")
            self.assertIsNone(store.get_dispatch("DSP-NONEXISTENT"))
            ok, reason = verify_snapshot_file(Path(tmpdir) / "does_not_exist.json")
            self.assertFalse(ok)
            self.assertEqual(reason, "SNAPSHOT_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
