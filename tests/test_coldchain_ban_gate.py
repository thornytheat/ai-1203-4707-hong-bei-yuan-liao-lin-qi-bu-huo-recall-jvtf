from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from bakery_ingredient_recall.coldchain_ban_gate import (
    BanEntry,
    BatchCandidate,
    ColdChainBanGate,
    StaleRevisionError,
    load_storage_policies,
)
from bakery_ingredient_recall.storage import FactoryStateRepository

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"
CFG_DIR = Path(__file__).resolve().parents[1] / "configs"


class TestColdChainBanGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.master = json.loads((DATA_DIR / "ingredient_master.json").read_text(encoding="utf-8"))
        cls.rules = json.loads((CFG_DIR / "coldchain_rules.json").read_text(encoding="utf-8"))
        cls.policies = load_storage_policies(cls.rules)
        cls.candidates = [BatchCandidate.from_master_record(item) for item in cls.master]

    def test_explicit_blacklist_and_zone_thresholds_block_unsafe_batches(self) -> None:
        ban_doc = json.loads((DATA_DIR / "coldchain_blacklist.json").read_text(encoding="utf-8"))
        entries = [BanEntry.from_mapping(e) for e in ban_doc["entries"]]
        gate = ColdChainBanGate(entries, revision=ban_doc["revision"], zone_policies=self.policies)

        report = gate.filter_candidates(self.candidates)
        blocked_ids = {dec.batch_id for dec in report.blocked_decisions}
        allowed_ids = {cand.batch_id for cand in report.allowed_batches}
        self.assertIn("LOT-20261202-B09", blocked_ids)
        self.assertIn("LOT-20261201-C12", blocked_ids)
        self.assertNotIn("LOT-20261202-B09", allowed_ids)
        self.assertNotIn("LOT-20261201-C12", allowed_ids)
        self.assertIn("LOT-20261203-B01", allowed_ids)

    def test_automatic_excursion_and_shelf_floor_block_without_manual_entry(self) -> None:
        gate = ColdChainBanGate((), revision=1, zone_policies=self.policies)
        excursion_lot = BatchCandidate(
            sku_id="ING-TEST-EX",
            batch_id="LOT-EX-99",
            name="超温测试乳脂",
            storage_zone="FROZEN_M18C",
            base_unit="g",
            available_qty=Decimal("5000.000"),
            remaining_shelf_hours=72,
            max_excursion_minutes=45,
        )
        short_life_lot = BatchCandidate(
            sku_id="ING-TEST-SL",
            batch_id="LOT-SL-99",
            name="超临期测试乳脂",
            storage_zone="CHILLED_2_6C",
            base_unit="mL",
            available_qty=Decimal("5000.000"),
            remaining_shelf_hours=12,
            max_excursion_minutes=5,
        )
        dec_ex = gate.evaluate_candidate(excursion_lot)
        dec_sl = gate.evaluate_candidate(short_life_lot)
        self.assertFalse(dec_ex.allowed)
        self.assertEqual(dec_ex.reason_code, "COLDCHAIN_EXCURSION")
        self.assertFalse(dec_sl.allowed)
        self.assertEqual(dec_sl.reason_code, "SHELF_LIFE_BELOW_SAFETY_FLOOR")

    def test_trap26_optimistic_lock_rejects_stale_revision_update(self) -> None:
        """TRAP-26: Stale revision submission is rejected and never overwrites newer blacklist state."""
        gate = ColdChainBanGate(
            [BanEntry("LOT-A", "ING-A", "COLDCHAIN_EXCURSION", "initial")],
            revision=3,
            zone_policies=self.policies,
        )
        new_rev = gate.apply_ban_update(
            expected_revision=3,
            add_entries=[BanEntry("LOT-B", "ING-B", "SUPPLIER_RECALL", "fresh update")],
            updated_by="qa_lead",
        )
        self.assertEqual(new_rev, 4)

        with self.assertRaises(StaleRevisionError) as ctx:
            gate.apply_ban_update(
                expected_revision=3,
                remove_batch_ids=["LOT-B"],
                updated_by="stale_worker",
            )
        self.assertEqual(ctx.exception.error_code, "CONFLICT_STALE_REVISION")
        self.assertEqual(ctx.exception.expected_revision, 3)
        self.assertEqual(ctx.exception.current_revision, 4)
        # Verify newer revision state survived untouched
        active_ids = {e.batch_id for e in gate.active_entries()}
        self.assertIn("LOT-B", active_ids)

    def test_trap26_sqlite_repository_optimistic_lock_rejects_stale_writer(self) -> None:
        """TRAP-26: SQLite WAL blacklist repository enforces optimistic concurrency control."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo = FactoryStateRepository(Path(tmpdir) / "state.db")
            repo.seed_from_files(
                master_path=DATA_DIR / "ingredient_master.json",
                blacklist_path=DATA_DIR / "coldchain_blacklist.json",
                cooccur_path=DATA_DIR / "cooccur_baskets.json",
            )
            rev, _, _, _ = repo.load_blacklist_state()
            new_rev, _, entries = repo.update_blacklist_optimistic(
                expected_revision=rev,
                add_entries=[BanEntry("LOT-NEW-01", "ING-MILK-WHOLE", "MICROBIAL_HOLD", "batch hold")],
                updated_by="qa_night_shift",
            )
            self.assertEqual(new_rev, rev + 1)
            self.assertIn("LOT-NEW-01", {e.batch_id for e in entries})

            with self.assertRaises(StaleRevisionError):
                repo.update_blacklist_optimistic(
                    expected_revision=rev,
                    remove_batch_ids=["LOT-NEW-01"],
                    updated_by="stale_terminal",
                )
            check_rev, _, _, persisted = repo.load_blacklist_state()
            self.assertEqual(check_rev, new_rev)
            self.assertIn("LOT-NEW-01", {e.batch_id for e in persisted})

    def test_zero_stock_candidate_blocked(self) -> None:
        gate = ColdChainBanGate((), revision=1, zone_policies=self.policies)
        zero_lot = BatchCandidate(
            sku_id="ING-ZERO",
            batch_id="LOT-ZERO-01",
            name="零库存测试料",
            storage_zone="COOL_DRY_15_20C",
            base_unit="g",
            available_qty=Decimal("0.000"),
            remaining_shelf_hours=100,
            max_excursion_minutes=0,
        )
        decision = gate.evaluate_candidate(zero_lot)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "ZERO_AVAILABLE_STOCK")

    def test_blacklist_digest_changes_on_revision_increment(self) -> None:
        gate = ColdChainBanGate((), revision=1, zone_policies=self.policies)
        digest_v1 = gate.blacklist_digest()
        gate.apply_ban_update(
            expected_revision=1,
            add_entries=[BanEntry("LOT-X", "ING-X", "SUPPLIER_RECALL", "recall")],
        )
        self.assertNotEqual(digest_v1, gate.blacklist_digest())
        self.assertEqual(len(gate.revision_history()), 2)


if __name__ == "__main__":
    unittest.main()
