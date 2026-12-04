from __future__ import annotations

import json
import math
import unittest
from decimal import Decimal, getcontext
from pathlib import Path

from bakery_ingredient_recall.recipe_vector_recall import (
    RecipeProfile,
    RecipeVectorConfig,
    RecipeVectorRetriever,
    VectorRecallError,
    masked_cosine_similarity,
    online_softmax,
    stable_logsumexp,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestRecipeVectorRecall(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        raw = json.loads((DATA_DIR / "ingredient_master.json").read_text(encoding="utf-8"))
        cls.profiles = [RecipeProfile.from_master_record(item) for item in raw]
        cls.retriever = RecipeVectorRetriever(cls.profiles, RecipeVectorConfig(temperature=1.25))

    def test_trap31_extreme_logits_logsumexp_and_online_softmax(self) -> None:
        """TRAP-31: Logits at +-500 produce finite LogSumExp/Softmax matching Decimal precision <1e-6."""
        logits = [-500.0, 499.0, 500.0, 500.5]
        lse = stable_logsumexp(logits)
        probs, log_z = online_softmax(logits, temperature=1.0)

        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(lse, log_z, places=10)
        self.assertAlmostEqual(sum(probs), 1.0, places=10)
        self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in probs))

        # High-precision Decimal reference using shifted exponents
        getcontext().prec = 50
        max_val = Decimal("500.5")
        exp_terms = [(Decimal(str(x)) - max_val).exp() for x in logits]
        ref_sum = sum(exp_terms)
        ref_lse = float(max_val + ref_sum.ln())
        ref_probs = [float(term / ref_sum) for term in exp_terms]
        self.assertLess(abs(lse - ref_lse), 1e-6)
        for actual, expected in zip(probs, ref_probs):
            self.assertLess(abs(actual - expected), 1e-6)

    def test_trap31_all_negative_extreme_underflow_stability(self) -> None:
        """TRAP-31: Deeply negative logits (-800..-798) avoid 0/0 underflow in online_softmax."""
        logits = [-800.0, -799.0, -798.0]
        probs, log_z = online_softmax(logits, temperature=1.0)
        self.assertTrue(math.isfinite(log_z))
        self.assertAlmostEqual(sum(probs), 1.0, places=10)
        self.assertGreater(probs[2], probs[1])
        self.assertGreater(probs[1], probs[0])

    def test_trap53_batch1_equals_mixed_length_batch8_with_padding(self) -> None:
        """TRAP-53: Single-item scoring matches dynamically padded batch=8 scoring within <1e-6."""
        queries = [
            RecipeProfile("Q-1", "Q", (0.84, 0.14, 0.01)),
            RecipeProfile("Q-2", "Q", (0.35, 0.58, 0.03, 0.04, 0.25)),
            RecipeProfile("Q-3", "Q", (0.04, 0.05, 0.24, 0.03, 0.55, 0.85, 0.15, 0.92)),
            RecipeProfile("Q-4", "Q", (0.02, 0.13, 0.12, 0.01)),
            RecipeProfile("Q-5", "Q", (0.33, 0.54, 0.07, 0.04, 0.68, 0.91)),
            RecipeProfile("Q-6", "Q", (0.42, 0.02, 0.09, 0.28, 0.60, 0.72, 0.25)),
            RecipeProfile("Q-7", "Q", (0.01, 0.70)),
            RecipeProfile("Q-8", "Q", (0.51, 0.05, 0.21, 0.04, 0.82, 0.60, 0.20, 0.00)),
        ]
        batch_out = self.retriever.score_batch(queries, top_k=10)
        self.assertEqual(batch_out.batch_size, 8)
        self.assertEqual(batch_out.padded_width, 8)

        for idx, query in enumerate(queries):
            single_out = self.retriever.score_single(query, top_k=10)
            batched = batch_out.outcomes[idx]
            self.assertEqual(single_out.valid_dims, batched.valid_dims)
            self.assertLess(abs(single_out.log_partition - batched.log_partition), 1e-6)
            self.assertEqual(
                [h.batch_id for h in single_out.hits],
                [h.batch_id for h in batched.hits],
            )
            for h_single, h_batch in zip(single_out.hits, batched.hits):
                self.assertLess(abs(h_single.cosine_score - h_batch.cosine_score), 1e-6)
                self.assertLess(abs(h_single.softmax_prob - h_batch.softmax_prob), 1e-6)

    def test_butter_profile_retrieves_high_butterfat_candidates_first(self) -> None:
        butter_q = RecipeProfile("Q-BUTTER", "Q", (0.84, 0.14, 0.01, 0.01, 0.80, 0.90, 0.35, 0.00))
        outcome = self.retriever.score_single(butter_q, top_k=3)
        self.assertEqual(outcome.status, "OK")
        top_skus = {hit.sku_id for hit in outcome.hits}
        self.assertIn("ING-BUTTER-84A", top_skus)
        self.assertIn("ING-BUTTER-84C", top_skus)

    def test_masked_cosine_ignores_sentinel_padded_slots(self) -> None:
        sim = masked_cosine_similarity(
            (0.8, 0.6, -999.0, -999.0),
            (True, True, False, False),
            (0.8, 0.6, 50.0, 100.0),
            (True, True, True, True),
        )
        self.assertAlmostEqual(sim, 1.0, places=9)

    def test_non_finite_and_invalid_temperature_rejected(self) -> None:
        with self.assertRaises(VectorRecallError) as temp_ctx:
            online_softmax([1.0, 2.0], temperature=0.0)
        self.assertEqual(temp_ctx.exception.error_code, "INVALID_TEMPERATURE")

        with self.assertRaises(VectorRecallError) as nan_ctx:
            stable_logsumexp([1.0, float("nan")])
        self.assertEqual(nan_ctx.exception.error_code, "NON_FINITE_VALUE")


if __name__ == "__main__":
    unittest.main()
