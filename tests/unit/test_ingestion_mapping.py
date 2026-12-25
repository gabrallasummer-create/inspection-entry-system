"""Pure mapping unit tests: domain value objects -> ORM rows, no database (T3/T5).

Every fixture is SYNTHETIC and built in memory; no session, no file, no clock is used
by the mapping function under test.
"""

from datetime import UTC, datetime
from decimal import Decimal

from src.application.ingestion_service import (
    ModelBinding,
    map_extracted_field,
    unresolved_ownership_field,
)
from src.domain.extraction.types import (
    REASON_UNRESOLVED_RECORD,
    BBox,
    BBoxSpace,
    ExtractedField,
    FieldSource,
    NumericValue,
    Qualifier,
)
from src.domain.extraction.validation import ValidationOutcome, ValidationResult

NOW = datetime(2026, 1, 1, tzinfo=UTC)
BINDING = ModelBinding(
    state="auto",
    model_id="syn-model-1",
    model_code="SYN-A100",
    binding_basis="auto_safe_gate",
    template_applied=True,
    guard=None,
    evidence="{}",
)


def _field(**overrides: object) -> ExtractedField:
    base: dict[str, object] = {
        "page_no": 1,
        "raw_text": "25.4±2.54 mm",
        "source": FieldSource.TABLE_CELL,
        "confidence": 0.97,
        "provider": "synthetic-mock-a",
        "provider_version": "1.0.0-fixture",
        "field_name": "field_1",
        "numeric": NumericValue(
            raw_text="25.4±2.54 mm",
            value=Decimal("25.4"),
            unit="mm",
            qualifier=Qualifier.NONE,
            uncertainty=Decimal("2.54"),
        ),
        "bbox": BBox(x=100.0, y=120.0, width=90.0, height=24.0),
        "provider_bbox_raw": BBox(x=200.0, y=240.0, width=180.0, height=48.0),
        "provider_bbox_space": BBoxSpace.PROC,
        "transform_ref": "synthetic-mock-b/scale-2x",
    }
    base.update(overrides)
    return ExtractedField(**base)  # type: ignore[arg-type]


def _map(field_obj: ExtractedField, **kwargs: object):
    return map_extracted_field(
        field_obj,
        field_id="field-id",
        page_id="page-id",
        binding=BINDING,
        validation=ValidationResult(ValidationOutcome.PASS),
        # C2: per-field template consumption. Default False; tests that
        # explicitly want True can override via kwargs.
        template_applied=kwargs.pop("template_applied", False),
        now=NOW,
        **kwargs,  # type: ignore[arg-type]
    )


def test_numeric_semantics_round_trip_without_float() -> None:
    row = _map(_field())
    assert row.normalized_value == "25.4"
    assert Decimal(row.normalized_value) == Decimal("25.4")
    assert row.value_uncertainty == "2.54"
    assert row.unit == "mm"
    assert row.value_qualifier == "none"
    assert row.uncertainty_invalid is False
    assert row.raw_text == "25.4±2.54 mm"  # raw text is never overwritten


def test_qualifier_and_invalid_uncertainty_survive() -> None:
    field_obj = _field(
        raw_text="<0.05 mm",
        numeric=NumericValue(
            raw_text="<0.05 mm",
            value=Decimal("0.05"),
            unit="mm",
            qualifier=Qualifier.LT,
            uncertainty=None,
            uncertainty_invalid=True,
        ),
    )
    row = _map(field_obj)
    assert row.value_qualifier == "<"
    assert row.uncertainty_invalid is True
    assert row.value_uncertainty is None


def test_scientific_notation_is_preserved_as_text() -> None:
    field_obj = _field(
        raw_text="1.2E-3 inch",
        numeric=NumericValue(raw_text="1.2E-3 inch", value=Decimal("1.2E-3"), unit="inch"),
    )
    row = _map(field_obj)
    assert Decimal(row.normalized_value) == Decimal("1.2E-3")


def test_both_boxes_and_transform_are_retained() -> None:
    row = _map(_field())
    assert (row.bbox_x, row.bbox_y, row.bbox_width, row.bbox_height) == (100.0, 120.0, 90.0, 24.0)
    assert (
        row.provider_bbox_raw_x,
        row.provider_bbox_raw_y,
        row.provider_bbox_raw_width,
        row.provider_bbox_raw_height,
    ) == (200.0, 240.0, 180.0, 48.0)
    assert row.provider_bbox_space == "PROC"
    assert row.transform_ref == "synthetic-mock-b/scale-2x"


def test_non_locatable_box_stays_null_without_fabrication() -> None:
    row = _map(_field(bbox=None, provider_bbox_raw=None))
    assert row.bbox_x is None and row.bbox_y is None
    assert row.bbox_clipped is False


def test_cross_record_isolation_two_rows_keep_their_own_ownership() -> None:
    first = _field(group_key="g1", record_no=1, field_name="thickness")
    second = _field(group_key="g2", record_no=2, field_name="length")
    row_first = _map(first)
    row_second = _map(second)
    assert (row_first.group_key, row_first.record_no) == ("g1", 1)
    assert (row_second.group_key, row_second.record_no) == ("g2", 2)
    # Neither row absorbed the other's ownership.
    assert row_first.group_key != row_second.group_key


def test_unresolved_ownership_is_suspended_not_filled_down() -> None:
    field_obj = unresolved_ownership_field(_field(group_key=None, record_no=None, field_name=None))
    row = _map(field_obj)
    assert row.group_key is None and row.record_no is None
    assert row.needs_review is True
    assert REASON_UNRESOLVED_RECORD in row.review_reasons


def test_not_validated_is_recorded_as_evidence_and_forces_review() -> None:
    """R2 返修: ``not_validated`` 既记录到 review_reasons 也必须强制 needs_review.

    旧行为「not_validated 永不变 PASS」在本返修期间收紧为「not_validated 必然触发
    needs_review」——一个无模板规则或无模板列支撑的字段不应静默地通过最终落库。
    """
    field_obj = _field()
    row = map_extracted_field(
        field_obj,
        field_id="f",
        page_id="p",
        binding=BINDING,
        validation=ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("range_thresholds",)),
        template_applied=False,
        now=NOW,
    )
    assert "not_validated:range_thresholds" in row.review_reasons
    assert row.needs_review is True


def test_anomaly_marks_needs_review() -> None:
    from src.domain.extraction.types import FieldAnomaly

    field_obj = _field()
    row = map_extracted_field(
        field_obj,
        field_id="f",
        page_id="p",
        binding=BINDING,
        validation=ValidationResult(
            ValidationOutcome.ANOMALY, (FieldAnomaly(kind="low_confidence", reason="x"),)
        ),
        template_applied=False,
        now=NOW,
    )
    assert row.needs_review is True
    assert "low_confidence" in row.review_reasons


def test_model_binding_evidence_is_copied_through() -> None:
    # C2: per-field template_applied is now passed explicitly; ``_map``'s
    # default is False, so we opt in here to assert the True path.
    row = _map(_field(), template_applied=True)
    assert row.model_bound_id == "syn-model-1"
    assert row.model_state == "auto"
    assert row.model_binding_basis == "auto_safe_gate"
    assert row.model_template_applied is True


def test_model_template_applied_defaults_to_false_when_not_consumed() -> None:
    """C2: per-field default is False; callers must opt in via ``template_applied=True``."""
    row = _map(_field())
    assert row.model_template_applied is False
