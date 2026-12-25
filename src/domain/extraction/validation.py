"""Validation framework: five rule families, data-driven, never silently passing.

The framework ships **no business constants** — no ``reasonable_min/max``, no required
field list. Whatever a rule needs is injected through :class:`ValidationContext`; when
the data a rule depends on has not been supplied the rule answers ``NOT_VALIDATED``
rather than ``PASS``, so "no rule to violate" can never masquerade as a check that
succeeded (M3 scope §4.2).

Anomalies **mark, they never discard**: a failing field is returned with its anomaly
attached and the caller keeps it for review.

Pure logic: no IO, no configuration, no clock.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum

from src.domain.extraction.types import ExtractedField, FieldAnomaly, NumericValue, Qualifier
from src.domain.extraction.units import try_convert

ANOMALY_LOW_CONFIDENCE = "low_confidence"
ANOMALY_MISSING_UNIT = "missing_unit"
ANOMALY_DIMENSION_CONFLICT = "dimension_conflict"
ANOMALY_OUT_OF_RANGE = "out_of_range"
ANOMALY_DUPLICATE_FIELD = "duplicate_field"


def _is_plain_scalar(numeric: NumericValue) -> bool:
    """Whether the range rule may compare this reading as a bare number.

    A reading carrying a qualifier (``<0.05``), an uncertainty (``12.5±0.1``) or a
    known-bad uncertainty marker is **not** a plain scalar — the range rule has no
    defined comparison for it, so it must not invent one. ``<0.05`` inside [0.04, 0.06]
    cannot be judged by comparing 0.05, because being below 0.05 does not prove being
    at least 0.04.
    """
    if numeric.qualifier is not Qualifier.NONE:
        return False
    if numeric.uncertainty is not None:
        return False
    return not numeric.uncertainty_invalid


class ValidationOutcome(Enum):
    """Result of running the framework over one field."""

    PASS = "pass"
    ANOMALY = "anomaly"
    NOT_VALIDATED = "not_validated"


@dataclass(frozen=True, slots=True)
class ValidationContext:
    """Everything a rule may need. ``None`` means "not supplied" -> not validated."""

    confidence_threshold: float | None = None
    require_unit: bool | None = None
    target_unit: str | None = None
    range_min: Decimal | None = None
    range_max: Decimal | None = None
    seen_keys: tuple[tuple[int, str | None, int | None, str | None] | None, ...] | None = None
    # Unit knowledge, injected like everything else: the framework itself owns no
    # conversion table. Without it an unknown unit is "not validated", never a defect.
    unit_table: Mapping[str, Decimal] | None = None
    unit_dimensions: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Merged outcome for one field, with every anomaly kept."""

    outcome: ValidationOutcome
    anomalies: tuple[FieldAnomaly, ...] = ()
    not_validated: tuple[str, ...] = ()


def _rule_confidence(field: ExtractedField, context: ValidationContext) -> ValidationResult:
    if context.confidence_threshold is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("confidence_threshold",))
    if field.confidence < context.confidence_threshold:
        return ValidationResult(
            ValidationOutcome.ANOMALY,
            (
                FieldAnomaly(
                    kind=ANOMALY_LOW_CONFIDENCE,
                    reason=(
                        f"confidence {field.confidence} < threshold {context.confidence_threshold}"
                    ),
                ),
            ),
        )
    return ValidationResult(ValidationOutcome.PASS)


def _rule_unit(field: ExtractedField, context: ValidationContext) -> ValidationResult:
    numeric = field.numeric
    if numeric is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("numeric_missing",))
    if context.require_unit is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("require_unit",))
    if context.require_unit and numeric.unit is None:
        return ValidationResult(
            ValidationOutcome.ANOMALY,
            (FieldAnomaly(kind=ANOMALY_MISSING_UNIT, reason="应填单位缺失"),),
        )
    return ValidationResult(ValidationOutcome.PASS)


def _rule_dimension(field: ExtractedField, context: ValidationContext) -> ValidationResult:
    numeric = field.numeric
    if numeric is None or numeric.value is None or numeric.unit is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("unit_missing",))
    if context.target_unit is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("target_unit",))
    conversion = try_convert(
        numeric.value,
        numeric.unit,
        context.target_unit,
        table=context.unit_table,
        dimensions=context.unit_dimensions,
    )
    if conversion.not_validated:
        # "unknown_unit" / "unknown_dimension": we cannot judge, so we do not blame.
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), (conversion.reason,))
    if not conversion.ok:
        # Reported separately from range problems: a wrong dimension is a different
        # defect from an out-of-range reading.
        return ValidationResult(
            ValidationOutcome.ANOMALY,
            (
                FieldAnomaly(
                    kind=ANOMALY_DIMENSION_CONFLICT,
                    reason=f"{numeric.unit!r} 不可换算到 {context.target_unit!r}",
                ),
            ),
        )
    return ValidationResult(ValidationOutcome.PASS)


def _rule_range(field: ExtractedField, context: ValidationContext) -> ValidationResult:
    numeric = field.numeric
    if numeric is None or numeric.value is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("numeric_missing",))
    if context.range_min is None and context.range_max is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("range_thresholds",))
    if not _is_plain_scalar(numeric):
        # A qualified/uncertain reading cannot be range-checked by comparing the bare
        # number: ``<0.05`` does not prove ``>= 0.04``. Report "cannot judge" and send
        # the field to review instead of inventing a verdict.
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("qualified_or_uncertain",))
    if context.target_unit is None or numeric.unit is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("range_unit",))
    conversion = try_convert(
        numeric.value,
        numeric.unit,
        context.target_unit,
        table=context.unit_table,
        dimensions=context.unit_dimensions,
    )
    if not conversion.ok or conversion.value is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("range_conversion",))
    value = conversion.value
    if context.range_min is not None and value < context.range_min:
        return ValidationResult(
            ValidationOutcome.ANOMALY,
            (
                FieldAnomaly(
                    kind=ANOMALY_OUT_OF_RANGE,
                    reason=f"{value} < range_min {context.range_min}",
                ),
            ),
        )
    if context.range_max is not None and value > context.range_max:
        return ValidationResult(
            ValidationOutcome.ANOMALY,
            (
                FieldAnomaly(
                    kind=ANOMALY_OUT_OF_RANGE,
                    reason=f"{value} > range_max {context.range_max}",
                ),
            ),
        )
    return ValidationResult(ValidationOutcome.PASS)


def _rule_duplicate(field: ExtractedField, context: ValidationContext) -> ValidationResult:
    if context.seen_keys is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("seen_keys",))
    # C1: an unnamed field has no identity to compare against; do not fabricate
    # one. A None key never matches any tuple key in ``seen_keys`` (and vice
    # versa), so unnamed fields do not cross-wire into named fields and do not
    # falsely report each other as duplicates.
    if field.field_name is None:
        return ValidationResult(ValidationOutcome.NOT_VALIDATED, (), ("field_name",))
    # F2: the duplicate key is full ownership — ``page_no + group_key +
    # record_no + field_name``. Two fields are duplicates iff they sit on the
    # same page, in the same logical record, with the same field name.
    # Different pages and/or different records never cross-wire.
    key = (field.page_no, field.group_key, field.record_no, field.field_name)
    if key in context.seen_keys:
        return ValidationResult(
            ValidationOutcome.ANOMALY,
            (FieldAnomaly(kind=ANOMALY_DUPLICATE_FIELD, reason=f"重复字段 {key}"),),
        )
    return ValidationResult(ValidationOutcome.PASS)


_RULES = (
    _rule_confidence,
    _rule_unit,
    _rule_dimension,
    _rule_range,
    _rule_duplicate,
)


def validate_field(field: ExtractedField, context: ValidationContext) -> ValidationResult:
    """Run every rule family; anomalies win over not-validated, which wins over pass."""
    anomalies: list[FieldAnomaly] = []
    not_validated: list[str] = []
    for rule in _RULES:
        result = rule(field, context)
        anomalies.extend(result.anomalies)
        not_validated.extend(result.not_validated)
    if anomalies:
        return ValidationResult(ValidationOutcome.ANOMALY, tuple(anomalies), tuple(not_validated))
    if not_validated:
        return ValidationResult(
            ValidationOutcome.NOT_VALIDATED, (), tuple(dict.fromkeys(not_validated))
        )
    return ValidationResult(ValidationOutcome.PASS)
