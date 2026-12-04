from __future__ import annotations

import hashlib
import json
import math
from typing import Mapping, Sequence

from bakery_ingredient_recall.basket_cooccur_net import CooccurHit
from bakery_ingredient_recall.coldchain_ban_gate import BatchCandidate, ColdChainBanGate
from bakery_ingredient_recall.ingredient_bm25 import Bm25Hit
from bakery_ingredient_recall.recipe_vector_recall import VectorHit

from .dto import ChannelContribution, FusedCandidate, FusionConfig, FusionOutcome


def empirical_quantile_scores(ranked_items: Sequence[tuple[str, float]]) -> dict[str, tuple[int, float, float]]:
    if not ranked_items:
        return {}
    ordered = sorted(ranked_items, key=lambda pair: (-pair[1], pair[0]))
    total = len(ordered)
    result: dict[str, tuple[int, float, float]] = {}
    for rank_idx, (key, raw_score) in enumerate(ordered, start=1):
        quantile = (total - rank_idx + 1) / total
        result[key] = (rank_idx, raw_score, quantile)
    return result


def compute_ips_weight(
    exposure_position: int,
    *,
    eta: float = 0.65,
    min_propensity: float = 0.12,
) -> float:
    pos = max(1, int(exposure_position))
    propensity = max(min_propensity, 1.0 / (pos ** eta))
    raw_inverse = 1.0 / propensity
    # Log-damped IPS multiplier preserves monotonic debiasing without runaway variance
    return 1.0 + 0.35 * math.log1p(raw_inverse - 1.0)


def naive_linear_fusion_order(
    channel_scores: Mapping[str, Mapping[str, float]],
) -> list[str]:
    totals: dict[str, float] = {}
    for score_map in channel_scores.values():
        for key, value in score_map.items():
            totals[key] = totals.get(key, 0.0) + float(value)
    return sorted(totals.keys(), key=lambda key: (-totals[key], key))


def compute_tail_recall_rate(
    ranked_candidates: Sequence[FusedCandidate],
    tail_sku_ids: set[str],
    *,
    top_k: int = 3,
) -> float:
    if not tail_sku_ids or top_k <= 0:
        return 0.0
    top_slice = {cand.sku_id for cand in ranked_candidates[:top_k]}
    return len(top_slice & tail_sku_ids) / len(tail_sku_ids)


class ShelfLifeFusionEngine:
    def __init__(self, config: FusionConfig | None = None) -> None:
        self.config = config or FusionConfig()
        self._policy_hash = hashlib.sha256(
            json.dumps(self.config.to_dict(), ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    @property
    def policy_hash(self) -> str:
        return self._policy_hash

    def _compute_fefo_boost(self, remaining_shelf_hours: int) -> float:
        window = max(1, int(self.config.fefo_window_hours))
        clamped = max(0.0, min(float(remaining_shelf_hours), float(window)))
        urgency_ratio = 1.0 - (clamped / window)
        return self.config.fefo_urgency_weight * urgency_ratio

    def fuse(
        self,
        *,
        catalog_batches: Sequence[BatchCandidate],
        ban_gate: ColdChainBanGate,
        bm25_hits: Sequence[Bm25Hit] = (),
        vector_hits: Sequence[VectorHit] = (),
        cooccur_hits: Sequence[CooccurHit] = (),
        top_k: int = 10,
    ) -> FusionOutcome:
        ban_report = ban_gate.filter_candidates(catalog_batches)
        allowed_by_batch: dict[str, BatchCandidate] = {
            cand.batch_id: cand for cand in ban_report.allowed_batches
        }
        allowed_batches_by_sku: dict[str, list[BatchCandidate]] = {}
        for cand in ban_report.allowed_batches:
            allowed_batches_by_sku.setdefault(cand.sku_id, []).append(cand)

        if not allowed_by_batch:
            return FusionOutcome(
                policy_hash=self._policy_hash,
                blacklist_revision=ban_report.blacklist_revision,
                blacklist_digest=ban_report.blacklist_digest,
                batch_expiry_digest=ban_report.batch_expiry_digest,
                status="ALL_CANDIDATES_BLOCKED",
                candidates=(),
                blocked_batches=ban_report.blocked_decisions,
            )

        bm25_filtered: dict[str, float] = {}
        for hit in bm25_hits:
            if hit.batch_id in allowed_by_batch:
                bm25_filtered[hit.batch_id] = max(bm25_filtered.get(hit.batch_id, -math.inf), hit.score)

        vector_filtered: dict[str, float] = {}
        for hit in vector_hits:
            if hit.batch_id in allowed_by_batch:
                vector_filtered[hit.batch_id] = max(
                    vector_filtered.get(hit.batch_id, -math.inf),
                    hit.softmax_prob,
                )

        cooccur_filtered: dict[str, float] = {}
        for hit in cooccur_hits:
            for batch in allowed_batches_by_sku.get(hit.sku_id, ()):
                cooccur_filtered[batch.batch_id] = max(
                    cooccur_filtered.get(batch.batch_id, -math.inf),
                    hit.score,
                )

        channel_maps: dict[str, dict[str, float]] = {
            "bm25": bm25_filtered,
            "vector": vector_filtered,
            "cooccur": cooccur_filtered,
        }

        calibrated_tables: dict[str, dict[str, tuple[int, float, float]]] = {
            ch_name: empirical_quantile_scores(list(score_map.items()))
            for ch_name, score_map in channel_maps.items()
        }

        candidate_batch_ids = sorted(
            set(bm25_filtered) | set(vector_filtered) | set(cooccur_filtered)
        )
        if not candidate_batch_ids:
            return FusionOutcome(
                policy_hash=self._policy_hash,
                blacklist_revision=ban_report.blacklist_revision,
                blacklist_digest=ban_report.blacklist_digest,
                batch_expiry_digest=ban_report.batch_expiry_digest,
                status="EMPTY_RECALL_AFTER_BAN_FILTER",
                candidates=(),
                blocked_batches=ban_report.blocked_decisions,
            )

        rrf_k = max(1, int(self.config.rrf_k))
        max_rrf = 1.0 / (rrf_k + 1.0)
        q_blend = max(0.0, min(1.0, float(self.config.quantile_blend)))

        scored_rows: list[tuple[float, int, str, FusedCandidate]] = []
        for batch_id in candidate_batch_ids:
            batch = allowed_by_batch[batch_id]
            contribs: list[ChannelContribution] = []
            weighted_sum = 0.0
            for ch_name in ("bm25", "vector", "cooccur"):
                entry = calibrated_tables[ch_name].get(batch_id)
                if entry is None:
                    continue
                rank_in_ch, raw_score, q_score = entry
                rrf_raw = 1.0 / (rrf_k + rank_in_ch)
                rrf_norm = rrf_raw / max_rrf
                calibrated = (1.0 - q_blend) * rrf_norm + q_blend * q_score
                ch_weight = float(self.config.channel_weights.get(ch_name, 0.0))
                weighted_sum += ch_weight * calibrated
                contribs.append(
                    ChannelContribution(
                        channel=ch_name,
                        raw_score=raw_score,
                        channel_rank=rank_in_ch,
                        rrf_score=rrf_raw,
                        quantile_score=q_score,
                        calibrated_score=calibrated,
                    )
                )

            ips_mult = (
                compute_ips_weight(
                    batch.exposure_position,
                    eta=self.config.ips_eta,
                    min_propensity=self.config.ips_min_propensity,
                )
                if self.config.enable_ips_debiasing
                else 1.0
            )
            fefo_boost = self._compute_fefo_boost(batch.remaining_shelf_hours)
            final_score = weighted_sum * ips_mult + fefo_boost
            draft = FusedCandidate(
                sku_id=batch.sku_id,
                batch_id=batch.batch_id,
                name=batch.name,
                base_unit=batch.base_unit,
                remaining_shelf_hours=batch.remaining_shelf_hours,
                exposure_position=batch.exposure_position,
                ips_weight=ips_mult,
                fefo_boost=fefo_boost,
                calibrated_channel_sum=weighted_sum,
                final_score=final_score,
                rank=0,
                channels=tuple(contribs),
            )
            scored_rows.append((final_score, -batch.remaining_shelf_hours, batch.batch_id, draft))

        scored_rows.sort(key=lambda row: (-row[0], -row[1], row[2]))
        final_candidates = tuple(
            FusedCandidate(
                sku_id=row[3].sku_id,
                batch_id=row[3].batch_id,
                name=row[3].name,
                base_unit=row[3].base_unit,
                remaining_shelf_hours=row[3].remaining_shelf_hours,
                exposure_position=row[3].exposure_position,
                ips_weight=row[3].ips_weight,
                fefo_boost=row[3].fefo_boost,
                calibrated_channel_sum=row[3].calibrated_channel_sum,
                final_score=row[3].final_score,
                rank=idx,
                channels=row[3].channels,
            )
            for idx, row in enumerate(scored_rows[: max(top_k, 0)], start=1)
        )

        return FusionOutcome(
            policy_hash=self._policy_hash,
            blacklist_revision=ban_report.blacklist_revision,
            blacklist_digest=ban_report.blacklist_digest,
            batch_expiry_digest=ban_report.batch_expiry_digest,
            status="OK",
            candidates=final_candidates,
            blocked_batches=ban_report.blocked_decisions,
        )
