from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Tuple


class RecallStatus(str, Enum):
    OK = "OK"
    EMPTY_QUERY = "EMPTY_QUERY"
    EMPTY_CANDIDATES = "EMPTY_CANDIDATES"
    EMPTY_INDEX = "EMPTY_INDEX"


class EmptyPositivePolicy(str, Enum):
    EXCLUDE_FROM_MEAN = "EXCLUDE_FROM_MEAN"
    COUNT_AS_ZERO = "COUNT_AS_ZERO"


@dataclass(frozen=True, slots=True)
class Bm25Config:
    k1: float = 1.4
    b: float = 0.72
    field_boosts: Mapping[str, float] = field(
        default_factory=lambda: {
            "name": 3.0,
            "aliases": 2.2,
            "category": 1.4,
            "craft_tags": 1.8,
        }
    )


@dataclass(frozen=True, slots=True)
class Bm25Document:
    sku_id: str
    batch_id: str
    name: str
    aliases: Tuple[str, ...]
    category: str
    craft_tags: Tuple[str, ...]

    @classmethod
    def from_master_record(cls, record: Mapping[str, object]) -> "Bm25Document":
        return cls(
            sku_id=str(record["sku_id"]),
            batch_id=str(record["batch_id"]),
            name=str(record["name"]),
            aliases=tuple(str(x) for x in (record.get("aliases") or ())),
            category=str(record.get("category", "")),
            craft_tags=tuple(str(x) for x in (record.get("craft_tags") or ())),
        )


@dataclass(frozen=True, slots=True)
class Bm25Hit:
    sku_id: str
    batch_id: str
    score: float
    matched_terms: Tuple[str, ...]
    rank: int

    def to_dict(self) -> dict[str, object]:
        return {
            "sku_id": self.sku_id,
            "batch_id": self.batch_id,
            "score": round(self.score, 6),
            "matched_terms": list(self.matched_terms),
            "rank": self.rank,
        }


@dataclass(frozen=True, slots=True)
class Bm25SearchOutcome:
    query_text: str
    query_tokens: Tuple[str, ...]
    status: RecallStatus
    hits: Tuple[Bm25Hit, ...]
    empty_reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "query_text": self.query_text,
            "query_tokens": list(self.query_tokens),
            "status": self.status.value,
            "hit_count": len(self.hits),
            "hits": [hit.to_dict() for hit in self.hits],
            "empty_reason": self.empty_reason,
        }


@dataclass(frozen=True, slots=True)
class QueryEvalRecord:
    query_id: str
    positive_count: int
    hit_count: int
    precision_at_k: float
    recall_at_k: float
    f1_at_k: float
    ndcg_at_k: float
    status: str


@dataclass(frozen=True, slots=True)
class EvalBatchMetrics:
    evaluated_queries: int
    empty_positive_queries: int
    empty_hit_queries: int
    all_negative_bucket: bool
    metric_status: str
    macro_precision: float
    macro_recall: float
    macro_f1: float
    micro_f1: float
    mean_ndcg: float
    pr_auc: float
    per_query: Tuple[QueryEvalRecord, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "evaluated_queries": self.evaluated_queries,
            "empty_positive_queries": self.empty_positive_queries,
            "empty_hit_queries": self.empty_hit_queries,
            "all_negative_bucket": self.all_negative_bucket,
            "metric_status": self.metric_status,
            "macro_precision": round(self.macro_precision, 6),
            "macro_recall": round(self.macro_recall, 6),
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
            "mean_ndcg": round(self.mean_ndcg, 6),
            "pr_auc": round(self.pr_auc, 6),
        }
