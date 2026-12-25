from decimal import Decimal, localcontext

import pytest

from src.domain.statistics.spc import SpcRule, SpcSignal, detect_spc_signals


def signals(rule: SpcRule, values: list[str | int | None]) -> list[SpcSignal]:
    return detect_spc_signals(
        [Decimal(value) if value is not None else None for value in values],
        center=Decimal("0"),
        sigma=Decimal("1"),
        enabled_rules=[rule],
    )


@pytest.mark.parametrize(
    ("rule", "values"),
    [
        (SpcRule.OUTSIDE_CONTROL_LIMITS, ["3.01"]),
        (SpcRule.OUTSIDE_CONTROL_LIMITS, ["-3.01"]),
        (SpcRule.SAME_SIDE, [1] * 9),
        (SpcRule.SAME_SIDE, [-1] * 9),
        (SpcRule.TREND, [1, 2, 3, 4, 5, 6]),
        (SpcRule.TREND, [6, 5, 4, 3, 2, 1]),
        (SpcRule.ALTERNATING, [5, 2] * 7),
        (SpcRule.ALTERNATING, [2, 5] * 7),
        (SpcRule.TWO_OF_THREE_OUTSIDE_TWO_SIGMA, [-3, -3, 1]),
        (SpcRule.TWO_OF_THREE_OUTSIDE_TWO_SIGMA, [3, 0, 3]),
        (SpcRule.FOUR_OF_FIVE_OUTSIDE_ONE_SIGMA, [2, 2, -2, 2, 2]),
        (SpcRule.FOUR_OF_FIVE_OUTSIDE_ONE_SIGMA, [-2, -2, 1, -2, -2]),
        (SpcRule.CLOSE_TO_CENTER, [-1, 1, 0] * 5),
        (SpcRule.MIXTURE, [-2] * 7 + [2]),
    ],
)
def test_rule_windows_in_both_directions(rule: SpcRule, values: list[str | int | None]):
    assert signals(rule, values[:-1]) == []
    assert signals(rule, values) == [SpcSignal(rule, 0, len(values) - 1)]


@pytest.mark.parametrize(
    ("rule", "values"),
    [
        (SpcRule.OUTSIDE_CONTROL_LIMITS, [-3, 3]),
        (SpcRule.SAME_SIDE, [1] * 4 + [0] + [1] * 4),
        (SpcRule.TREND, [1, 2, 2, 3, 4, 5]),
        (SpcRule.TREND, [1, 2, 1, 3, 4, 5]),
        (SpcRule.ALTERNATING, [2, 5] * 6 + [2, 2]),
        (SpcRule.ALTERNATING, [2, 5] * 6 + [6, 5]),
        (SpcRule.TWO_OF_THREE_OUTSIDE_TWO_SIGMA, [3, -3, 2]),
        (SpcRule.FOUR_OF_FIVE_OUTSIDE_ONE_SIGMA, [2, 2, -2, -2, 1]),
        (SpcRule.CLOSE_TO_CENTER, [0] * 14 + ["1.0001"]),
        (SpcRule.MIXTURE, [-2, 2] * 3 + [-2, 1]),
        (SpcRule.MIXTURE, [2] * 8),
    ],
)
def test_rule_boundaries(rule: SpcRule, values: list[str | int | None]):
    assert signals(rule, values) == []


def test_missing_reading_breaks_windows_and_indices_stay_aligned():
    values = [1] * 8 + [None] + [2] * 10
    assert signals(SpcRule.SAME_SIDE, values) == [
        SpcSignal(SpcRule.SAME_SIDE, 9, 17),
        SpcSignal(SpcRule.SAME_SIDE, 10, 18),
    ]


def test_enabled_rules_filter_signals_and_report_overlaps_in_rule_order():
    values = [Decimal("4")] * 9
    both = detect_spc_signals(
        values,
        center=Decimal(0),
        sigma=Decimal(1),
        enabled_rules=[SpcRule.SAME_SIDE, SpcRule.OUTSIDE_CONTROL_LIMITS, SpcRule.SAME_SIDE],
    )
    assert both[-2:] == [
        SpcSignal(SpcRule.OUTSIDE_CONTROL_LIMITS, 8, 8),
        SpcSignal(SpcRule.SAME_SIDE, 0, 8),
    ]
    assert detect_spc_signals(values, center=Decimal(0), sigma=Decimal(1), enabled_rules=[]) == []
    assert detect_spc_signals([], center=Decimal(0), sigma=Decimal(1)) == []


def test_rule_comparison_is_exact_even_under_a_small_decimal_context():
    baseline = Decimal("10000000000000000000000.0000")
    values = [
        Decimal("10000000000000000000000.0030"),
        Decimal("10000000000000000000000.0031"),
    ]
    with localcontext() as context:
        context.prec = 2
        actual = detect_spc_signals(values, center=baseline, sigma=Decimal("0.001"))
    assert actual == [SpcSignal(SpcRule.OUTSIDE_CONTROL_LIMITS, 1, 1)]


@pytest.mark.parametrize("sigma", [Decimal("0"), Decimal("-1")])
def test_rejects_nonpositive_baseline(sigma: Decimal):
    with pytest.raises(ValueError, match="positive baseline sigma"):
        detect_spc_signals([], center=Decimal(0), sigma=sigma)


def test_rejects_too_many_points_bad_rules_and_invalid_numbers():
    with pytest.raises(ValueError, match="point count"):
        detect_spc_signals([None] * 10001, center=Decimal(0), sigma=Decimal(1))
    with pytest.raises(ValueError, match="unknown rule"):
        detect_spc_signals([], center=Decimal(0), sigma=Decimal(1), enabled_rules=[9])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="finite Decimal"):
        detect_spc_signals([Decimal("NaN")], center=Decimal(0), sigma=Decimal(1))
    with pytest.raises(ValueError, match="precision limits"):
        detect_spc_signals([Decimal("1E-150")], center=Decimal(0), sigma=Decimal(1))
