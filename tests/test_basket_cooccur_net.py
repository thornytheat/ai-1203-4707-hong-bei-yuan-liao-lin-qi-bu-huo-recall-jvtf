from __future__ import annotations

import json
import unittest
from pathlib import Path

from bakery_ingredient_recall.basket_cooccur_net import (
    BasketCooccurEngine,
    CooccurConfig,
    CooccurGraphCycleError,
    StaleCacheRejectedError,
    validate_derivation_dag,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestBasketCooccurNet(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        raw = json.loads((DATA_DIR / "cooccur_baskets.json").read_text(encoding="utf-8"))
        cls.baskets = raw["baskets"]
        cls.edges = [tuple(edge) for edge in raw["derivation_edges"]]

    def test_companion_recall_returns_relevant_bakery_auxiliaries(self) -> None:
        engine = BasketCooccurEngine(self.baskets, self.edges)
        first = engine.recall_companions(["ING-BUTTER-84A"], top_k=5)
        self.assertEqual(first.status, "OK")
        self.assertFalse(first.served_from_cache)
        hit_skus = {h.sku_id for h in first.hits}
        self.assertIn("ING-FLOUR-T55", hit_skus)
        self.assertIn("ING-YEAST-FRESH", hit_skus)

        second = engine.recall_companions(["ING-BUTTER-84A"], top_k=5)
        self.assertTrue(second.served_from_cache)
        self.assertEqual(first.hits, second.hits)

    def test_trap54_cycle_in_derivation_dag_rejected_with_path(self) -> None:
        """TRAP-54: Cyclic derivation graph is detected and rejected with explicit cycle path."""
        cyclic_edges = [
            ("ING-BUTTER-84A", "ING-FLOUR-T55"),
            ("ING-FLOUR-T55", "ING-YEAST-FRESH"),
            ("ING-YEAST-FRESH", "ING-BUTTER-84A"),
        ]
        with self.assertRaises(CooccurGraphCycleError) as ctx:
            validate_derivation_dag(cyclic_edges)
        self.assertEqual(ctx.exception.error_code, "COOCCUR_GRAPH_CYCLE")
        self.assertGreaterEqual(len(ctx.exception.cycle_nodes), 4)
        self.assertEqual(ctx.exception.cycle_nodes[0], ctx.exception.cycle_nodes[-1])

    def test_trap54_config_change_invalidates_stale_cache_and_recomputes(self) -> None:
        """TRAP-54: Changing any co-occurrence hyperparameter changes cache key and invalidates stale cache."""
        engine = BasketCooccurEngine(
            self.baskets,
            self.edges,
            config=CooccurConfig(min_support=2, max_hops=2, hop_decay=0.55),
        )
        old_envelope = engine.export_cache_envelope()
        old_key = old_envelope["cache_key"]
        _ = engine.recall_companions(["ING-CREAM-35A"], top_k=5)
        self.assertEqual(engine.telemetry().build_count, 1)

        # Mutate hop_decay hyperparameter
        tel = engine.update_config(CooccurConfig(min_support=2, max_hops=2, hop_decay=0.25))
        self.assertNotEqual(tel.active_cache_key, old_key)
        self.assertEqual(tel.invalidations, 1)

        with self.assertRaises(StaleCacheRejectedError) as stale_ctx:
            engine.verify_cached_artifact(old_envelope)
        self.assertEqual(stale_ctx.exception.error_code, "STALE_CACHE_REJECTED")

        recomputed = engine.recall_companions(["ING-CREAM-35A"], top_k=5)
        self.assertFalse(recomputed.served_from_cache)
        self.assertEqual(engine.telemetry().build_count, 2)

    def test_trap54_upstream_basket_change_invalidates_cache(self) -> None:
        """TRAP-54: Updating upstream basket digest forces cache invalidation and rebuild."""
        engine = BasketCooccurEngine(self.baskets, self.edges)
        _ = engine.recall_companions(["ING-CHEESE-CR"], top_k=5)
        key_before = engine.active_cache_key

        extended = list(self.baskets) + [
            ["ING-CHEESE-CR", "ING-MATCHA-UJI", "ING-ALMOND-POW"],
            ["ING-CHEESE-CR", "ING-MATCHA-UJI", "ING-ALMOND-POW"],
        ]
        tel = engine.update_upstream(extended, self.edges)
        self.assertNotEqual(tel.active_cache_key, key_before)
        self.assertEqual(tel.invalidations, 1)
        after = engine.recall_companions(["ING-CHEESE-CR"], top_k=6)
        self.assertFalse(after.served_from_cache)
        self.assertIn("ING-MATCHA-UJI", {h.sku_id for h in after.hits})

    def test_self_loop_rejected_by_dag_validator(self) -> None:
        with self.assertRaises(CooccurGraphCycleError):
            validate_derivation_dag([("ING-CREAM-35A", "ING-CREAM-35A")])

    def test_empty_seed_list_returns_empty_seeds_status(self) -> None:
        engine = BasketCooccurEngine(self.baskets, self.edges)
        res = engine.recall_companions([], top_k=5)
        self.assertEqual(res.status, "EMPTY_SEEDS")
        self.assertEqual(res.hits, ())


if __name__ == "__main__":
    unittest.main()
