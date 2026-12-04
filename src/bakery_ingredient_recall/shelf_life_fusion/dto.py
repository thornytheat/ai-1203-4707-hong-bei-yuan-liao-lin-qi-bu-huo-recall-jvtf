from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Tuple

from bakery_ingredient_recall.coldchain_ban_gate import BanDecision


@dataclass(frozen=True, slots=True)
class FusionConfig:
    rrf_k: int = 30
    channel_weights: Mapping[str, float] = field(
        default_factory=lambda: {
            "bm25": 0.42,
            "vector": 0.34,
            "cooccur": 0.24,
        }
    )
    ips_eta: float = 0.65
    ips_min_propensity: float = 0.12
    quantile_blend: float = 0.35
    fefo_urgency_weight: float = 0.18
    fefo_window_hours: int = 168
    enable_ips_debiasing: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "rrf_k": self.rrf_k,
            "channel_weights": {k: round(float(v), 6) for k, v in sorted(self.channel_weights.items())},
            "ips_eta": round(self.ips_eta, 6),
            "ips_min_propensity": round(self.ips_min_propensity, 6),
            "quantile_blend": round(self.quantile_blend, 6),
            "fefo_urgency_weight": round(self.fefo_urgency_weight, 6),
            "fefo_window_hours": self.fefo_window_hours,
            "enable_ips_debiasing": self.enable_ips_debiasing,
        }


@dataclass(frozen=True, slots=True)
class ChannelContribution:
    channel: str
    raw_score: float
    channel_rank: int
    rrf_score: float
    quantile_score: float
    calibrated_score: float

    def to_dict(self) -> dict[str, object]:
        return {
            "channel": self.channel,
            "raw_score": round(self.raw_score, 6),
            "channel_rank": self.channel_rank,
            "rrf_score": round(self.rrf_score, 6),
            "quantile_score": round(self.quantile_score, 6),
            "calibrated_score": round(self.calibrated_score, 6),
        }


@dataclass(frozen=True, slots=True)
class FusedCandidate:
    sku_id: str
    batch_id: str
    name: str
    base_unit: str
    remaining_shelf_hours: int
    exposure_position: int
    ips_weight: float
    fefo_boost: float
    calibrated_channel_sum: float
    final_score: float
    rank: int
    channels: Tuple[ChannelContribution, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "sku_id": self.sku_id,
            "batch_id": self.batch_id,
            "name": self.name,
            "base_unit": self.base_unit,
            "remaining_shelf_hours": self.remaining_shelf_hours,
            "exposure_position": self.exposure_position,
            "ips_weight": round(self.ips_weight, 6),
            "fefo_boost": round(self.fefo_boost, 6),
            "calibrated_channel_sum": round(self.calibrated_channel_sum, 6),
            "final_score": round(self.final_score, 6),
            "rank": self.rank,
            "channels": [ch.to_dict() for ch in self.channels],
        }


@dataclass(frozen=True, slots=True)
class FusionOutcome:
    policy_hash: str
    blacklist_revision: int
    blacklist_digest: str
    batch_expiry_digest: str
    status: str
    candidates: Tuple[FusedCandidate, ...]
    blocked_batches: Tuple[BanDecision, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "policy_hash": self.policy_hash,
            "blacklist_revision": self.blacklist_revision,
            "blacklist_digest": self.blacklist_digest,
            "batch_expiry_digest": self.batch_expiry_digest,
            "status": self.status,
            "candidate_count": len(self.candidates),
            "blocked_count": len(self.blocked_batches),
            "candidates": [cand.to_dict() for cand in self.candidates],
            "blocked_batches": [dec.to_dict() for dec in self.blocked_batches],
        }
