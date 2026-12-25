"""Accuracy verdicts for one golden-set field at a time.

The denominator of D10 is the **expected** field, so this module answers exactly one
question per expected field: was it right, and if not, why. Several labels may coexist
on one field (unit *and* record can both be wrong) but the field still occupies a
single slot — labels never multiply the count (M3 scope §1.1).

Three rules keep a verdict honest:

* **identity is verified, not trusted** — the actual field must sit on the golden
  field's page and carry its field name; a group key alone cannot tell two pages
  apart. Cross-page associations (a reading continued on the next page) exist but are
  supplied explicitly via ``page_map`` and never guessed;
* **value comparison is exact decimal comparison after unit normalisation** — there
  is no "tolerance": a measurement's own uncertainty is a property of the reading,
  not a licence to accept a mis-transcribed number;
* **the centre and the uncertainty move together** — ``25.4±2.54 mm`` and ``1±0.1 inch``
  are the same statement, so when units are normalised the uncertainty is converted
  with the same definitional factors as the value. When the transform cannot be
  confirmed the field is reported as a unit defect, never silently compared raw.

Pure logic: no IO, no configuration, no clock.
"""

from collections.abc import Mapping
from decimal import Decimal

from src.domain.extraction.types import (
    ExpectedField,
    ExtractedField,
    FieldVerdict,
    NumericValue,
    VerdictLabel,
)
from src.domain.extraction.units import convert, try_convert


def _same_record(expected: ExpectedField, actual: ExtractedField) -> bool:
    """Ownership must match; unresolved ownership is a mismatch, not a pass."""
    if expected.group_key is None and expected.record_no is None:
        return True
    return expected.group_key == actual.group_key and expected.record_no == actual.record_no


def _same_identity(
    expected: ExpectedField,
    actual: ExtractedField,
    page_map: Mapping[int, int] | None,
) -> bool:
    """Page and field-name identity — the pairing supplied by the caller is verified.

    The same group/record numbers on a different page, or under a different (or
    unresolved) field name, are a different field. A cross-page association must be
    injected explicitly through ``page_map`` (actual page -> golden page); without it
    page numbers must match exactly.
    """
    page = actual.page_no
    if page_map is not None:
        page = page_map.get(page, page)
    return expected.page_no == page and expected.field_name == actual.field_name


def _align(
    actual: NumericValue,
    target_unit: str | None,
    table: Mapping[str, Decimal] | None,
) -> NumericValue | None:
    """Express ``actual`` in ``target_unit``, converting value **and** uncertainty.

    Converting the centre but comparing raw uncertainties would declare
    ``25.4±2.54 mm`` and ``1±0.1 inch`` different; both numbers move together or
    neither does. Returns ``None`` when the units cannot be confirmed convertible —
    the     caller then reports a unit defect instead of comparing across dimensions.
    """
    assert actual.value is not None  # the caller compares only parseable readings
    center = try_convert(actual.value, actual.unit, target_unit, table)
    if not center.ok or center.value is None:
        return None
    uncertainty = actual.uncertainty
    if uncertainty is not None:
        # Same unit pair as the conversion that just succeeded, hence the same
        # definitional factors — converting the uncertainty with them is exact.
        uncertainty = convert(uncertainty, actual.unit, target_unit, table)
    return NumericValue(
        raw_text=actual.raw_text,
        value=center.value,
        unit=target_unit,
        qualifier=actual.qualifier,
        uncertainty=uncertainty,
        uncertainty_invalid=actual.uncertainty_invalid,
    )


def _compare_numeric(
    expected: NumericValue,
    actual: NumericValue,
    table: Mapping[str, Decimal] | None,
) -> tuple[VerdictLabel, ...]:
    labels: list[VerdictLabel] = []
    expected_value = expected.value
    actual_value = actual.value

    if expected_value is None or actual_value is None:
        if expected_value is not actual_value:
            labels.append(VerdictLabel.VALUE_MISMATCH)
        return tuple(labels)

    units_differ = (expected.unit or None) != (actual.unit or None)
    comparable = actual
    if units_differ:
        aligned = _align(actual, expected.unit, table)
        if aligned is None:
            # Incompatible or unknown units: report the unit defect and stop —
            # comparing raw numbers across dimensions would be meaningless.
            labels.append(VerdictLabel.UNIT_MISMATCH)
            if not expected.has_same_semantics(actual):
                labels.append(VerdictLabel.SEMANTICS_MISMATCH)
            return tuple(labels)
        comparable = aligned

    if not expected.has_same_semantics(comparable):
        # Covers qualifiers (``<0.05`` vs ``0.05``), missing/extra uncertainties and
        # invalid uncertainty markers — none of these may count as correct.
        labels.append(VerdictLabel.SEMANTICS_MISMATCH)
    if comparable.value != expected_value:
        labels.append(VerdictLabel.VALUE_MISMATCH)
    return tuple(labels)


def verdict_for(
    expected: ExpectedField,
    actual: ExtractedField | None,
    *,
    conversion_table: Mapping[str, Decimal] | None = None,
    page_map: Mapping[int, int] | None = None,
) -> FieldVerdict:
    """Judge one expected field. ``actual is None`` means the field was missed.

    ``page_map`` explicitly associates an actual page with a golden page (for readings
    continued across pages); it is never inferred from the data.
    """
    if actual is None:
        return FieldVerdict(expected=expected, labels=(VerdictLabel.MISSING,))

    labels: list[VerdictLabel] = []
    if not _same_identity(expected, actual, page_map):
        labels.append(VerdictLabel.FIELD_IDENTITY_MISMATCH)
    if not _same_record(expected, actual):
        labels.append(VerdictLabel.RECORD_MISMATCH)

    expected_numeric = expected.expected_numeric
    actual_numeric = actual.numeric
    if (expected_numeric is None) != (actual_numeric is None):
        labels.append(VerdictLabel.TYPE_MISMATCH)
    elif expected_numeric is not None and actual_numeric is not None:
        labels.extend(_compare_numeric(expected_numeric, actual_numeric, conversion_table))

    if not labels:
        return FieldVerdict(expected=expected, labels=(VerdictLabel.CORRECT,))
    return FieldVerdict(expected=expected, labels=tuple(dict.fromkeys(labels)))


def accuracy(verdicts: tuple[FieldVerdict, ...]) -> float:
    """Share of expected fields judged correct — the denominator is len(verdicts)."""
    if not verdicts:
        return 0.0
    correct = sum(1 for verdict in verdicts if verdict.is_correct)
    return correct / len(verdicts)
