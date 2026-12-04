from __future__ import annotations

import unittest
from decimal import Decimal

from bakery_ingredient_recall.bakery_demand_norm import (
    DemandParseError,
    DimensionMismatchError,
    UnitDimension,
    UnitErrorCode,
    convert_to_canonical_unit,
    format_quantity_with_unit,
    normalize_query_text,
    normalize_shortage_order,
    parse_inline_quantity_expression,
)


class TestBakeryDemandNorm(unittest.TestCase):
    def test_trap15_mixed_mass_and_volume_unit_normalization(self) -> None:
        """TRAP-15: Mixed g/kg and mL/L units normalize accurately with unit attached to numbers."""
        order = normalize_shortage_order(
            "ORD-MIX-01",
            "STORE-SH-01",
            [
                {"line_no": 1, "query_text": "发酵片油", "quantity": "2.5", "unit": "kg", "anchor_sku": "ING-BUTTER-84A"},
                {"line_no": 2, "query_text": "发酵片油", "quantity": "750", "unit": "g", "anchor_sku": "ING-BUTTER-84A"},
                {"line_no": 3, "query_text": "稀奶油", "quantity": "3", "unit": "L", "anchor_sku": "ING-CREAM-35A"},
                {"line_no": 4, "query_text": "稀奶油", "quantity": "450", "unit": "mL", "anchor_sku": "ING-CREAM-35A"},
            ],
        )
        butter_total = order.totals_by_group["ING-BUTTER-84A"]
        cream_total = order.totals_by_group["ING-CREAM-35A"]
        self.assertEqual(butter_total.canonical_value, Decimal("3250.000"))
        self.assertEqual(butter_total.display, "3250.000 g")
        self.assertEqual(cream_total.canonical_value, Decimal("3450.000"))
        self.assertEqual(cream_total.display, "3450.000 mL")
        self.assertEqual(format_quantity_with_unit(butter_total), "3250.000 g")

    def test_trap15_dimension_mismatch_raises_explicit_error(self) -> None:
        """TRAP-15: Mixing mass (kg) and volume (L) for the same ingredient raises DimensionMismatchError."""
        with self.assertRaises(DimensionMismatchError) as ctx:
            normalize_shortage_order(
                "ORD-BAD-DIM",
                "STORE-SH-01",
                [
                    {"line_no": 1, "query_text": "淡奶油", "quantity": "2", "unit": "kg", "anchor_sku": "ING-CREAM-35A"},
                    {"line_no": 2, "query_text": "淡奶油", "quantity": "1", "unit": "L", "anchor_sku": "ING-CREAM-35A"},
                ],
            )
        self.assertEqual(ctx.exception.code, UnitErrorCode.UNIT_DIMENSION_MISMATCH)
        self.assertEqual(ctx.exception.expected, UnitDimension.MASS)
        self.assertEqual(ctx.exception.actual, UnitDimension.VOLUME)

    def test_trap10_thousand_fractional_lines_decimal_precision(self) -> None:
        """TRAP-10: Summing 1,000 fractional rows via Decimal has zero floating-point accumulation drift."""
        items = [
            {
                "line_no": idx,
                "query_text": "超细幼砂糖",
                "quantity": "0.10",
                "unit": "g",
                "anchor_sku": "ING-SUGAR-FINE",
            }
            for idx in range(1, 1001)
        ]
        summary = normalize_shortage_order("ORD-DEC-1000", "STORE-BJ-01", items)
        total = summary.totals_by_group["ING-SUGAR-FINE"]
        self.assertEqual(total.canonical_value, Decimal("100.000"))
        self.assertEqual(total.display, "100.000 g")
        # Contrast with naive float accumulation of 0.1 * 1000
        naive_float = 0.0
        for _ in range(1000):
            naive_float += 0.1
        self.assertNotEqual(str(naive_float), "100.000")

    def test_inline_pack_and_compound_unit_expression(self) -> None:
        pack_spec = parse_inline_quantity_expression("250g × 12")
        self.assertEqual(pack_spec.canonical_value, Decimal("3000.000"))
        self.assertEqual(pack_spec.canonical_unit, "g")

        compound_spec = parse_inline_quantity_expression("１．５kg + 250g + 500mg")
        self.assertEqual(compound_spec.canonical_value, Decimal("1750.500"))
        self.assertEqual(compound_spec.display, "1750.500 g")

    def test_invalid_unit_and_non_positive_quantity_rejected(self) -> None:
        with self.assertRaises(DemandParseError) as bad_unit:
            convert_to_canonical_unit("5", "桶装未知")
        self.assertEqual(bad_unit.exception.code, UnitErrorCode.UNKNOWN_UNIT)

        with self.assertRaises(DemandParseError) as neg_qty:
            convert_to_canonical_unit("-2.5", "kg")
        self.assertEqual(neg_qty.exception.code, UnitErrorCode.NEGATIVE_OR_ZERO_QUANTITY)

    def test_query_normalization_handles_fullwidth_and_symbols(self) -> None:
        cleaned = normalize_query_text("　法式　Ｔ５５　高筋粉８４％！！！")
        self.assertEqual(cleaned, "法式 t55 高筋粉84%")
        with self.assertRaises(DemandParseError) as empty_ctx:
            normalize_shortage_order(
                "ORD-EMPTY-Q",
                "STORE-01",
                [{"line_no": 1, "query_text": "   !!!   ", "quantity": "1", "unit": "kg"}],
            )
        self.assertEqual(empty_ctx.exception.code, UnitErrorCode.EMPTY_QUERY_TEXT)


if __name__ == "__main__":
    unittest.main()
