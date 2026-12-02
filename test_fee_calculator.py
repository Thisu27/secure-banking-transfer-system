"""
test_fee_calculator.py
-----------------------
Unit tests for fee_calculator.py. Run with:
    python3 -m unittest test_fee_calculator.py -v

These tests cover: each fee tier, tier boundaries, the cap taking effect vs
not taking effect, rejection of floats, rejection of negative amounts, and
rejection of amounts with more than 2 decimal places.
"""

import unittest
from decimal import Decimal
from fee_calculator import calculate_fee, to_money, FeeCalculationError


class TestFeeCalculator(unittest.TestCase):

    def test_free_tier(self):
        r = calculate_fee("500.00")
        self.assertEqual(r["fee"], Decimal("0.00"))
        self.assertEqual(r["debit"], Decimal("500.00"))
        self.assertEqual(r["tier_label"], "Free tier")

    def test_free_tier_upper_boundary_inclusive(self):
        # $2,000.00 is the inclusive upper edge of the free tier.
        r = calculate_fee("2000.00")
        self.assertEqual(r["fee"], Decimal("0.00"))
        self.assertEqual(r["tier_label"], "Free tier")

    def test_entry_tier_just_above_boundary(self):
        # $2,000.01 is the first cent in the entry tier.
        r = calculate_fee("2000.01")
        self.assertEqual(r["tier_label"], "Entry tier")
        # raw fee = 2000.01 * 0.0025 = 5.000025 -> rounds to 5.00, under the $20 cap
        self.assertEqual(r["fee"], Decimal("5.00"))
        self.assertEqual(r["debit"], Decimal("2005.01"))

    def test_entry_tier_cap_triggers(self):
        # $9,000.00 * 0.25% = $22.50 raw, but capped at $20.00
        r = calculate_fee("9000.00")
        self.assertEqual(r["fee"], Decimal("20.00"))
        self.assertEqual(r["debit"], Decimal("9020.00"))

    def test_mid_tier_cap_triggers(self):
        r = calculate_fee("15000.00")
        self.assertEqual(r["fee"], Decimal("25.00"))
        self.assertEqual(r["debit"], Decimal("15025.00"))

    def test_upper_mid_tier_cap_triggers(self):
        r = calculate_fee("35000.00")
        self.assertEqual(r["fee"], Decimal("40.00"))
        self.assertEqual(r["debit"], Decimal("35040.00"))

    def test_high_tier_uncapped(self):
        # $60,000.00 * 0.08% = $48.00, under the $60 cap, so uncapped value applies
        r = calculate_fee("60000.00")
        self.assertEqual(r["fee"], Decimal("48.00"))
        self.assertEqual(r["debit"], Decimal("60048.00"))

    def test_top_tier(self):
        r = calculate_fee("150000.00")
        self.assertEqual(r["fee"], Decimal("90.00"))
        self.assertEqual(r["debit"], Decimal("150090.00"))

    def test_top_tier_cap_triggers(self):
        # A very large transfer where 0.06% exceeds the $250 cap
        # 500000 * 0.0006 = 300.00 raw -> capped at 250.00
        r = calculate_fee("500000.00")
        self.assertEqual(r["fee"], Decimal("250.00"))

    def test_rejects_float_input(self):
        with self.assertRaises(FeeCalculationError):
            to_money(1500.00)  # float, not str/Decimal -> must be rejected

    def test_rejects_negative_amount(self):
        with self.assertRaises(FeeCalculationError):
            calculate_fee("-10.00")

    def test_rejects_more_than_two_decimal_places(self):
        with self.assertRaises(FeeCalculationError):
            to_money("10.005")

    def test_rejects_non_numeric_input(self):
        with self.assertRaises(FeeCalculationError):
            to_money("not-a-number")

    def test_rounding_half_up(self):
        # Construct a case that lands exactly on .xx5 to confirm HALF-UP behaviour.
        # 2500.00 in the entry tier: 2500.00 * 0.0025 = 6.25 exactly -> no rounding needed,
        # so instead test a value engineered to need HALF-UP rounding:
        # 2501.00 * 0.0025 = 6.2525 -> rounds to 6.25 (HALF-UP on the 3rd decimal doesn't
        # change the 2nd), use a tighter case:
        # 2002.00 * 0.0025 = 5.005 -> HALF-UP rounds to 5.01
        r = calculate_fee("2002.00")
        self.assertEqual(r["raw_fee"], Decimal("5.005"))
        self.assertEqual(r["fee"], Decimal("5.01"))


if __name__ == "__main__":
    unittest.main()
