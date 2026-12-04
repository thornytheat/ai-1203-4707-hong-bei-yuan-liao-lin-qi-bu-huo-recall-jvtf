from __future__ import annotations

import json
import unittest
from decimal import Decimal
from pathlib import Path

from bakery_ingredient_recall.basket_cooccur_net import CooccurHit
from bakery_ingredient_recall.coldchain_ban_gate import (
    BanEntry,
    BatchCandidate,
    ColdChainBanGate,
    load_storage_policies,
)
from bakery_ingredient_recall.ingredient_bm25 import Bm25Hit
from bakery_ingredient_recall.recipe_vector_recall import VectorHit
from bakery_ingredient_recall.shelf_life_fusion import (
    FusionConfig,
    ShelfLifeFusionEngine,
    compute_ips_weight,
    compute_tail_recall_rate,
    naive_linear_fusion_order,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"
CFG_DIR = Path(__file__).resolve().parents[1] / "configs"


class TestShelfLifeFusion(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        raw = json.loads((DATA_DIR / "ingredient_master.json").read_text(encoding="utf-8"))
        rules = json.loads((CFG_DIR / "coldchain_rules.json").read_text(encoding="utf-8"))
        cls.policies = load_storage_policies(rules)
        cls.candidates = [BatchCandidate.from_master_record(item) for item in raw]
        ban_doc = json.loads((DATA_DIR / "coldchain_blacklist.json").read_text(encoding="utf-8"))
        cls.ban_gate = ColdChainBanGate(
            [BanEntry.from_mapping(e) for e in ban_doc["entries"]],
            revision=ban_doc["revision"],
            zone_policies=cls.policies,
        )

    def test_trap50_channel_scale_invariance_under_1000x_bm25_multiplier(self) -> None:
        """TRAP-50: Multiplying BM25 raw scores by 1000x leaves calibrated RRF+quantile ranking unchanged."""
        bm25_base = [
            Bm25Hit("ING-BUTTER-84A", "LOT-20261203-B01", 14.2, ("黄油",), 1),
            Bm25Hit("ING-BUTTER-84C", "LOT-20261204-B14", 11.8, ("黄油",), 2),
            Bm25Hit("ING-FLOUR-T55", "LOT-20261120-F02", 6.5, ("可颂",), 3),
        ]
        bm25_scaled = [
            Bm25Hit(h.sku_id, h.batch_id, h.score * 1000.0, h.matched_terms, h.rank)
            for h in bm25_base
        ]
        vec_hits = [
            VectorHit("ING-BUTTER-84C", "LOT-20261204-B14", 0.99, 3.96, 0.52, 1),
            VectorHit("ING-BUTTER-84A", "LOT-20261203-B01", 0.97, 3.88, 0.44, 2),
            VectorHit("ING-FLOUR-T55", "LOT-20261120-F02", 0.45, 1.80, 0.04, 3),
        ]
        co_hits = [
            CooccurHit("ING-BUTTER-84C", 2.4, 3, 1, ("ING-BUTTER-84A", "ING-BUTTER-84C"), 1),
            CooccurHit("ING-FLOUR-T55", 1.9, 4, 1, ("ING-BUTTER-84A", "ING-FLOUR-T55"), 2),
        ]

        engine = ShelfLifeFusionEngine(FusionConfig())
        out_base = engine.fuse(
            catalog_batches=self.candidates,
            ban_gate=self.ban_gate,
            bm25_hits=bm25_base,
            vector_hits=vec_hits,
            cooccur_hits=co_hits,
            top_k=5,
        )
        out_scaled = engine.fuse(
            catalog_batches=self.candidates,
            ban_gate=self.ban_gate,
            bm25_hits=bm25_scaled,
            vector_hits=vec_hits,
            cooccur_hits=co_hits,
            top_k=5,
        )
        self.assertEqual(
            [c.batch_id for c in out_base.candidates],
            [c.batch_id for c in out_scaled.candidates],
        )
        for left, right in zip(out_base.candidates, out_scaled.candidates):
            self.assertAlmostEqual(left.final_score, right.final_score, places=10)

        # Confirm naive linear sum IS distorted by scale differences
        naive_order = naive_linear_fusion_order(
            {
                "bm25": {h.batch_id: h.score for h in bm25_scaled},
                "vector": {h.batch_id: h.softmax_prob for h in vec_hits},
            }
        )
        self.assertEqual(naive_order[0], "LOT-20261203-B01")

    def test_trap50_ips_debiasing_lifts_underexposed_tail_candidates(self) -> None:
        """TRAP-50: IPS inverse-propensity debiasing promotes high-quality tail candidates."""
        head_lot = BatchCandidate(
            "ING-HEAD", "LOT-HEAD", "高曝光首屏料", "CHILLED_2_6C", "g", Decimal("10000"), 60, 5, exposure_position=1
        )
        tail_lot = BatchCandidate(
            "ING-TAIL", "LOT-TAIL", "尾部高质料", "CHILLED_2_6C", "g", Decimal("10000"), 60, 5, exposure_position=9
        )
        gate = ColdChainBanGate((), revision=1, zone_policies=self.policies)
        bm25 = [
            Bm25Hit("ING-HEAD", "LOT-HEAD", 10.0, ("奶油",), 1),
            Bm25Hit("ING-TAIL", "LOT-TAIL", 9.6, ("奶油",), 2),
        ]
        vec = [
            VectorHit("ING-TAIL", "LOT-TAIL", 0.96, 3.84, 0.51, 1),
            VectorHit("ING-HEAD", "LOT-HEAD", 0.95, 3.80, 0.49, 2),
        ]

        no_ips = ShelfLifeFusionEngine(FusionConfig(enable_ips_debiasing=False, fefo_urgency_weight=0.0))
        with_ips = ShelfLifeFusionEngine(FusionConfig(enable_ips_debiasing=True, fefo_urgency_weight=0.0))

        res_no_ips = no_ips.fuse(catalog_batches=[head_lot, tail_lot], ban_gate=gate, bm25_hits=bm25, vector_hits=vec)
        res_ips = with_ips.fuse(catalog_batches=[head_lot, tail_lot], ban_gate=gate, bm25_hits=bm25, vector_hits=vec)

        self.assertEqual(res_no_ips.candidates[0].sku_id, "ING-HEAD")
        self.assertEqual(res_ips.candidates[0].sku_id, "ING-TAIL")
        self.assertGreater(
            compute_tail_recall_rate(res_ips.candidates, {"ING-TAIL"}, top_k=1),
            compute_tail_recall_rate(res_no_ips.candidates, {"ING-TAIL"}, top_k=1),
        )

    def test_banned_batches_strictly_excluded_even_with_top_raw_scores(self) -> None:
        bm25 = [
            Bm25Hit("ING-BUTTER-82B", "LOT-20261202-B09", 99.0, ("黄油",), 1),
            Bm25Hit("ING-CREAM-38B", "LOT-20261201-C12", 98.0, ("奶油",), 2),
            Bm25Hit("ING-BUTTER-84A", "LOT-20261203-B01", 12.0, ("黄油",), 3),
        ]
        engine = ShelfLifeFusionEngine(FusionConfig())
        outcome = engine.fuse(catalog_batches=self.candidates, ban_gate=self.ban_gate, bm25_hits=bm25)
        result_batches = {c.batch_id for c in outcome.candidates}
        self.assertNotIn("LOT-20261202-B09", result_batches)
        self.assertNotIn("LOT-20261201-C12", result_batches)
        self.assertIn("LOT-20261203-B01", result_batches)
        self.assertGreaterEqual(len(outcome.blocked_batches), 2)

    def test_fefo_prioritizes_safe_near_expiry_lot_over_distant_lot(self) -> None:
        near_safe = BatchCandidate(
            "ING-A", "LOT-NEAR", "临期安全批", "CHILLED_2_6C", "g", Decimal("5000"), 30, 5, exposure_position=2
        )
        far_safe = BatchCandidate(
            "ING-B", "LOT-FAR", "远期安全批", "CHILLED_2_6C", "g", Decimal("5000"), 160, 5, exposure_position=2
        )
        gate = ColdChainBanGate((), revision=1, zone_policies=self.policies)
        bm25 = [
            Bm25Hit("ING-A", "LOT-NEAR", 10.0, ("黄油",), 1),
            Bm25Hit("ING-B", "LOT-FAR", 10.0, ("黄油",), 1),
        ]
        engine = ShelfLifeFusionEngine(FusionConfig(enable_ips_debiasing=False, fefo_urgency_weight=0.25))
        res = engine.fuse(catalog_batches=[far_safe, near_safe], ban_gate=gate, bm25_hits=bm25)
        self.assertEqual(res.candidates[0].batch_id, "LOT-NEAR")
        self.assertGreater(res.candidates[0].fefo_boost, res.candidates[1].fefo_boost)

    def test_empty_recall_after_ban_filter_returns_safe_status(self) -> None:
        bm25 = [Bm25Hit("ING-BUTTER-82B", "LOT-20261202-B09", 50.0, ("黄油",), 1)]
        engine = ShelfLifeFusionEngine(FusionConfig())
        outcome = engine.fuse(catalog_batches=self.candidates, ban_gate=self.ban_gate, bm25_hits=bm25)
        self.assertEqual(outcome.status, "EMPTY_RECALL_AFTER_BAN_FILTER")
        self.assertEqual(outcome.candidates, ())

    def test_ips_weight_increases_monotonically_with_position(self) -> None:
        w1 = compute_ips_weight(1)
        w4 = compute_ips_weight(4)
        w10 = compute_ips_weight(10)
        self.assertAlmostEqual(w1, 1.0, places=9)
        self.assertGreater(w4, w1)
        self.assertGreater(w10, w4)


if __name__ == "__main__":
    unittest.main()
