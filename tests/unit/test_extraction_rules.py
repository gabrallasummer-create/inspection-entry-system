"""Re-test and strike-over rules: explicit evidence, unclear cases go to a human."""

from src.domain.extraction.rules import FieldKind, parse_retest, parse_strikeover
from src.domain.extraction.types import StrikeoverClarity


def test_numeric_slash_takes_the_later_value_and_keeps_the_earlier():
    outcome = parse_retest("0.50/0.52", FieldKind.NUMERIC)
    assert outcome.is_retest is True
    assert outcome.selected == "0.52"
    assert outcome.values == ("0.50", "0.52")
    assert "0.50" in outcome.evidence


def test_date_slash_is_not_a_retest():
    """A slash in a date is part of the value, not a re-measurement."""
    outcome = parse_retest("2024/06/01", FieldKind.DATE)
    assert outcome.is_retest is False
    assert outcome.selected is None


def test_serial_number_slash_is_not_a_retest():
    outcome = parse_retest("ABC/100-CUST", FieldKind.CODE)
    assert outcome.is_retest is False
    assert outcome.selected is None


def test_single_value_is_not_a_retest():
    outcome = parse_retest("0.52", FieldKind.NUMERIC)
    assert outcome.is_retest is False
    assert outcome.selected == "0.52"


def test_empty_segments_are_not_adopted():
    """``0.50/`` is an incomplete re-test — the trailing segment is missing, so the
    later value is not silently taken and the field is left for a human.

    断言变更披露（Codex P2）：原 ``test_empty_segments_are_ignored`` 只查
    ``values`` 与 ``is_retest``，未断言 ``selected``，等于容忍"过滤空前段后默默
    采纳前值"；现要求 ``selected is None``。
    """
    outcome = parse_retest("0.50/", FieldKind.NUMERIC)
    assert outcome.values == ("0.50",)
    assert outcome.is_retest is False
    assert outcome.selected is None


def test_leading_empty_segment_is_not_adopted():
    """/0.52 is also incomplete — adopting the tail would invent a value."""
    outcome = parse_retest("/0.52", FieldKind.NUMERIC)
    assert outcome.is_retest is False
    assert outcome.selected is None
    assert outcome.values == ("0.52",)


def test_repeated_slash_is_not_adopted():
    """``0.50//0.52`` has a gap; it is not a clean re-test."""
    outcome = parse_retest("0.50//0.52", FieldKind.NUMERIC)
    assert outcome.is_retest is False
    assert outcome.selected is None


def test_text_slash_is_not_a_retest():
    """A slash in free text is part of the value, not a re-measurement (Codex P2)."""
    outcome = parse_retest("合格/待定", FieldKind.TEXT)
    assert outcome.is_retest is False
    assert outcome.selected is None
    assert outcome.values == ("合格", "待定")


def test_clear_strikeover_adopts_new_value_and_keeps_old():
    outcome = parse_strikeover("12.5→13.1")
    assert outcome.clarity is StrikeoverClarity.CLEAR
    assert outcome.new_value == "13.1"
    assert outcome.old_value == "12.5"
    assert outcome.needs_review is False


def test_unclear_strikeover_is_suspended_not_guessed():
    outcome = parse_strikeover("12.5→13.1/13.2")
    assert outcome.clarity is StrikeoverClarity.UNCLEAR
    assert outcome.needs_review is True
    assert outcome.new_value is None or "/" in (outcome.new_value or "")


def test_strikeover_missing_side_is_unclear():
    assert parse_strikeover("→13.1").needs_review is True
    assert parse_strikeover("12.5→").needs_review is True


def test_no_marker_means_no_strikeover():
    outcome = parse_strikeover("12.5")
    assert outcome.clarity is StrikeoverClarity.NONE
    assert outcome.needs_review is False
