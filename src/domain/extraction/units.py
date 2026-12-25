"""Unit conversion for measurements — the single place a number may be rescaled.

Only *definitional* length conversions are built in (1 in = 25.4 mm, 1 m = 1000 mm,
…). Unknown units are reported as **unknown** and units of a different dimension are
reported as **incompatible** — the two are deliberately distinct because the framework
must report them separately:

* unknown unit        -> "not validated" (we do not know enough to judge);
* unknown dimension   -> "not validated" (known unit, but nobody declared what it
  measures — a caller that injects units must inject their dimension too);
* different dimension -> a real defect (a length can never equal a mass);
* same dimension      -> convertible, and therefore *not* an error.

Nothing here invents a "reasonable range": ranges belong to business templates.

Values are handled as :class:`~decimal.Decimal` so ``0.1``-style measurements compare
exactly; binary floating point is never used for a measured quantity.

Pure logic: no IO, no configuration, no clock.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

# Factors relative to millimetres. These are definitions, not business rules.
_BASE_FACTORS: Mapping[str, Decimal] = {
    "mm": Decimal("1"),
    "cm": Decimal("10"),
    "m": Decimal("1000"),
    "um": Decimal("0.001"),
    "inch": Decimal("25.4"),
}

# Physical dimension of each known unit — the basis for "can these ever be equal?".
_BASE_DIMENSIONS: Mapping[str, str] = {
    "mm": "length",
    "cm": "length",
    "m": "length",
    "um": "length",
    "inch": "length",
}

# Spelling variants seen on reports; unknown units stay unknown, never guessed.
_ALIASES: Mapping[str, str] = {
    "μm": "um",
    "µm": "um",
    "微米": "um",
    "毫米": "mm",
    "厘米": "cm",
    "米": "m",
    "in": "inch",
    "inch": "inch",
    '"': "inch",
}

DIMENSIONLESS = ""

# Why a conversion did not happen. Keeping them apart is the whole point: "unknown"
# means *we cannot judge* (reported as not validated), "incompatible" means *the
# reading is wrong* (reported as an anomaly).
REASON_UNKNOWN_UNIT = "unknown_unit"
REASON_UNKNOWN_DIMENSION = "unknown_dimension"
REASON_INCOMPATIBLE_UNITS = "incompatible_units"


class UnitConversionError(ValueError):
    """Raised when a conversion is requested between incompatible/unknown units."""


def canonical_unit(unit: str | None, table: Mapping[str, Decimal] | None = None) -> str | None:
    """Fold spelling variants and return ``None`` for units we cannot place.

    ``table`` replaces the built-in factor table, so "known" follows the caller's
    table when one is supplied.
    """
    if unit is None:
        return None
    stripped = unit.strip()
    if not stripped:
        return DIMENSIONLESS
    folded = _ALIASES.get(stripped, stripped).lower()
    folded = _ALIASES.get(folded, folded)
    known_in = table if table is not None else _BASE_FACTORS
    return folded if folded in known_in else None


def dimension_of(
    unit: str | None,
    dimensions: Mapping[str, str] | None = None,
    table: Mapping[str, Decimal] | None = None,
) -> str | None:
    """Physical dimension of a unit, or ``None`` when it cannot be determined.

    ``table`` must follow the caller's factor table, otherwise a unit that is known
    *only* to the injected table would be reported as having no dimension.
    """
    folded = canonical_unit(unit, table)
    if folded is None or folded == DIMENSIONLESS:
        return None if folded is None else DIMENSIONLESS
    source = dimensions if dimensions is not None else _BASE_DIMENSIONS
    return source.get(folded)


def is_known_unit(unit: str | None, table: Mapping[str, Decimal] | None = None) -> bool:
    """Whether the unit can take part in a conversion at all."""
    return canonical_unit(unit, table) is not None


def can_convert(
    source: str | None,
    target: str | None,
    table: Mapping[str, Decimal] | None = None,
    dimensions: Mapping[str, str] | None = None,
) -> bool:
    """True when both units are known *and* share one physical dimension.

    ``table`` / ``dimensions`` let the application layer inject extra units; when given
    they replace the built-ins so nothing is silently merged.
    """
    left = canonical_unit(source, table)
    right = canonical_unit(target, table)
    if left is None or right is None:
        return False
    if DIMENSIONLESS in (left, right):
        return left == right
    source_dimension = dimension_of(source, dimensions, table)
    target_dimension = dimension_of(target, dimensions, table)
    return source_dimension is not None and source_dimension == target_dimension


def convert(
    value: Decimal,
    source: str | None,
    target: str | None,
    table: Mapping[str, Decimal] | None = None,
    dimensions: Mapping[str, str] | None = None,
) -> Decimal:
    """Rescale ``value`` from ``source`` to ``target`` using exact decimal arithmetic.

    Raises :class:`UnitConversionError` for unknown units or mismatched dimensions — a
    guess here would silently produce a plausible-looking measurement.
    """
    if not can_convert(source, target, table, dimensions):
        raise UnitConversionError(f"cannot convert {source!r} -> {target!r}")
    factors = _BASE_FACTORS if table is None else table
    left = canonical_unit(source, table)
    right = canonical_unit(target, table)
    assert left is not None and right is not None
    if left == right or DIMENSIONLESS in (left, right):
        return value
    return value * factors[left] / factors[right]


@dataclass(frozen=True, slots=True)
class UnitConversion:
    """Outcome of an attempted conversion, kept auditable instead of raising only."""

    ok: bool
    value: Decimal | None
    source: str | None
    target: str | None
    reason: str = ""

    @property
    def not_validated(self) -> bool:
        """True when we lack the knowledge to judge — reported as unvalidated, never pass.

        Both *unknown unit* and *unknown dimension* mean "cannot judge". A pair whose
        dimensions are known and different is a real defect and is **not** included.
        """
        return not self.ok and self.reason in (REASON_UNKNOWN_UNIT, REASON_UNKNOWN_DIMENSION)


def try_convert(
    value: Decimal,
    source: str | None,
    target: str | None,
    table: Mapping[str, Decimal] | None = None,
    dimensions: Mapping[str, str] | None = None,
) -> UnitConversion:
    """Convert without raising, so a caller can record an anomaly instead of crashing."""
    if canonical_unit(source, table) is None or canonical_unit(target, table) is None:
        return _failed(source, target, REASON_UNKNOWN_UNIT)
    if (
        dimension_of(source, dimensions, table) is None
        or dimension_of(target, dimensions, table) is None
    ):
        # Known units, but nobody told us what they measure: cannot judge, cannot blame.
        return _failed(source, target, REASON_UNKNOWN_DIMENSION)
    try:
        return UnitConversion(
            ok=True,
            value=convert(value, source, target, table, dimensions),
            source=source,
            target=target,
        )
    except UnitConversionError:
        return _failed(source, target, REASON_INCOMPATIBLE_UNITS)


def _failed(source: str | None, target: str | None, reason: str) -> UnitConversion:
    """One place that builds a failed conversion, so the reason set stays closed."""
    return UnitConversion(ok=False, value=None, source=source, target=target, reason=reason)
