"""Exact, bounded Decimal inputs for statistical calculations."""

from decimal import Decimal
from fractions import Fraction


def finite_fraction(value: Decimal) -> Fraction:
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError("statistics require finite Decimal values")
    parts = value.as_tuple()
    if (
        len(parts.digits) > 64
        or not isinstance(parts.exponent, int)
        or abs(parts.exponent) > 128
        or abs(value.adjusted()) > 100
    ):
        raise ValueError("statistical value exceeds precision limits")
    return Fraction(value)
