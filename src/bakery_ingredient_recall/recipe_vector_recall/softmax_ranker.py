from __future__ import annotations

import math
from typing import Sequence

from bakery_ingredient_recall.bakery_demand_norm import normalize_query_text

from .dto import (
    BatchVectorOutcome,
    RecipeProfile,
    RecipeVectorConfig,
    VectorHit,
    VectorRecallError,
    VectorRecallOutcome,
)


def _validate_finite(values: Sequence[float], label: str) -> None:
    for idx, val in enumerate(values):
        if math.isnan(val) or math.isinf(val):
            raise VectorRecallError(
                "NON_FINITE_VALUE",
                f"{label}[{idx}] is non-finite ({val})",
            )


def stable_logsumexp(logits: Sequence[float]) -> float:
    if not logits:
        raise VectorRecallError("EMPTY_LOGITS", "Cannot compute logsumexp over empty logits")
    _validate_finite(logits, "logits")

    running_max = -math.inf
    running_sum = 0.0
    for val in logits:
        if val > running_max:
            if running_max == -math.inf:
                running_sum = 1.0
            else:
                running_sum = running_sum * math.exp(running_max - val) + 1.0
            running_max = val
        else:
            running_sum += math.exp(val - running_max)
    return running_max + math.log(running_sum)


def online_softmax(logits: Sequence[float], *, temperature: float = 1.0) -> tuple[tuple[float, ...], float]:
    if not logits:
        raise VectorRecallError("EMPTY_LOGITS", "Cannot compute softmax over empty logits")
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise VectorRecallError("INVALID_TEMPERATURE", f"Temperature must be positive finite, got {temperature}")
    _validate_finite(logits, "logits")

    scaled = [float(val) / temperature for val in logits]
    running_max = -math.inf
    running_sum = 0.0
    for val in scaled:
        if val > running_max:
            if running_max == -math.inf:
                running_sum = 1.0
            else:
                running_sum = running_sum * math.exp(running_max - val) + 1.0
            running_max = val
        else:
            running_sum += math.exp(val - running_max)

    log_z = running_max + math.log(running_sum)
    probs = tuple(math.exp(val - log_z) for val in scaled)
    return probs, log_z


def pad_profiles_with_mask(
    profiles: Sequence[RecipeProfile],
    *,
    pad_sentinel: float = -999.0,
) -> tuple[list[tuple[float, ...]], list[tuple[bool, ...]], int]:
    if not profiles:
        return [], [], 0
    max_width = max(len(prof.values) for prof in profiles)
    padded_vectors: list[tuple[float, ...]] = []
    padded_masks: list[tuple[bool, ...]] = []
    for prof in profiles:
        eff_mask = prof.effective_mask()
        pad_len = max_width - len(prof.values)
        padded_vectors.append(prof.values + (pad_sentinel,) * pad_len)
        padded_masks.append(eff_mask + (False,) * pad_len)
    return padded_vectors, padded_masks, max_width


def masked_cosine_similarity(
    left_values: Sequence[float],
    left_mask: Sequence[bool],
    right_values: Sequence[float],
    right_mask: Sequence[bool],
    *,
    eps: float = 1e-12,
) -> float:
    shared_len = min(len(left_values), len(right_values), len(left_mask), len(right_mask))
    if shared_len == 0:
        return 0.0

    dot_val = 0.0
    left_sq = 0.0
    right_sq = 0.0
    active_count = 0
    for idx in range(shared_len):
        if not (left_mask[idx] and right_mask[idx]):
            continue
        lv = float(left_values[idx])
        rv = float(right_values[idx])
        if not (math.isfinite(lv) and math.isfinite(rv)):
            raise VectorRecallError("NON_FINITE_FEATURE", f"Non-finite vector entry at dim {idx}")
        dot_val += lv * rv
        left_sq += lv * lv
        right_sq += rv * rv
        active_count += 1

    if active_count == 0 or left_sq <= eps or right_sq <= eps:
        return 0.0
    cosine = dot_val / (math.sqrt(left_sq) * math.sqrt(right_sq))
    return max(-1.0, min(1.0, cosine))


def _masked_sample_normalize(
    values: Sequence[float],
    mask: Sequence[bool],
    *,
    eps: float = 1e-12,
) -> tuple[tuple[float, ...], int]:
    valid_sq = 0.0
    valid_count = 0
    for idx, flag in enumerate(mask):
        if flag:
            val = float(values[idx])
            if not math.isfinite(val):
                raise VectorRecallError("NON_FINITE_FEATURE", f"Non-finite entry at index {idx}")
            valid_sq += val * val
            valid_count += 1

    if valid_count == 0 or valid_sq <= eps:
        return tuple(0.0 for _ in values), valid_count

    inv_norm = 1.0 / math.sqrt(valid_sq)
    normalized = tuple((float(values[idx]) * inv_norm) if mask[idx] else 0.0 for idx in range(len(values)))
    return normalized, valid_count


class RecipeVectorRetriever:
    def __init__(
        self,
        catalog_profiles: Sequence[RecipeProfile],
        config: RecipeVectorConfig | None = None,
    ) -> None:
        self.config = config or RecipeVectorConfig()
        self._catalog: list[RecipeProfile] = list(catalog_profiles)

    @property
    def catalog_size(self) -> int:
        return len(self._catalog)

    def _score_masked_row(
        self,
        query_id: str,
        padded_vec: Sequence[float],
        valid_mask: Sequence[bool],
        *,
        top_k: int,
    ) -> VectorRecallOutcome:
        clean_qid = normalize_query_text(query_id) or query_id
        if not self._catalog:
            return VectorRecallOutcome(
                query_id=clean_qid,
                valid_dims=sum(1 for flag in valid_mask if flag),
                log_partition=0.0,
                hits=(),
                status="EMPTY_CATALOG",
            )

        norm_query, valid_dims = _masked_sample_normalize(
            padded_vec,
            valid_mask,
            eps=self.config.eps,
        )
        if valid_dims == 0:
            return VectorRecallOutcome(
                query_id=clean_qid,
                valid_dims=0,
                log_partition=0.0,
                hits=(),
                status="EMPTY_VALID_FEATURES",
            )

        raw_cosines: list[float] = []
        raw_logits: list[float] = []
        for item in self._catalog:
            item_mask = item.effective_mask()
            cos_sim = masked_cosine_similarity(
                norm_query,
                valid_mask,
                item.values,
                item_mask,
                eps=self.config.eps,
            )
            raw_cosines.append(cos_sim)
            raw_logits.append(cos_sim * self.config.logit_scale)

        probs, log_z = online_softmax(raw_logits, temperature=self.config.temperature)
        ranked_indices = sorted(
            range(len(self._catalog)),
            key=lambda idx: (-probs[idx], -raw_cosines[idx], self._catalog[idx].sku_id, self._catalog[idx].batch_id),
        )[: max(top_k, 0)]

        hits = tuple(
            VectorHit(
                sku_id=self._catalog[idx].sku_id,
                batch_id=self._catalog[idx].batch_id,
                cosine_score=raw_cosines[idx],
                scaled_logit=raw_logits[idx],
                softmax_prob=probs[idx],
                rank=rank_pos,
            )
            for rank_pos, idx in enumerate(ranked_indices, start=1)
        )
        return VectorRecallOutcome(
            query_id=clean_qid,
            valid_dims=valid_dims,
            log_partition=log_z,
            hits=hits,
            status="OK",
        )

    def score_single(self, query_profile: RecipeProfile, *, top_k: int = 10) -> VectorRecallOutcome:
        return self._score_masked_row(
            query_profile.sku_id,
            query_profile.values,
            query_profile.effective_mask(),
            top_k=top_k,
        )

    def score_batch(self, query_profiles: Sequence[RecipeProfile], *, top_k: int = 10) -> BatchVectorOutcome:
        padded_vecs, padded_masks, width = pad_profiles_with_mask(
            query_profiles,
            pad_sentinel=self.config.pad_sentinel,
        )
        outcomes = tuple(
            self._score_masked_row(
                prof.sku_id,
                padded_vecs[idx],
                padded_masks[idx],
                top_k=top_k,
            )
            for idx, prof in enumerate(query_profiles)
        )
        return BatchVectorOutcome(
            batch_size=len(query_profiles),
            padded_width=width,
            outcomes=outcomes,
        )
