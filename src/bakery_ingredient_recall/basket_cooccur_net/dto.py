from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple


class CooccurError(ValueError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error_code": self.error_code, "message": self.message}


class CooccurGraphCycleError(CooccurError):
    def __init__(self, cycle_nodes: Tuple[str, ...]) -> None:
        cycle_path = " -> ".join(cycle_nodes)
        super().__init__(
            "COOCCUR_GRAPH_CYCLE",
            f"Cyclic ingredient derivation detected: {cycle_path}",
        )
        self.cycle_nodes = cycle_nodes


class StaleCacheRejectedError(CooccurError):
    def __init__(self, expected_key: str, provided_key: str) -> None:
        super().__init__(
            "STALE_CACHE_REJECTED",
            f"Cached co-occurrence artifact '{provided_key[:12]}' does not match active key '{expected_key[:12]}'",
        )
        self.expected_key = expected_key
        self.provided_key = provided_key


@dataclass(frozen=True, slots=True)
class CooccurConfig:
    min_support: int = 2
    max_hops: int = 2
    hop_decay: float = 0.55
    pmi_floor: float = 0.05

    def to_dict(self) -> dict[str, object]:
        return {
            "min_support": self.min_support,
            "max_hops": self.max_hops,
            "hop_decay": round(self.hop_decay, 6),
            "pmi_floor": round(self.pmi_floor, 6),
        }


@dataclass(frozen=True, slots=True)
class CacheTelemetry:
    active_cache_key: str
    code_version: str
    config_hash: str
    upstream_digest: str
    build_count: int
    cache_hits: int
    invalidations: int
    stale_rejections: int

    def to_dict(self) -> dict[str, object]:
        return {
            "active_cache_key": self.active_cache_key,
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "upstream_digest": self.upstream_digest,
            "build_count": self.build_count,
            "cache_hits": self.cache_hits,
            "invalidations": self.invalidations,
            "stale_rejections": self.stale_rejections,
        }


@dataclass(frozen=True, slots=True)
class CooccurHit:
    sku_id: str
    score: float
    support: int
    hops: int
    via_path: Tuple[str, ...]
    rank: int

    def to_dict(self) -> dict[str, object]:
        return {
            "sku_id": self.sku_id,
            "score": round(self.score, 6),
            "support": self.support,
            "hops": self.hops,
            "via_path": list(self.via_path),
            "rank": self.rank,
        }


@dataclass(frozen=True, slots=True)
class CooccurOutcome:
    seed_skus: Tuple[str, ...]
    cache_key: str
    served_from_cache: bool
    hits: Tuple[CooccurHit, ...]
    status: str = "OK"

    def to_dict(self) -> dict[str, object]:
        return {
            "seed_skus": list(self.seed_skus),
            "cache_key": self.cache_key,
            "served_from_cache": self.served_from_cache,
            "status": self.status,
            "hit_count": len(self.hits),
            "hits": [hit.to_dict() for hit in self.hits],
        }
