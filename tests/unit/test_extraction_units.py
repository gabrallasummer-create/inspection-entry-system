"""Unit conversion: exact decimals, definitional factors only, no guessing."""

from decimal import Decimal

import pytest

from src.domain.extraction.units import (
    UnitConversionError,
    can_convert,
    canonical_unit,
    convert,
    is_known_unit,
    try_convert,
)


def test_identity_conversion_returns_same_value():
    assert convert(Decimal("12.5"), "mm", "mm") == Decimal("12.5")


def test_inch_to_mm_uses_definitional_factor():
    assert convert(Decimal("1"), "inch", "mm") == Decimal("25.4")
    assert convert(Decimal("25.4"), "mm", "inch") == Decimal("1")


def test_metric_prefixes():
    assert convert(Decimal("1"), "m", "mm") == Decimal("1000")
    assert convert(Decimal("1000"), "um", "mm") == Decimal("1")


def test_missing_unit_is_reported_as_missing_not_as_a_unit():
    assert canonical_unit(None) is None


def test_unit_aliases_are_folded():
    assert canonical_unit("μm") == "um"
    assert canonical_unit("in") == "inch"
    assert canonical_unit("毫米") == "mm"


def test_unknown_unit_is_unknown_not_guessed():
    assert canonical_unit("furlong") is None
    assert is_known_unit("furlong") is False
    assert can_convert("furlong", "mm") is False


def test_convert_between_incompatible_units_raises():
    with pytest.raises(UnitConversionError):
        convert(Decimal("1"), "mm", "furlong")


def test_try_convert_reports_unknown_unit_as_not_validated():
    """Unknown units must surface as 'not validated', never as a passing check."""
    outcome = try_convert(Decimal("1"), "furlong", "mm")
    assert outcome.ok is False
    assert outcome.not_validated is True


def test_try_convert_reports_incompatible_pair():
    """Known units of different dimensions: a real defect, not a knowledge gap."""
    table = {"mm": Decimal("1"), "kg": Decimal("1")}
    dimensions = {"mm": "length", "kg": "mass"}
    outcome = try_convert(Decimal("1"), "mm", "kg", table, dimensions)
    assert outcome.ok is False
    assert outcome.reason == "incompatible_units"
    assert outcome.not_validated is False


def test_known_unit_without_declared_dimension_is_not_validated():
    """A caller that injects units must inject their dimension too — otherwise we
    cannot tell 'different dimension' from 'dimension not declared', and must not
    blame the reading."""
    table = {"mm": Decimal("1"), "kg": Decimal("1")}
    outcome = try_convert(Decimal("1"), "mm", "kg", table)
    assert outcome.ok is False
    assert outcome.reason == "unknown_dimension"
    assert outcome.not_validated is True


def test_injected_table_replaces_builtin_factors():
    table = {"mm": Decimal("1"), "tick": Decimal("3")}
    dimensions = {"mm": "length", "tick": "length"}
    assert convert(Decimal("1"), "tick", "mm", table, dimensions) == Decimal("3")
    # The built-in table is not merged in, so 'inch' is unknown here.
    assert can_convert("inch", "mm", table) is False
