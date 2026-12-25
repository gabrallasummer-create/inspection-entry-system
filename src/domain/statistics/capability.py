"""Capability indices for comparable Decimal observations and explicit subgroups."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from fractions import Fraction
from itertools import islice

from src.domain.statistics.decimal_values import finite_fraction

_MAX_SAMPLES = 10_000
_REFERENCE_MINIMUM = 25
_RESULT_CONTEXT = Context(
    prec=38,
    rounding=ROUND_HALF_EVEN,
    Emin=-999999,
    Emax=999999,
    capitals=1,
    clamp=0,
    flags=[],
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


@dataclass(frozen=True, slots=True)
class Capability:
    sample_count: int
    below_reference_sample_size: bool
    mean: Decimal | None
    overall_sigma: Decimal | None
    within_sigma: Decimal | None
    pp: Decimal | None
    ppk: Decimal | None
    cp: Decimal | None
    cpk: Decimal | None


def _decimal(value: Fraction) -> Decimal:
    return Decimal(value.numerator) / Decimal(value.denominator)


def _squared_deviations(values: Sequence[Fraction]) -> Fraction:
    # Exact rational moments avoid cancellation near a large offset.
    return sum((v * v for v in values), Fraction(0)) - sum(values, Fraction(0)) ** 2 / len(values)


def _sigma(squares: Fraction, degrees: int) -> Decimal | None:
    if degrees == 0:
        return None
    return _decimal(squares / degrees).sqrt()


def _indices(
    mean: Fraction, low: Fraction | None, high: Fraction | None, sigma: Decimal | None
) -> tuple[Decimal | None, Decimal | None]:
    if not sigma:
        return None, None
    width = _decimal(high - low) / (6 * sigma) if low is not None and high is not None else None
    distances = []
    if high is not None:
        distances.append(high - mean)
    if low is not None:
        distances.append(mean - low)
    return width, _decimal(min(distances)) / (3 * sigma)


def measure_capability(
    samples: Sequence[Decimal],
    *,
    lower: Decimal | None,
    upper: Decimal | None,
    subgroup_sizes: Sequence[int] | None = None,
) -> Capability:
    """Use overall sample variance and, if supplied, pooled within-subgroup variance.

    The caller supplies measurements in one unit against one applicable standard.
    Subgroup sizes describe consecutive, explicitly assigned groups in `samples`.
    A singleton contributes to the overall estimate and has zero within-group degrees.
    """
    low = finite_fraction(lower) if lower is not None else None
    high = finite_fraction(upper) if upper is not None else None
    if low is None and high is None or low is not None and high is not None and low >= high:
        raise ValueError("capability requires applicable, ordered specification limits")
    try:
        n = len(samples)
    except OverflowError:
        raise ValueError("capability sample count exceeds limit") from None
    if n > _MAX_SAMPLES:
        raise ValueError("capability sample count exceeds limit")
    groups = tuple(islice(subgroup_sizes, n + 1)) if subgroup_sizes is not None else ()
    if subgroup_sizes is not None and (
        not groups
        or len(groups) > n
        or any(type(size) is not int or size <= 0 for size in groups)
        or sum(groups) != n
    ):
        raise ValueError("subgroups must partition the supplied observations exactly")
    values = tuple(finite_fraction(value) for value in samples)

    with localcontext(_RESULT_CONTEXT):
        if not values:
            return Capability(0, True, None, None, None, None, None, None, None)
        mean = sum(values, Fraction(0)) / n
        overall = _sigma(_squared_deviations(values), n - 1)
        within_sum = Fraction(0)
        offset = 0
        for size in groups:
            within_sum += _squared_deviations(values[offset : offset + size])
            offset += size
        within = _sigma(within_sum, n - len(groups)) if groups else None
        pp, ppk = _indices(mean, low, high, overall)
        cp, cpk = _indices(mean, low, high, within)
        return Capability(
            n, n < _REFERENCE_MINIMUM, _decimal(mean), overall, within, pp, ppk, cp, cpk
        )
