from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence, Tuple


class VectorRecallError(ValueError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error_code": self.error_code, "message": self.message}


@dataclass(frozen=True, slots=True)
class RecipeVectorConfig:
    temperature: float = 1.25
    logit_scale: float = 4.0
    eps: float = 1e-12
    pad_sentinel: float = -999.0


@dataclass(frozen=True, slots=True)
class RecipeProfile:
    sku_id: str
    batch_id: str
    values: Tuple[float, ...]
    mask: Tuple[bool, ...] = ()

    def effective_mask(self) -> Tuple[bool, ...]:
        if self.mask:
            if len(self.mask) != len(self.values):
                raise VectorRecallError(
                    "MASK_LENGTH_MISMATCH",
                    f"Mask length {len(self.mask)} != vector length {len(self.values)}",
                )
            return self.mask
        return tuple(True for _ in self.values)

    @classmethod
    def from_master_record(cls, record: Mapping[str, object]) -> "RecipeProfile":
        raw_vec = record.get("recipe_vector") or ()
        if not isinstance(raw_vec, Sequence):
            raise VectorRecallError("INVALID_VECTOR", "recipe_vector must be a numeric sequence")
        vals = tuple(float(item) for item in raw_vec)
        return cls(
            sku_id=str(record["sku_id"]),
            batch_id=str(record["batch_id"]),
            values=vals,
            mask=tuple(True for _ in vals),
        )


@dataclass(frozen=True, slots=True)
class VectorHit:
    sku_id: str
    batch_id: str
    cosine_score: float
    scaled_logit: float
    softmax_prob: float
    rank: int

    def to_dict(self) -> dict[str, object]:
        return {
            "sku_id": self.sku_id,
            "batch_id": self.batch_id,
            "cosine_score": round(self.cosine_score, 6),
            "scaled_logit": round(self.scaled_logit, 6),
            "softmax_prob": round(self.softmax_prob, 6),
            "rank": self.rank,
        }


@dataclass(frozen=True, slots=True)
class VectorRecallOutcome:
    query_id: str
    valid_dims: int
    log_partition: float
    hits: Tuple[VectorHit, ...]
    status: str = "OK"

    def to_dict(self) -> dict[str, object]:
        return {
            "query_id": self.query_id,
            "valid_dims": self.valid_dims,
            "log_partition": round(self.log_partition, 6),
            "status": self.status,
            "hit_count": len(self.hits),
            "hits": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True, slots=True)
class BatchVectorOutcome:
    batch_size: int
    padded_width: int
    outcomes: Tuple[VectorRecallOutcome, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_size": self.batch_size,
            "padded_width": self.padded_width,
            "outcomes": [out.to_dict() for out in self.outcomes],
        }
