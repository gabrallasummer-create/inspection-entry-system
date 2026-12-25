"""Frozen value objects: measurement semantics, box degeneracy, field locatability."""

from decimal import Decimal

from src.domain.extraction.types import (
    BBox,
    ExpectedField,
    ExtractedField,
    FieldSource,
    FieldVerdict,
    NumericValue,
    VerdictLabel,
)


def _numeric(**kwargs: object) -> NumericValue:
    defaults: dict[str, object] = {"raw_text": "12.5±0.1 mm", "value": Decimal("12.5")}
    defaults.update(kwargs)
    return NumericValue(**defaults)  # type: ignore[arg-type]


def test_uncertainties_are_compared_by_value():
    """12.5±0.1 and 12.5±0.2 are different statements, so they are not equivalent."""
    left = _numeric(uncertainty=Decimal("0.1"))
    assert left.has_same_semantics(_numeric(uncertainty=Decimal("0.1"))) is True
    assert left.has_same_semantics(_numeric(uncertainty=Decimal("0.2"))) is False
    assert left.has_same_semantics(_numeric(uncertainty=None)) is False


def test_invalid_uncertainty_never_has_same_semantics():
    """An unusable uncertainty (incomplete/multi-segment/NaN/negative) can never be
    confirmed equivalent — not even to another invalid one (Codex 反例 1)."""
    plain = _numeric(uncertainty=None)
    invalid = _numeric(raw_text="12.5± mm", uncertainty_invalid=True)
    assert invalid.has_same_semantics(plain) is False
    assert plain.has_same_semantics(invalid) is False
    twin = _numeric(raw_text="12.5± mm", uncertainty_invalid=True)
    assert invalid.has_same_semantics(twin) is False


def test_zero_area_box_is_degenerate():
    assert BBox(x=0.0, y=0.0, width=0.0, height=5.0).is_degenerate() is True
    assert BBox(x=0.0, y=0.0, width=5.0, height=5.0).is_degenerate() is False


def test_field_without_a_box_is_not_locatable():
    def build(bbox: BBox | None) -> ExtractedField:
        return ExtractedField(
            page_no=1,
            raw_text="12.5 mm",
            source=FieldSource.TABLE_CELL,
            confidence=0.9,
            provider="synthetic-mock-a",
            provider_version="1.0.0-fixture",
            bbox=bbox,
        )

    assert build(None).is_locatable() is False
    assert build(BBox(x=1.0, y=2.0, width=3.0, height=4.0)).is_locatable() is True


def test_verdict_counts_as_correct_only_when_no_defect_label_is_present():
    expected = ExpectedField(page_no=1, field_name="outer_diameter")
    assert FieldVerdict(expected=expected, labels=(VerdictLabel.CORRECT,)).is_correct is True
    mixed = FieldVerdict(
        expected=expected, labels=(VerdictLabel.CORRECT, VerdictLabel.UNIT_MISMATCH)
    )
    assert mixed.is_correct is False
