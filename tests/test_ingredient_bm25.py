from __future__ import annotations

import json
import unittest
from pathlib import Path

from bakery_ingredient_recall.ingredient_bm25 import (
    Bm25Document,
    EmptyPositivePolicy,
    IngredientBm25Index,
    RecallStatus,
    compute_pr_auc,
    evaluate_retrieval_batch,
    tokenize_bakery_text,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestIngredientBm25(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        raw = json.loads((DATA_DIR / "ingredient_master.json").read_text(encoding="utf-8"))
        cls.docs = [Bm25Document.from_master_record(item) for item in raw]
        cls.index = IngredientBm25Index(cls.docs)

    def test_alias_and_craft_tag_retrieval_accuracy(self) -> None:
        outcome = self.index.search("发酵片油 开酥黄油 84%", top_k=5)
        self.assertEqual(outcome.status, RecallStatus.OK)
        self.assertGreaterEqual(len(outcome.hits), 2)
        top_skus = {hit.sku_id for hit in outcome.hits[:2]}
        self.assertIn("ING-BUTTER-84A", top_skus)
        self.assertIn("ING-BUTTER-84C", top_skus)

    def test_trap43_zero_hit_query_returns_explicit_empty_status(self) -> None:
        """TRAP-43: Zero-match queries never crash on division by zero and return EMPTY_CANDIDATES."""
        outcome = self.index.search("钛合金扳手", top_k=5)
        self.assertEqual(outcome.status, RecallStatus.EMPTY_CANDIDATES)
        self.assertEqual(outcome.hits, ())
        self.assertTrue(bool(outcome.empty_reason))

    def test_trap43_empty_query_and_empty_index_safe_states(self) -> None:
        """TRAP-43: Empty query and empty index return distinct explicit RecallStatus codes."""
        empty_q = self.index.search("   ", top_k=5)
        self.assertEqual(empty_q.status, RecallStatus.EMPTY_QUERY)
        empty_idx = IngredientBm25Index([])
        res = empty_idx.search("淡奶油", top_k=5)
        self.assertEqual(res.status, RecallStatus.EMPTY_INDEX)

    def test_trap43_all_negative_bucket_metrics_no_zero_division(self) -> None:
        """TRAP-43: All-negative evaluation bucket reports ALL_NEGATIVE_BUCKET and 0.0 PR-AUC without 0/0."""
        metrics = evaluate_retrieval_batch(
            relevant_by_query={"q1": [], "q2": []},
            predicted_by_query={
                "q1": [("ING-BUTTER-84A", 5.2), ("ING-CREAM-35A", 2.1)],
                "q2": [],
            },
            k=5,
        )
        self.assertTrue(metrics.all_negative_bucket)
        self.assertEqual(metrics.metric_status, "ALL_NEGATIVE_BUCKET")
        self.assertEqual(metrics.empty_positive_queries, 2)
        self.assertEqual(metrics.empty_hit_queries, 1)
        self.assertEqual(metrics.pr_auc, 0.0)
        self.assertEqual(metrics.mean_ndcg, 0.0)

    def test_trap43_partial_empty_positives_policy_and_pr_auc(self) -> None:
        """TRAP-43: Partial empty positives compute exact PR-AUC, macro/micro F1, and NDCG per policy."""
        rel = {
            "q_butter": ["ING-BUTTER-84A", "ING-BUTTER-84C"],
            "q_none": [],
        }
        preds = {
            "q_butter": [("ING-BUTTER-84A", 12.0), ("ING-FLOUR-T55", 4.0), ("ING-BUTTER-84C", 3.5)],
            "q_none": [("ING-SUGAR-FINE", 1.0)],
        }
        excluded = evaluate_retrieval_batch(rel, preds, k=3, empty_policy=EmptyPositivePolicy.EXCLUDE_FROM_MEAN)
        zeroed = evaluate_retrieval_batch(rel, preds, k=3, empty_policy=EmptyPositivePolicy.COUNT_AS_ZERO)
        self.assertEqual(excluded.empty_positive_queries, 1)
        self.assertGreater(excluded.mean_ndcg, zeroed.mean_ndcg)
        self.assertGreater(excluded.pr_auc, 0.5)
        pr_val, status = compute_pr_auc([(12.0, 1), (4.0, 0), (3.5, 1)])
        self.assertEqual(status, "OK")
        self.assertGreater(pr_val, 0.7)

    def test_tokenizer_splits_cjk_ngrams_and_percentages(self) -> None:
        tokens = tokenize_bakery_text("35.1% 动物稀奶油")
        self.assertIn("35.1%", tokens)
        self.assertIn("35.1", tokens)
        self.assertIn("稀奶", tokens)
        self.assertIn("奶油", tokens)


if __name__ == "__main__":
    unittest.main()
