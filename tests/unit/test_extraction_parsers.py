"""Numeric parsing: semantics preserved, glyph confusions suggested but never adopted."""

from decimal import Decimal

from src.domain.extraction.parsers import parse_numeric
from src.domain.extraction.types import (
    REASON_GLYPH_SUGGESTION,
    REASON_UNCERTAINTY_INVALID,
    REASON_UNKNOWN_UNIT,
    REASON_UNPARSEABLE,
    Qualifier,
)


def test_plain_decimal_keeps_unit_and_value():
    parsed = parse_numeric("12.5 mm")
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.unit == "mm"
    assert parsed.numeric.qualifier is Qualifier.NONE
    assert parsed.needs_review is False


def test_qualifier_is_preserved_and_not_flattened():
    parsed = parse_numeric("<0.05")
    assert parsed.numeric.value == Decimal("0.05")
    assert parsed.numeric.qualifier is Qualifier.LT
    # Flattening '<0.05' to '0.05' would silently drop the limit semantics.
    assert parse_numeric("0.05").numeric.qualifier is Qualifier.NONE


def test_uncertainty_is_kept_separately():
    parsed = parse_numeric("12.5±0.1 mm")
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.uncertainty == Decimal("0.1")
    assert parse_numeric("12.5 mm").numeric.uncertainty is None


def test_scientific_notation_and_negative():
    assert parse_numeric("1.2E-3").numeric.value == Decimal("1.2E-3")
    assert parse_numeric("-0.42").numeric.value == Decimal("-0.42")


def test_full_width_digits_are_folded():
    parsed = parse_numeric("１２．５")
    assert parsed.numeric.value == Decimal("12.5")


def test_o_read_as_zero_is_only_a_suggestion():
    """O->0 must never silently become the confirmed value (M3 scope §5.1)."""
    parsed = parse_numeric("3O.5")
    assert parsed.numeric.value is None, "the raw glyph confusion must not be adopted"
    assert parsed.needs_review is True
    assert REASON_GLYPH_SUGGESTION in parsed.reasons
    assert len(parsed.suggestions) == 1
    suggestion = parsed.suggestions[0]
    assert suggestion.suggested == "30.5"
    assert suggestion.applied is False
    assert suggestion.reason == "glyph_confusion_o_to_0"
    assert parsed.numeric.raw_text == "3O.5"


def test_unparseable_text_keeps_raw_text_and_is_flagged():
    parsed = parse_numeric("N/A")
    assert parsed.numeric.value is None
    assert parsed.numeric.raw_text == "N/A"
    assert parsed.needs_review is True
    assert REASON_UNPARSEABLE in parsed.reasons


def test_empty_input_is_flagged_not_dropped():
    parsed = parse_numeric("   ")
    assert parsed.numeric.value is None
    assert parsed.needs_review is True
    assert REASON_UNPARSEABLE in parsed.reasons


def test_unknown_unit_is_not_guessed_but_kept_as_text():
    """An unknown trailing token must not be invented into a known unit."""
    parsed = parse_numeric("12.5 furlong")
    # The number survives; the unit is left empty rather than invented, and the field
    # is flagged so nobody compares 12.5 furlong against 12.5 mm by accident.
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.unit is None
    assert parsed.numeric.raw_text == "12.5 furlong"
    assert REASON_UNKNOWN_UNIT in parsed.reasons
    assert parsed.needs_review is True


def test_greater_or_equal_qualifier():
    assert parse_numeric(">=1.2").numeric.qualifier is Qualifier.GE
    assert parse_numeric(">1.2").numeric.qualifier is Qualifier.GT


def test_uncertainty_that_is_not_a_number_is_dropped_not_guessed():
    """An unreadable '±…' tail must not be invented into an uncertainty.

    断言变更披露（Codex P1-1）：原断言仅检查 ``uncertainty is None``，容忍了"丢失
    不确定度却不转复核"的缺陷；现补充 ``REASON_UNCERTAINTY_INVALID`` 与
    ``needs_review``，确保不完整的不确定度不会静默成为可消费普通数值。
    """
    parsed = parse_numeric("12.5 ± abc")
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.uncertainty is None
    assert REASON_UNCERTAINTY_INVALID in parsed.reasons
    assert parsed.needs_review is True


def test_repeated_uncertainty_markers_are_flagged_not_swallowed():
    """Two '±' markers make the page ambiguous; the field must go to review.

    断言变更披露（Codex P1-1）：原断言只查 ``uncertainty is None``，等于容忍"多段
    不确定度被默默丢掉、字段仍当普通值消费"；现要求转复核。
    """
    parsed = parse_numeric("12.5 ± 0.1 ± 0.2")
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.uncertainty is None
    assert REASON_UNCERTAINTY_INVALID in parsed.reasons
    assert parsed.needs_review is True


def test_incomplete_uncertainty_is_flagged_for_review():
    """``12.5±`` has no uncertainty value at all — it must not become a plain 12.5."""
    parsed = parse_numeric("12.5± mm")
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.uncertainty is None
    assert REASON_UNCERTAINTY_INVALID in parsed.reasons
    assert parsed.needs_review is True
    assert parsed.numeric.raw_text == "12.5± mm"


def test_non_finite_uncertainty_is_rejected():
    """``±NaN`` is not a real measurement uncertainty; it is dropped and flagged."""
    parsed = parse_numeric("12.5±NaN mm")
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.uncertainty is None
    assert REASON_UNCERTAINTY_INVALID in parsed.reasons
    assert parsed.needs_review is True


def test_negative_uncertainty_is_rejected():
    """A negative uncertainty is meaningless and must not be stored."""
    parsed = parse_numeric("12.5±-0.1 mm")
    assert parsed.numeric.value == Decimal("12.5")
    assert parsed.numeric.uncertainty is None
    assert REASON_UNCERTAINTY_INVALID in parsed.reasons
    assert parsed.needs_review is True


def test_overflowing_scientific_notation_is_flagged_not_crashing():
    """A number beyond decimal range must be flagged for review, never crash parsing."""
    parsed = parse_numeric("1e1000000000000000000")
    assert parsed.numeric.value is None
    assert parsed.needs_review is True
    assert REASON_UNPARSEABLE in parsed.reasons


def test_glyph_suggestion_is_suppressed_when_the_fix_is_still_invalid():
    """O->0 is only offered when the corrected text really is a number."""
    parsed = parse_numeric("1Oe1000000000000000000")
    assert parsed.numeric.value is None
    assert parsed.suggestions == ()
    assert REASON_UNPARSEABLE in parsed.reasons
