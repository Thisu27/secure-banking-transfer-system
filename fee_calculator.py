"""
fee_calculator.py
------------------
Shared fee-calculation logic for the banking transfer system (Phase 1 and Phase 2).

Design rules (from the CSI3344 Assignment 2 brief):
  - No floating-point types are used for money. All monetary values are
    represented as Python Decimal with exactly 2 decimal places.
  - One rounding policy is used everywhere: round HALF-UP to 2 decimal places.
  - Fee is computed in a fixed order to keep it deterministic:
        1. compute the raw fee (percentage x amount), using exact Decimal math
        2. round the raw fee using the global rounding policy
        3. apply the per-transfer cap for that tier (take the lower of the
           rounded fee and the cap)
  - The sender pays the fee: debit = amount + fee, credit(receiver) = amount.

This module has no dependency on Pyro5 or any network library, so it can be
unit-tested on its own, independent of the RPC transport layer.
"""

from decimal import Decimal, ROUND_HALF_UP, InvalidOperation


TWO_PLACES = Decimal("0.01")


class FeeCalculationError(ValueError):
    """Raised when an amount cannot be converted into a valid monetary value."""
    pass


# Fee tiers exactly as specified in the assignment brief.
# Each tier is (lower_bound_inclusive, upper_bound_inclusive_or_None, percentage, cap, label)
# percentage is expressed as a Decimal fraction (e.g. 0.25% -> Decimal("0.0025"))
FEE_TIERS = [
    (Decimal("0.00"),        Decimal("2000.00"),   Decimal("0.0000"),  None,              "Free tier"),
    (Decimal("2000.01"),     Decimal("10000.00"),  Decimal("0.0025"),  Decimal("20.00"),  "Entry tier"),
    (Decimal("10000.01"),    Decimal("20000.00"),  Decimal("0.0020"),  Decimal("25.00"),  "Mid tier"),
    (Decimal("20000.01"),    Decimal("50000.00"),  Decimal("0.00125"), Decimal("40.00"),  "Upper-mid tier"),
    (Decimal("50000.01"),    Decimal("100000.00"), Decimal("0.0008"),  Decimal("60.00"),  "High tier"),
    (Decimal("100000.01"),   None,                 Decimal("0.0006"),  Decimal("250.00"), "Top tier"),
]


def to_money(value) -> Decimal:
    """
    Convert an input (str, int, or Decimal) into a valid 2-decimal-place
    Decimal money amount. Never accepts float, to avoid binary floating-point
    representation errors in financial calculations.

    Raises FeeCalculationError on anything that isn't a clean, non-negative,
    2-decimal-or-fewer monetary value.
    """
    if isinstance(value, float):
        raise FeeCalculationError(
            "Floating-point values are not allowed for money amounts; "
            "pass a string or Decimal instead (e.g. '1500.00')."
        )
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise FeeCalculationError(f"'{value}' is not a valid monetary amount.") from exc

    # Reject more than 2 decimal places (e.g. "10.005") rather than silently rounding input.
    if amount != amount.quantize(TWO_PLACES):
        raise FeeCalculationError(
            f"'{value}' has more than 2 decimal places; monetary amounts must "
            f"be expressed to exactly 2 decimal places."
        )

    if amount < 0:
        raise FeeCalculationError("Monetary amounts cannot be negative.")

    return amount.quantize(TWO_PLACES)


def find_tier(amount: Decimal):
    """Return the (lower, upper, percentage, cap, label) tuple for the given amount."""
    for lower, upper, percentage, cap, label in FEE_TIERS:
        if amount >= lower and (upper is None or amount <= upper):
            return lower, upper, percentage, cap, label
    # Should be unreachable given the tiers above cover [0, infinity), but
    # fail loudly rather than silently if it ever happens.
    raise FeeCalculationError(f"No fee tier matches amount {amount}.")


def calculate_fee(amount) -> dict:
    """
    Calculate the transfer fee for a given amount, following the brief's
    fixed order: raw fee -> round -> apply cap.

    Returns a dict with:
        amount          Decimal, the validated transfer amount
        tier_label      str, human-readable tier name
        raw_fee         Decimal, fee before rounding (for traceability/debugging)
        fee             Decimal, final fee after rounding and cap (2 dp)
        debit           Decimal, amount + fee (what leaves the sender's account)
        credit          Decimal, amount (what the receiver gets)
    """
    amount = to_money(amount)
    lower, upper, percentage, cap, label = find_tier(amount)

    # Step 1: raw fee, exact Decimal multiplication (no floats involved).
    raw_fee = amount * percentage

    # Step 2: round using the single global rounding policy (half-up, 2 dp).
    rounded_fee = raw_fee.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    # Step 3: apply the per-transfer cap (take the lower of rounded fee and cap).
    if cap is not None:
        fee = min(rounded_fee, cap)
    else:
        fee = rounded_fee

    debit = (amount + fee).quantize(TWO_PLACES)
    credit = amount

    return {
        "amount": amount,
        "tier_label": label,
        "raw_fee": raw_fee,
        "fee": fee,
        "debit": debit,
        "credit": credit,
    }


if __name__ == "__main__":
    # Quick manual smoke-test when run directly: python3 fee_calculator.py
    samples = ["500.00", "2000.00", "2000.01", "9000.00", "15000.00", "35000.00",
               "60000.00", "150000.00"]
    for s in samples:
        result = calculate_fee(s)
        print(f"amount={result['amount']:>12} tier={result['tier_label']:<14} "
              f"fee={result['fee']:>8} debit={result['debit']:>12}")
