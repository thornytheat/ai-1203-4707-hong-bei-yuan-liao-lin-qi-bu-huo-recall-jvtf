from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Mapping, Tuple


class UnitDimension(str, Enum):
    MASS = "MASS"
    VOLUME = "VOLUME"
    COUNT = "COUNT"


class UnitErrorCode(str, Enum):
    UNKNOWN_UNIT = "UNKNOWN_UNIT"
    INVALID_QUANTITY = "INVALID_QUANTITY"
    NEGATIVE_OR_ZERO_QUANTITY = "NEGATIVE_OR_ZERO_QUANTITY"
    UNIT_DIMENSION_MISMATCH = "UNIT_DIMENSION_MISMATCH"
    EMPTY_QUERY_TEXT = "EMPTY_QUERY_TEXT"


class DemandParseError(ValueError):
    def __init__(self, code: UnitErrorCode, message: str, *, line_no: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.line_no = line_no

    def to_dict(self) -> dict[str, object]:
        return {
            "error_code": self.code.value,
            "message": self.message,
            "line_no": self.line_no,
        }


class DimensionMismatchError(DemandParseError):
    def __init__(
        self,
        expected: UnitDimension,
        actual: UnitDimension,
        *,
        group_key: str,
        line_no: int | None = None,
    ) -> None:
        detail = (
            f"Demand group '{group_key}' mixes incompatible dimensions: "
            f"expected {expected.value}, got {actual.value}"
        )
        super().__init__(UnitErrorCode.UNIT_DIMENSION_MISMATCH, detail, line_no=line_no)
        self.expected = expected
        self.actual = actual
        self.group_key = group_key


@dataclass(frozen=True, slots=True)
class QuantitySpec:
    raw_value: str
    raw_unit: str
    canonical_value: Decimal
    canonical_unit: str
    dimension: UnitDimension
    conversion_factor: Decimal

    @property
    def display(self) -> str:
        return f"{self.canonical_value:.3f} {self.canonical_unit}"

    def to_dict(self) -> dict[str, str]:
        return {
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
            "canonical_value": f"{self.canonical_value:.3f}",
            "canonical_unit": self.canonical_unit,
            "dimension": self.dimension.value,
            "display": self.display,
        }


@dataclass(frozen=True, slots=True)
class RawShortageItem:
    line_no: int
    query_text: str
    quantity: str
    unit: str
    anchor_sku: str = ""
    target_vector: Tuple[float, ...] = ()

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object], default_line_no: int = 1) -> "RawShortageItem":
        raw_vec = payload.get("target_vector") or ()
        vec_tuple = tuple(float(item) for item in raw_vec) if isinstance(raw_vec, (list, tuple)) else ()
        return cls(
            line_no=int(payload.get("line_no", default_line_no)),
            query_text=str(payload.get("query_text", "")),
            quantity=str(payload.get("quantity", "")),
            unit=str(payload.get("unit", "")),
            anchor_sku=str(payload.get("anchor_sku", "")),
            target_vector=vec_tuple,
        )


@dataclass(frozen=True, slots=True)
class NormalizedDemandLine:
    line_no: int
    original_query: str
    normalized_query: str
    anchor_sku: str
    quantity: QuantitySpec
    target_vector: Tuple[float, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "line_no": self.line_no,
            "original_query": self.original_query,
            "normalized_query": self.normalized_query,
            "anchor_sku": self.anchor_sku,
            "quantity": self.quantity.to_dict(),
            "target_vector": list(self.target_vector),
        }


@dataclass(frozen=True, slots=True)
class DemandSummary:
    order_id: str
    store_id: str
    lines: Tuple[NormalizedDemandLine, ...]
    totals_by_group: Mapping[str, QuantitySpec] = field(default_factory=dict)
    totals_by_dimension: Mapping[UnitDimension, QuantitySpec] = field(default_factory=dict)
    demand_digest: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "order_id": self.order_id,
            "store_id": self.store_id,
            "line_count": len(self.lines),
            "lines": [line.to_dict() for line in self.lines],
            "totals_by_group": {key: spec.to_dict() for key, spec in self.totals_by_group.items()},
            "totals_by_dimension": {
                dim.value: spec.to_dict() for dim, spec in self.totals_by_dimension.items()
            },
            "demand_digest": self.demand_digest,
        }
