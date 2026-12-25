"""Validation framework: no business constants, and never 'pass' by omission."""

from decimal import Decimal

from src.domain.extraction.types import (
    BBox,
    ExtractedField,
    FieldSource,
    NumericValue,
    Qualifier,
)
from src.domain.extraction.units import DIMENSIONLESS
from src.domain.extraction.validation import (
    ANOMALY_DIMENSION_CONFLICT,
    ANOMALY_DUPLICATE_FIELD,
    ANOMALY_LOW_CONFIDENCE,
    ANOMALY_MISSING_UNIT,
    ANOMALY_OUT_OF_RANGE,
    ValidationContext,
    ValidationOutcome,
    validate_field,
)


def _field(
    *,
    value: Decimal | None = Decimal("12.5"),
    unit: str | None = "mm",
    confidence: float = 0.95,
    field_name: str = "outer_diameter",
    group_key: str | None = "g1",
    record_no: int | None = 1,
) -> ExtractedField:
    return ExtractedField(
        page_no=1,
        raw_text="12.5 mm",
        source=FieldSource.TABLE_CELL,
        confidence=confidence,
        provider="synthetic-mock-a",
        provider_version="1.0.0-fixture",
        field_name=field_name,
        numeric=NumericValue(raw_text="12.5 mm", value=value, unit=unit),
        group_key=group_key,
        record_no=record_no,
        bbox=BBox(x=1.0, y=2.0, width=3.0, height=4.0),
    )


def _kinds(result) -> list[str]:
    return [item.kind for item in result.anomalies]


def test_without_injected_data_everything_is_not_validated():
    """A missing template/threshold must report NOT_VALIDATED, never PASS."""
    result = validate_field(_field(), ValidationContext())
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert "confidence_threshold" in result.not_validated


def test_low_confidence_is_an_anomaly():
    result = validate_field(_field(confidence=0.10), ValidationContext(confidence_threshold=0.85))
    assert result.outcome is ValidationOutcome.ANOMALY
    assert ANOMALY_LOW_CONFIDENCE in _kinds(result)


def test_required_but_missing_unit_is_an_anomaly():
    context = ValidationContext(confidence_threshold=0.5, require_unit=True)
    result = validate_field(_field(unit=None), context)
    assert result.outcome is ValidationOutcome.ANOMALY
    assert ANOMALY_MISSING_UNIT in _kinds(result)


def test_legal_unit_conversion_is_not_a_dimension_error():
    """mm -> inch is convertible; flagging it would be a false positive on normal data."""
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="inch",
        seen_keys=(),
    )
    result = validate_field(_field(), context)
    assert ANOMALY_DIMENSION_CONFLICT not in _kinds(result)


def test_different_dimension_is_reported_as_dimension_conflict():
    """A length can never equal a mass: known units, incompatible dimensions.

    The unit knowledge is injected — the framework owns no conversion table of its own,
    so a dimension conflict can only be judged once someone declares the dimensions.
    """
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="kg",
        seen_keys=(),
        unit_table={"mm": Decimal("1"), "kg": Decimal("1")},
        unit_dimensions={"mm": "length", "kg": "mass"},
    )
    result = validate_field(_field(), context)
    assert result.outcome is ValidationOutcome.ANOMALY
    assert ANOMALY_DIMENSION_CONFLICT in _kinds(result)


def test_unknown_unit_is_not_validated_not_a_dimension_conflict():
    """An unrecognised unit is 'we cannot judge', not 'the reading is wrong'."""
    field = _field(unit="furlong")
    result = validate_field(
        field,
        ValidationContext(
            confidence_threshold=0.5, require_unit=True, target_unit="mm", seen_keys=()
        ),
    )
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert ANOMALY_DIMENSION_CONFLICT not in _kinds(result)


def test_out_of_range_is_reported_separately_from_unit_errors():
    """Range problems are their own category; they must not be folded into unit errors."""
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="mm",
        range_min=Decimal("0"),
        range_max=Decimal("10"),
        seen_keys=(),
    )
    result = validate_field(_field(value=Decimal("12.5")), context)
    assert ANOMALY_OUT_OF_RANGE in _kinds(result)
    assert ANOMALY_DIMENSION_CONFLICT not in _kinds(result)


def test_value_within_range_is_not_flagged():
    """Normal data must pass: a framework that flags everything would fake recall."""
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="mm",
        range_min=Decimal("0"),
        range_max=Decimal("100"),
        seen_keys=(),
    )
    result = validate_field(_field(value=Decimal("12.5")), context)
    assert result.outcome is ValidationOutcome.PASS


def test_value_below_the_minimum_is_out_of_range():
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="mm",
        range_min=Decimal("20"),
        seen_keys=(),
    )
    result = validate_field(_field(value=Decimal("12.5")), context)
    assert ANOMALY_OUT_OF_RANGE in _kinds(result)


def test_range_check_without_a_target_unit_is_not_validated():
    """A range cannot be checked against an unknown reference unit."""
    context = ValidationContext(
        confidence_threshold=0.5, require_unit=True, range_min=Decimal("0"), seen_keys=()
    )
    result = validate_field(_field(), context)
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert "range_unit" in result.not_validated


def test_range_check_with_an_unconvertible_unit_is_not_validated():
    """Unconvertible units make the range check impossible, not failed."""
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="furlong",
        range_min=Decimal("0"),
        seen_keys=(),
    )
    result = validate_field(_field(), context)
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert "range_conversion" in result.not_validated
    assert ANOMALY_OUT_OF_RANGE not in _kinds(result)


def test_duplicate_field_is_detected():
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=False,
        # F2: full ownership key — same page + same group + same record + same field.
        seen_keys=((1, "g1", 1, "outer_diameter"),),
    )
    result = validate_field(_field(), context)
    assert ANOMALY_DUPLICATE_FIELD in _kinds(result)


def test_unnamed_field_with_seen_keys_is_not_validated_without_duplicate():
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=False,
        seen_keys=((1, "g1", 1, None),),
    )
    result = validate_field(_field(field_name=None), context)
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert "field_name" in result.not_validated
    assert ANOMALY_DUPLICATE_FIELD not in _kinds(result)


def test_fully_configured_valid_field_passes():
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="mm",
        range_min=Decimal("0"),
        range_max=Decimal("100"),
        # F2: a different full-ownership key — different page / group / record /
        # field combo MUST NOT cross-wire into a duplicate.
        seen_keys=((2, "g0", 0, "other"),),
    )
    result = validate_field(_field(), context)
    assert result.outcome is ValidationOutcome.PASS
    assert result.anomalies == ()


def test_field_without_numeric_is_not_validated_rather_than_passed():
    field = ExtractedField(
        page_no=1,
        raw_text="—",
        source=FieldSource.FORM_FIELD,
        confidence=0.9,
        provider="synthetic-mock-a",
        provider_version="1.0.0-fixture",
        numeric=None,
    )
    result = validate_field(field, ValidationContext(confidence_threshold=0.5, require_unit=True))
    assert result.outcome is ValidationOutcome.NOT_VALIDATED


def test_dimensionless_against_length_is_a_conflict_not_a_pass():
    """A bare number cannot be silently treated as millimetres."""
    result = validate_field(
        _field(unit=DIMENSIONLESS),
        ValidationContext(
            confidence_threshold=0.5, require_unit=False, target_unit="mm", seen_keys=()
        ),
    )
    assert result.outcome is ValidationOutcome.ANOMALY
    assert ANOMALY_DIMENSION_CONFLICT in _kinds(result)


def test_qualified_reading_is_not_range_checked_as_a_plain_scalar():
    """``<0.05`` inside [0.04, 0.06] must not PASS by comparing 0.05.

    Being below 0.05 does not prove being at least 0.04, so the range rule has no
    defined comparison for a qualified reading. It reports "cannot judge" and sends the
    field to review instead of inventing a verdict (Codex P1-2).
    """
    from src.domain.extraction.parsers import parse_numeric

    numeric = parse_numeric("<0.05 mm").numeric
    assert numeric is not None and numeric.qualifier is not Qualifier.NONE
    field = ExtractedField(
        page_no=1,
        raw_text="<0.05 mm",
        source=FieldSource.TABLE_CELL,
        confidence=0.95,
        provider="synthetic-mock-a",
        provider_version="1.0.0-fixture",
        field_name="thickness",
        numeric=numeric,
    )
    context = ValidationContext(
        confidence_threshold=0.85,
        require_unit=True,
        target_unit="mm",
        range_min=Decimal("0.04"),
        range_max=Decimal("0.06"),
        seen_keys=(),
    )
    result = validate_field(field, context)
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert "qualified_or_uncertain" in result.not_validated
    assert ANOMALY_OUT_OF_RANGE not in _kinds(result)


def test_uncertain_reading_is_not_range_checked_as_a_plain_scalar():
    """``12.5±0.1`` is not a bare 12.5 — the range rule refuses to compare it."""
    from src.domain.extraction.parsers import parse_numeric

    numeric = parse_numeric("12.5±0.1 mm").numeric
    assert numeric is not None and numeric.uncertainty is not None
    field = ExtractedField(
        page_no=1,
        raw_text="12.5±0.1 mm",
        source=FieldSource.TABLE_CELL,
        confidence=0.95,
        provider="synthetic-mock-a",
        provider_version="1.0.0-fixture",
        field_name="outer_diameter",
        numeric=numeric,
    )
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="mm",
        range_min=Decimal("0"),
        range_max=Decimal("100"),
        seen_keys=(),
    )
    result = validate_field(field, context)
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert "qualified_or_uncertain" in result.not_validated


def test_invalid_uncertainty_is_not_range_checked_either():
    """A reading flagged ``uncertainty_invalid`` must not slip back into scalar compare."""
    from src.domain.extraction.parsers import parse_numeric

    numeric = parse_numeric("12.5± mm").numeric
    assert numeric is not None
    field = ExtractedField(
        page_no=1,
        raw_text="12.5± mm",
        source=FieldSource.TABLE_CELL,
        confidence=0.95,
        provider="synthetic-mock-a",
        provider_version="1.0.0-fixture",
        field_name="outer_diameter",
        numeric=numeric,
    )
    context = ValidationContext(
        confidence_threshold=0.5,
        require_unit=True,
        target_unit="mm",
        range_min=Decimal("0"),
        range_max=Decimal("100"),
        seen_keys=(),
    )
    result = validate_field(field, context)
    assert result.outcome is ValidationOutcome.NOT_VALIDATED
    assert "qualified_or_uncertain" in result.not_validated
    assert ANOMALY_OUT_OF_RANGE not in _kinds(result)
