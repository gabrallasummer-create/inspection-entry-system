"""Accuracy verdicts: one expected field occupies exactly one slot in the denominator."""

from decimal import Decimal

from src.domain.extraction.scoring import accuracy, verdict_for
from src.domain.extraction.types import (
    BBox,
    ExpectedField,
    ExtractedField,
    FieldSource,
    NumericValue,
    Qualifier,
    VerdictLabel,
)


def _field(
    *,
    value: Decimal | None = Decimal("12.5"),
    unit: str | None = "mm",
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: Decimal | None = None,
    group_key: str | None = "g1",
    record_no: int | None = 1,
) -> ExtractedField:
    return ExtractedField(
        page_no=1,
        raw_text="12.5 mm",
        source=FieldSource.TABLE_CELL,
        confidence=0.95,
        provider="synthetic-mock-a",
        provider_version="1.0.0-fixture",
        field_name="outer_diameter",
        numeric=NumericValue(
            raw_text="12.5 mm",
            value=value,
            unit=unit,
            qualifier=qualifier,
            uncertainty=uncertainty,
        ),
        group_key=group_key,
        record_no=record_no,
        bbox=BBox(x=1.0, y=2.0, width=3.0, height=4.0),
    )


def _expected(
    *,
    value: Decimal | None = Decimal("12.5"),
    unit: str | None = "mm",
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: Decimal | None = None,
    group_key: str | None = "g1",
    record_no: int | None = 1,
) -> ExpectedField:
    return ExpectedField(
        page_no=1,
        field_name="outer_diameter",
        expected_numeric=NumericValue(
            raw_text="12.5 mm",
            value=value,
            unit=unit,
            qualifier=qualifier,
            uncertainty=uncertainty,
        ),
        group_key=group_key,
        record_no=record_no,
    )


def test_matching_field_is_correct():
    verdict = verdict_for(_expected(), _field())
    assert verdict.is_correct
    assert verdict.labels == (VerdictLabel.CORRECT,)


def test_missing_field_counts_as_missing_not_correct():
    """A field that was never extracted is an error — D10's denominator is the expectation."""
    verdict = verdict_for(_expected(), None)
    assert verdict.labels == (VerdictLabel.MISSING,)
    assert not verdict.is_correct


def test_wrong_record_is_flagged_even_when_the_value_matches():
    verdict = verdict_for(_expected(), _field(group_key="g2", record_no=9))
    assert VerdictLabel.RECORD_MISMATCH in verdict.labels


def test_qualifier_mismatch_is_a_semantics_error():
    """'<0.05' transcribed as '0.05' must not be counted correct."""
    expected = ExpectedField(
        page_no=1,
        field_name="flatness",
        expected_numeric=NumericValue(
            raw_text="<0.05", value=Decimal("0.05"), unit="mm", qualifier=Qualifier.LT
        ),
    )
    actual = _field(value=Decimal("0.05"), unit="mm", qualifier=Qualifier.NONE)
    verdict = verdict_for(expected, actual)
    assert VerdictLabel.SEMANTICS_MISMATCH in verdict.labels
    assert not verdict.is_correct


def test_lost_uncertainty_is_a_semantics_error():
    expected = _expected(value=Decimal("12.5"), uncertainty=Decimal("0.1"))
    verdict = verdict_for(expected, _field(value=Decimal("12.5"), uncertainty=None))
    assert VerdictLabel.SEMANTICS_MISMATCH in verdict.labels


def test_legal_unit_conversion_compares_equal():
    """25.4 mm equals 1 inch — a convertible unit is not an error."""
    expected = _expected(value=Decimal("1"), unit="inch")
    verdict = verdict_for(expected, _field(value=Decimal("25.4"), unit="mm"))
    assert verdict.is_correct


def test_incompatible_unit_is_reported_as_unit_mismatch():
    expected = _expected(value=Decimal("12.5"), unit="kg")
    verdict = verdict_for(expected, _field(value=Decimal("12.5"), unit="mm"))
    assert VerdictLabel.UNIT_MISMATCH in verdict.labels


def test_value_mismatch_is_flagged():
    verdict = verdict_for(_expected(), _field(value=Decimal("13.0")))
    assert VerdictLabel.VALUE_MISMATCH in verdict.labels


def test_type_mismatch_when_numeric_expected_but_absent():
    field = _field()
    field = ExtractedField(
        page_no=field.page_no,
        raw_text=field.raw_text,
        source=field.source,
        confidence=field.confidence,
        provider=field.provider,
        provider_version=field.provider_version,
        field_name=field.field_name,
        numeric=None,
        group_key=field.group_key,
        record_no=field.record_no,
    )
    verdict = verdict_for(_expected(), field)
    assert VerdictLabel.TYPE_MISMATCH in verdict.labels


def test_multiple_labels_coexist_but_the_field_counts_once():
    expected = _expected(value=Decimal("1"), unit="kg")
    actual = _field(value=Decimal("12.5"), unit="mm", group_key="g2", record_no=9)
    verdict = verdict_for(expected, actual)
    assert len(verdict.labels) >= 2
    assert VerdictLabel.RECORD_MISMATCH in verdict.labels
    assert VerdictLabel.UNIT_MISMATCH in verdict.labels
    # One field, one slot: accuracy over a single verdict is 0 or 1, never fractional.
    assert accuracy((verdict,)) == 0.0


def test_accuracy_uses_expected_fields_as_denominator():
    verdicts = (
        verdict_for(_expected(), _field()),
        verdict_for(_expected(), None),
        verdict_for(_expected(), _field(value=Decimal("99"))),
        verdict_for(_expected(), _field()),
    )
    assert accuracy(verdicts) == 0.5


def test_accuracy_of_empty_set_is_zero():
    assert accuracy(()) == 0.0


def test_unparsed_value_on_one_side_is_a_value_mismatch():
    """A golden value we could read vs an unparseable one is a mismatch, not a pass."""
    verdict = verdict_for(_expected(), _field(value=None))
    assert VerdictLabel.VALUE_MISMATCH in verdict.labels
    assert verdict.is_correct is False


def test_unit_and_semantics_defects_are_reported_together():
    """An incompatible unit stops the numeric comparison but the semantic defect is
    still recorded — dropping it would hide why the field was rejected."""
    expected = _expected(value=Decimal("1"), unit="kg", qualifier=Qualifier.LT)
    table = {"mm": Decimal("1"), "kg": Decimal("1")}
    verdict = verdict_for(expected, _field(), conversion_table=table)
    assert VerdictLabel.UNIT_MISMATCH in verdict.labels
    assert VerdictLabel.SEMANTICS_MISMATCH in verdict.labels


def _field_with(
    numeric: NumericValue,
    *,
    page_no: int = 1,
    field_name: str | None = "outer_diameter",
    group_key: str | None = "g1",
    record_no: int | None = 1,
) -> ExtractedField:
    """A field carrying an externally built numeric (e.g. the real parser output)."""
    return ExtractedField(
        page_no=page_no,
        raw_text=numeric.raw_text,
        source=FieldSource.TABLE_CELL,
        confidence=0.95,
        provider="synthetic-mock-a",
        provider_version="1.0.0-fixture",
        field_name=field_name,
        numeric=numeric,
        group_key=group_key,
        record_no=record_no,
        bbox=BBox(x=1.0, y=2.0, width=3.0, height=4.0),
    )


def test_invalid_uncertainty_is_never_counted_correct():
    """Golden 12.5 mm vs parsed '12.5± mm': invalid semantics must not be CORRECT.

    The parser flags the incomplete uncertainty ``uncertainty_invalid``; the scorer
    must honour that flag — a reading with unusable semantics is never equivalent to
    a plain golden value (Codex 反例 1).
    """
    from src.domain.extraction.parsers import parse_numeric

    parsed = parse_numeric("12.5± mm").numeric
    assert parsed is not None
    assert parsed.uncertainty_invalid is True
    assert parsed.value == Decimal("12.5")

    verdict = verdict_for(_expected(), _field_with(parsed))
    assert VerdictLabel.SEMANTICS_MISMATCH in verdict.labels
    assert verdict.is_correct is False


def test_wrong_page_or_field_name_is_not_correct():
    """Same group/record/value but different page and field name is a different field.

    A group key is not page-scoped: the verdict verifies identity instead of trusting
    the caller's pairing (Codex 反例 2).
    """
    from src.domain.extraction.parsers import parse_numeric

    parsed = parse_numeric("12.5 mm").numeric
    assert parsed is not None
    actual = _field_with(parsed, page_no=2, field_name="other_field")
    verdict = verdict_for(_expected(), actual)
    assert VerdictLabel.FIELD_IDENTITY_MISMATCH in verdict.labels
    assert verdict.is_correct is False
    # The record ownership and the value match — only the identity is wrong.
    assert VerdictLabel.RECORD_MISMATCH not in verdict.labels
    assert VerdictLabel.VALUE_MISMATCH not in verdict.labels


def test_unresolved_field_name_is_an_identity_mismatch():
    """An actual field with no field name cannot be confirmed to be the golden field."""
    from src.domain.extraction.parsers import parse_numeric

    parsed = parse_numeric("12.5 mm").numeric
    assert parsed is not None
    verdict = verdict_for(_expected(), _field_with(parsed, field_name=None))
    assert VerdictLabel.FIELD_IDENTITY_MISMATCH in verdict.labels
    assert verdict.is_correct is False


def test_cross_page_association_must_be_explicitly_injected():
    """A reading on another page only matches when a page map says so — never guessed."""
    from src.domain.extraction.parsers import parse_numeric

    parsed = parse_numeric("12.5 mm").numeric
    assert parsed is not None
    actual = _field_with(parsed, page_no=2)

    # Without a map the pages differ -> identity mismatch.
    assert VerdictLabel.FIELD_IDENTITY_MISMATCH in verdict_for(_expected(), actual).labels
    # An explicit map that associates page 2 with golden page 1 -> correct.
    verdict = verdict_for(_expected(), actual, page_map={2: 1})
    assert verdict.is_correct is True
    # A map that does not cover the page still mismatches.
    verdict = verdict_for(_expected(), actual, page_map={3: 1})
    assert VerdictLabel.FIELD_IDENTITY_MISMATCH in verdict.labels


def test_equivalent_uncertainty_across_units_is_correct():
    """25.4±2.54 mm and 1±0.1 inch are the same statement (Codex 反例 3).

    When units are normalised the uncertainty is converted with the same definitional
    factors as the centre value; comparing 2.54 against 0.1 raw would be wrong.
    """
    expected = _expected(value=Decimal("25.4"), unit="mm", uncertainty=Decimal("2.54"))
    actual = _field_with(
        NumericValue(
            raw_text="1±0.1 inch",
            value=Decimal("1"),
            unit="inch",
            uncertainty=Decimal("0.1"),
        )
    )
    verdict = verdict_for(expected, actual)
    assert verdict.is_correct is True
    assert verdict.labels == (VerdictLabel.CORRECT,)


def test_non_equivalent_uncertainty_across_units_is_a_semantics_error():
    """1±0.2 inch is not 25.4±2.54 mm — the converted spread differs."""
    expected = _expected(value=Decimal("25.4"), unit="mm", uncertainty=Decimal("2.54"))
    actual = _field_with(
        NumericValue(
            raw_text="1±0.2 inch",
            value=Decimal("1"),
            unit="inch",
            uncertainty=Decimal("0.2"),
        )
    )
    verdict = verdict_for(expected, actual)
    assert VerdictLabel.SEMANTICS_MISMATCH in verdict.labels
    assert verdict.is_correct is False


def test_uncertainty_on_one_side_only_is_a_semantics_error():
    """A bare 1 inch is not 25.4±2.54 mm, even though the centre converts equal."""
    expected = _expected(value=Decimal("25.4"), unit="mm", uncertainty=Decimal("2.54"))
    actual = _field_with(NumericValue(raw_text="1 inch", value=Decimal("1"), unit="inch"))
    verdict = verdict_for(expected, actual)
    assert VerdictLabel.SEMANTICS_MISMATCH in verdict.labels
    assert verdict.is_correct is False
