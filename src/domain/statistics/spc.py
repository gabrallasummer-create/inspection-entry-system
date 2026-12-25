"""Nelson special-cause rules for an ordered series and a fixed control baseline."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction

from src.domain.statistics.decimal_values import finite_fraction

_MAX_POINTS = 10_000


class SpcRule(Enum):
    OUTSIDE_CONTROL_LIMITS = 1
    SAME_SIDE = 2
    TREND = 3
    ALTERNATING = 4
    TWO_OF_THREE_OUTSIDE_TWO_SIGMA = 5
    FOUR_OF_FIVE_OUTSIDE_ONE_SIGMA = 6
    CLOSE_TO_CENTER = 7
    MIXTURE = 8


@dataclass(frozen=True, slots=True)
class SpcSignal:
    rule: SpcRule
    start_index: int
    end_index: int


def _same_side(points: list[Fraction], limit: int, minimum: int) -> bool:
    return (
        sum(point > limit for point in points) >= minimum
        or sum(point < -limit for point in points) >= minimum
    )


def _slope(left: Fraction, right: Fraction) -> int:
    if left == right:
        return 0
    return 1 if right > left else -1


def _slopes(points: list[Fraction]) -> list[int]:
    return [_slope(left, right) for left, right in zip(points[:-1], points[1:], strict=True)]


def _trend(points: list[Fraction]) -> bool:
    steps = _slopes(points)
    return steps[0] != 0 and all(step == steps[0] for step in steps)


def _alternates(points: list[Fraction]) -> bool:
    steps = _slopes(points)
    return steps[0] != 0 and all(
        step == -previous for previous, step in zip(steps[:-1], steps[1:], strict=True)
    )


def _mixture(points: list[Fraction]) -> bool:
    return all(abs(point) > 1 for point in points) and min(points) < 0 < max(points)


_RULES: tuple[tuple[SpcRule, int, Callable[[list[Fraction]], bool]], ...] = (
    (SpcRule.OUTSIDE_CONTROL_LIMITS, 1, lambda data: abs(data[-1]) > 3),
    (SpcRule.SAME_SIDE, 9, lambda data: _same_side(data, 0, 9)),
    (SpcRule.TREND, 6, _trend),
    (SpcRule.ALTERNATING, 14, _alternates),
    (SpcRule.TWO_OF_THREE_OUTSIDE_TWO_SIGMA, 3, lambda data: _same_side(data, 2, 2)),
    (SpcRule.FOUR_OF_FIVE_OUTSIDE_ONE_SIGMA, 5, lambda data: _same_side(data, 1, 4)),
    (SpcRule.CLOSE_TO_CENTER, 15, lambda data: all(abs(point) <= 1 for point in data)),
    (SpcRule.MIXTURE, 8, _mixture),
)


def detect_spc_signals(
    readings: Sequence[Decimal | None],
    *,
    center: Decimal,
    sigma: Decimal,
    enabled_rules: Collection[SpcRule] = frozenset(SpcRule),
) -> list[SpcSignal]:
    """Return matching windows in point order, with zero-based inclusive indices.

    The caller establishes ordering, comparability and the control baseline. A
    None reading breaks every window and retains its position in the series.
    Rule 8 follows Nelson's both-sides requirement.
    """
    origin = finite_fraction(center)
    deviation = finite_fraction(sigma)
    if deviation <= 0:
        raise ValueError("SPC requires a positive baseline sigma")
    if len(readings) > _MAX_POINTS:
        raise ValueError("SPC point count exceeds limit")
    enabled = frozenset(enabled_rules)
    if any(not isinstance(rule, SpcRule) for rule in enabled):
        raise ValueError("SPC received an unknown rule")
    active = tuple((rule, width, test) for rule, width, test in _RULES if rule in enabled)
    segment: list[Fraction] = []
    signals = []
    for index, reading in enumerate(readings):
        if reading is None:
            segment.clear()
            continue
        segment.append((finite_fraction(reading) - origin) / deviation)
        for rule, width, test in active:
            if len(segment) >= width and test(segment[-width:]):
                signals.append(SpcSignal(rule, index - width + 1, index))
    return signals
