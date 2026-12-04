from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable, Mapping, Sequence

from .dto import (
    DemandParseError,
    DemandSummary,
    DimensionMismatchError,
    NormalizedDemandLine,
    QuantitySpec,
    RawShortageItem,
    UnitDimension,
    UnitErrorCode,
)

CANONICAL_SCALE = Decimal("0.001")

UNIT_CONVERSION_TABLE: dict[str, tuple[UnitDimension, str, Decimal]] = {
    "mg": (UnitDimension.MASS, "g", Decimal("0.001")),
    "毫克": (UnitDimension.MASS, "g", Decimal("0.001")),
    "g": (UnitDimension.MASS, "g", Decimal("1")),
    "克": (UnitDimension.MASS, "g", Decimal("1")),
    "kg": (UnitDimension.MASS, "g", Decimal("1000")),
    "千克": (UnitDimension.MASS, "g", Decimal("1000")),
    "公斤": (UnitDimension.MASS, "g", Decimal("1000")),
    "jin": (UnitDimension.MASS, "g", Decimal("500")),
    "斤": (UnitDimension.MASS, "g", Decimal("500")),
    "ml": (UnitDimension.VOLUME, "mL", Decimal("1")),
    "毫升": (UnitDimension.VOLUME, "mL", Decimal("1")),
    "l": (UnitDimension.VOLUME, "mL", Decimal("1000")),
    "升": (UnitDimension.VOLUME, "mL", Decimal("1000")),
    "pcs": (UnitDimension.COUNT, "pcs", Decimal("1")),
    "片": (UnitDimension.COUNT, "pcs", Decimal("1")),
    "块": (UnitDimension.COUNT, "pcs", Decimal("1")),
    "盒": (UnitDimension.COUNT, "pcs", Decimal("1")),
}

_INLINE_QTY_RE = re.compile(
    r"(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>kg|mg|ml|pcs|g|l|千克|公斤|毫克|毫升|克|斤|升|片|块|盒)",
    re.IGNORECASE,
)
_PACK_SPEC_RE = re.compile(
    r"(?P<pack_qty>\d+(?:\.\d+)?)\s*(?P<inner_unit>kg|g|ml|l)\s*[*x×/]\s*(?P<pack_count>\d+)",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_STRIP_RE = re.compile(r"[^\w\u4e00-\u9fff%.\-+/ ]+")


def normalize_query_text(raw_text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", raw_text or "")
    cleaned = _PUNCT_STRIP_RE.sub(" ", nfkc)
    collapsed = _WHITESPACE_RE.sub(" ", cleaned).strip().lower()
    return collapsed


def _quantize_decimal(value: Decimal) -> Decimal:
    return value.quantize(CANONICAL_SCALE, rounding=ROUND_HALF_UP)


def _lookup_unit(raw_unit: str, *, line_no: int | None = None) -> tuple[UnitDimension, str, Decimal]:
    normalized_unit = unicodedata.normalize("NFKC", raw_unit or "").strip()
    key = normalized_unit.lower()
    if key in UNIT_CONVERSION_TABLE:
        return UNIT_CONVERSION_TABLE[key]
    if normalized_unit in UNIT_CONVERSION_TABLE:
        return UNIT_CONVERSION_TABLE[normalized_unit]
    raise DemandParseError(
        UnitErrorCode.UNKNOWN_UNIT,
        f"Unsupported ingredient unit: '{raw_unit}'",
        line_no=line_no,
    )


def _parse_decimal_string(raw_quantity: str, *, line_no: int | None = None) -> Decimal:
    normalized = unicodedata.normalize("NFKC", str(raw_quantity)).strip().replace(",", "")
    if not normalized:
        raise DemandParseError(
            UnitErrorCode.INVALID_QUANTITY,
            "Quantity string cannot be empty",
            line_no=line_no,
        )
    try:
        parsed = Decimal(normalized)
    except InvalidOperation as exc:
        raise DemandParseError(
            UnitErrorCode.INVALID_QUANTITY,
            f"Cannot parse numeric quantity '{raw_quantity}'",
            line_no=line_no,
        ) from exc
    if not parsed.is_finite():
        raise DemandParseError(
            UnitErrorCode.INVALID_QUANTITY,
            f"Non-finite quantity '{raw_quantity}' is rejected",
            line_no=line_no,
        )
    if parsed <= Decimal("0"):
        raise DemandParseError(
            UnitErrorCode.NEGATIVE_OR_ZERO_QUANTITY,
            f"Quantity must be positive, got '{raw_quantity}'",
            line_no=line_no,
        )
    return parsed


def convert_to_canonical_unit(
    raw_quantity: str | Decimal | int,
    raw_unit: str,
    *,
    line_no: int | None = None,
) -> QuantitySpec:
    raw_str = str(raw_quantity)
    amount = _parse_decimal_string(raw_str, line_no=line_no)
    dimension, canonical_unit, factor = _lookup_unit(raw_unit, line_no=line_no)
    canonical_value = _quantize_decimal(amount * factor)
    return QuantitySpec(
        raw_value=raw_str,
        raw_unit=raw_unit.strip(),
        canonical_value=canonical_value,
        canonical_unit=canonical_unit,
        dimension=dimension,
        conversion_factor=factor,
    )


def format_quantity_with_unit(spec: QuantitySpec) -> str:
    return f"{spec.canonical_value:.3f} {spec.canonical_unit}"


def parse_inline_quantity_expression(expression: str, *, line_no: int | None = None) -> QuantitySpec:
    normalized = unicodedata.normalize("NFKC", expression or "").strip()
    pack_match = _PACK_SPEC_RE.search(normalized)
    if pack_match:
        unit_qty = _parse_decimal_string(pack_match.group("pack_qty"), line_no=line_no)
        pack_count = _parse_decimal_string(pack_match.group("pack_count"), line_no=line_no)
        inner_unit = pack_match.group("inner_unit")
        dimension, canonical_unit, factor = _lookup_unit(inner_unit, line_no=line_no)
        total = _quantize_decimal(unit_qty * pack_count * factor)
        return QuantitySpec(
            raw_value=normalized,
            raw_unit=inner_unit,
            canonical_value=total,
            canonical_unit=canonical_unit,
            dimension=dimension,
            conversion_factor=factor,
        )

    matches = list(_INLINE_QTY_RE.finditer(normalized))
    if not matches:
        raise DemandParseError(
            UnitErrorCode.INVALID_QUANTITY,
            f"No recognizable quantity+unit phrase in '{expression}'",
            line_no=line_no,
        )

    running_total = Decimal("0.000")
    active_dim: UnitDimension | None = None
    active_unit = ""
    for match in matches:
        piece = convert_to_canonical_unit(
            match.group("qty"),
            match.group("unit"),
            line_no=line_no,
        )
        if active_dim is None:
            active_dim = piece.dimension
            active_unit = piece.canonical_unit
        elif piece.dimension != active_dim:
            raise DimensionMismatchError(
                expected=active_dim,
                actual=piece.dimension,
                group_key=normalized,
                line_no=line_no,
            )
        running_total = _quantize_decimal(running_total + piece.canonical_value)

    assert active_dim is not None
    return QuantitySpec(
        raw_value=normalized,
        raw_unit=active_unit,
        canonical_value=running_total,
        canonical_unit=active_unit,
        dimension=active_dim,
        conversion_factor=Decimal("1"),
    )


def aggregate_shortage_lines(
    lines: Iterable[NormalizedDemandLine],
) -> tuple[dict[str, QuantitySpec], dict[UnitDimension, QuantitySpec]]:
    group_totals: dict[str, Decimal] = {}
    group_meta: dict[str, tuple[UnitDimension, str]] = {}
    dim_totals: dict[UnitDimension, Decimal] = {}
    dim_units: dict[UnitDimension, str] = {}

    for line in lines:
        group_key = line.anchor_sku or line.normalized_query
        spec = line.quantity
        if group_key in group_meta:
            expected_dim, canonical_unit = group_meta[group_key]
            if spec.dimension != expected_dim:
                raise DimensionMismatchError(
                    expected=expected_dim,
                    actual=spec.dimension,
                    group_key=group_key,
                    line_no=line.line_no,
                )
            group_totals[group_key] = _quantize_decimal(group_totals[group_key] + spec.canonical_value)
        else:
            group_meta[group_key] = (spec.dimension, spec.canonical_unit)
            group_totals[group_key] = _quantize_decimal(spec.canonical_value)

        if spec.dimension in dim_totals:
            dim_totals[spec.dimension] = _quantize_decimal(
                dim_totals[spec.dimension] + spec.canonical_value
            )
        else:
            dim_totals[spec.dimension] = _quantize_decimal(spec.canonical_value)
            dim_units[spec.dimension] = spec.canonical_unit

    resolved_groups: dict[str, QuantitySpec] = {}
    for key in sorted(group_totals):
        dim, unit = group_meta[key]
        val = group_totals[key]
        resolved_groups[key] = QuantitySpec(
            raw_value=f"{val:.3f}",
            raw_unit=unit,
            canonical_value=val,
            canonical_unit=unit,
            dimension=dim,
            conversion_factor=Decimal("1"),
        )

    resolved_dims: dict[UnitDimension, QuantitySpec] = {}
    for dim in sorted(dim_totals, key=lambda item: item.value):
        unit = dim_units[dim]
        val = dim_totals[dim]
        resolved_dims[dim] = QuantitySpec(
            raw_value=f"{val:.3f}",
            raw_unit=unit,
            canonical_value=val,
            canonical_unit=unit,
            dimension=dim,
            conversion_factor=Decimal("1"),
        )

    return resolved_groups, resolved_dims


def normalize_shortage_order(
    order_id: str,
    store_id: str,
    raw_items: Sequence[RawShortageItem | Mapping[str, object]],
) -> DemandSummary:
    normalized_lines: list[NormalizedDemandLine] = []
    for idx, entry in enumerate(raw_items, start=1):
        item = (
            entry
            if isinstance(entry, RawShortageItem)
            else RawShortageItem.from_mapping(entry, default_line_no=idx)
        )
        cleaned_query = normalize_query_text(item.query_text)
        if not cleaned_query:
            raise DemandParseError(
                UnitErrorCode.EMPTY_QUERY_TEXT,
                f"Line {item.line_no} contains empty ingredient query text",
                line_no=item.line_no,
            )
        qty_spec = convert_to_canonical_unit(item.quantity, item.unit, line_no=item.line_no)
        normalized_lines.append(
            NormalizedDemandLine(
                line_no=item.line_no,
                original_query=item.query_text,
                normalized_query=cleaned_query,
                anchor_sku=item.anchor_sku.strip(),
                quantity=qty_spec,
                target_vector=item.target_vector,
            )
        )

    group_totals, dim_totals = aggregate_shortage_lines(normalized_lines)
    digest_payload = {
        "order_id": order_id,
        "store_id": store_id,
        "lines": [
            {
                "line_no": ln.line_no,
                "query": ln.normalized_query,
                "anchor": ln.anchor_sku,
                "qty": f"{ln.quantity.canonical_value:.3f}",
                "unit": ln.quantity.canonical_unit,
            }
            for ln in normalized_lines
        ],
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return DemandSummary(
        order_id=order_id,
        store_id=store_id,
        lines=tuple(normalized_lines),
        totals_by_group=group_totals,
        totals_by_dimension=dim_totals,
        demand_digest=digest,
    )
