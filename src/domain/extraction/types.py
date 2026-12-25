"""Frozen value objects for the OCR extraction pipeline.

Design rules enforced by these types (see ADR 0003 and the M3 scope document):

* **Nothing is silently corrected.** A glyph confusion such as ``O`` read as ``0``
  only ever produces a :class:`CorrectionSuggestion` with ``applied=False``; the
  original string stays in ``raw_text``.
* **Numeric semantics are preserved.** A measurement keeps its ``qualifier``
  (``<``, ``<=``, ``>``, ``>=``) and its ``uncertainty`` (``±x``) instead of being
  flattened into a bare scalar — ``<0.05`` must never become ``0.05`` silently.
* **Coordinate evidence is retained.** Every field keeps the provider's *original*
  box, the space that box was expressed in, and the id of the transform used to map
  it. A degenerate box is never replaced by a fabricated one.
* **Record ownership is explicit.** ``group_key`` / ``record_no`` / ``row_no`` /
  ``col_no`` identify which record a value belongs to; when ownership cannot be
  resolved the field is suspended rather than filled in.

Pure logic: no IO, no configuration, no clock.
"""

import math
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class Qualifier(Enum):
    """Comparison operator carried by a measurement (``<0.05``, ``>=1.2``)."""

    NONE = "none"
    LT = "<"
    LE = "<="
    GT = ">"
    GE = ">="


class BBoxSpace(Enum):
    """Which pixel space a box is expressed in.

    ``ORIG`` is the canonical render of the page (or the native image); ``PROC`` is a
    pre-processed derived image. Provider output may live in either, so the space is
    always recorded alongside the box instead of being assumed.
    """

    ORIG = "ORIG"
    PROC = "PROC"


class FieldSource(Enum):
    """Where on the page the value was taken from."""

    TABLE_CELL = "table_cell"
    FORM_FIELD = "form_field"
    HEADER = "header"
    FOOTNOTE = "footnote"
    UNKNOWN = "unknown"


class StrikeoverClarity(Enum):
    """Whether a hand-written correction is legible enough to adopt."""

    CLEAR = "clear"
    UNCLEAR = "unclear"
    NONE = "none"


# Review / anomaly reason codes (stable strings so downstream can branch on them).
REASON_UNRESOLVED_RECORD = "unresolved_record"
REASON_BBOX_OFF_PAGE = "bbox_off_page"
REASON_BBOX_DEGENERATE = "bbox_degenerate"
REASON_TRANSFORM_INVALID = "transform_invalid"
REASON_GLYPH_SUGGESTION = "glyph_suggestion_needs_review"
REASON_UNCLEAR_STRIKEOVER = "unclear_strikeover"
REASON_UNPARSEABLE = "unparseable_numeric"
REASON_UNKNOWN_UNIT = "unknown_unit"
REASON_UNCERTAINTY_INVALID = "uncertainty_invalid"


@dataclass(frozen=True, slots=True)
class Point:
    """A single point in some pixel space."""

    x: float
    y: float


@dataclass(frozen=True, slots=True)
class BBox:
    """Axis-aligned rectangle; ``clipped`` marks that it was cut by a page border."""

    x: float
    y: float
    width: float
    height: float
    clipped: bool = False

    def corners(self) -> tuple[Point, Point, Point, Point]:
        """Return the four corners — transforms must run on corners, not on x/y/w/h."""
        return (
            Point(self.x, self.y),
            Point(self.x + self.width, self.y),
            Point(self.x + self.width, self.y + self.height),
            Point(self.x, self.y + self.height),
        )

    def is_degenerate(self) -> bool:
        """Zero-area or non-finite boxes cannot locate anything on the page."""
        if not all(math.isfinite(value) for value in (self.x, self.y, self.width, self.height)):
            return True
        return self.width <= 0 or self.height <= 0


@dataclass(frozen=True, slots=True)
class NumericValue:
    """A parsed measurement: value plus the semantics that make it comparable.

    ``value`` is ``None`` when the text cannot be parsed — the raw string is still
    kept so a reviewer sees what was on the page. ``uncertainty_invalid`` is set when
    an uncertainty was present but unusable (incomplete, multi-segment, non-finite or
    negative): in that case ``uncertainty`` is ``None`` **and** the flag distinguishes
    "no uncertainty stated" from "an uncertainty was stated but could not be used", so
    a consumer can refuse to treat the reading as a plain scalar.
    """

    raw_text: str
    value: Decimal | None = None
    unit: str | None = None
    qualifier: Qualifier = Qualifier.NONE
    uncertainty: Decimal | None = None
    uncertainty_invalid: bool = False

    def has_same_semantics(self, other: "NumericValue") -> bool:
        """Compare qualifier/uncertainty so ``<0.05`` != ``0.05`` and ``12.5±0.1`` != ``12.5``.

        An invalid uncertainty (incomplete, multi-segment, non-finite or negative) can
        never be confirmed equivalent — not even to another invalid one — so
        ``uncertainty_invalid`` on **either** side means the semantics differ. Callers
        must pass values already expressed in the same unit: uncertainty numbers are
        compared as-is, with no conversion happening here.
        """
        if self.uncertainty_invalid or other.uncertainty_invalid:
            return False
        if self.qualifier is not other.qualifier:
            return False
        if (self.uncertainty is None) != (other.uncertainty is None):
            return False
        if self.uncertainty is not None and other.uncertainty is not None:
            return self.uncertainty == other.uncertainty
        return True


@dataclass(frozen=True, slots=True)
class CorrectionSuggestion:
    """A proposed fix that has **not** been adopted.

    ``applied`` is always ``False`` for glyph confusions: ``O``→``0`` may only be
    suggested, never silently confirmed.
    """

    original: str
    suggested: str
    reason: str
    confidence: float
    applied: bool = False


@dataclass(frozen=True, slots=True)
class RetestEvidence:
    """Re-test values separated by ``/``: the later value wins, earlier is retained."""

    raw_text: str
    values: tuple[str, ...]
    selected: str | None
    is_retest: bool
    evidence: str


@dataclass(frozen=True, slots=True)
class StrikeoverEvidence:
    """A struck-through value with the previous value kept as evidence."""

    raw_text: str
    old_value: str | None
    new_value: str | None
    clarity: StrikeoverClarity
    needs_review: bool
    evidence: str


@dataclass(frozen=True, slots=True)
class FieldAnomaly:
    """A problem attached to a field; anomalies mark, they never discard."""

    kind: str
    reason: str


@dataclass(frozen=True, slots=True)
class OcrPageInput:
    """A page handed to a provider.

    ``image_ref`` is an opaque reference resolved by the infrastructure layer — the
    domain never opens files. Geometry is carried explicitly so a provider can map
    its boxes without IO.
    """

    page_no: int
    image_ref: str
    width: int
    height: int
    dpi: int | None = None


@dataclass(frozen=True, slots=True)
class OcrToken:
    """One recognised text run plus its box in the space the provider used."""

    text: str
    bbox: BBox
    confidence: float


@dataclass(frozen=True, slots=True)
class OcrResult:
    """Provider output for one page.

    ``bbox_space`` states where the returned boxes live; consumers must map them
    through the recorded transform instead of assuming the original image space.
    """

    page_no: int
    tokens: tuple[OcrToken, ...]
    provider: str
    provider_version: str
    bbox_space: BBoxSpace
    transform_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractedField:
    """A single extracted value with everything needed to audit it later."""

    page_no: int
    raw_text: str
    source: FieldSource
    confidence: float
    provider: str
    provider_version: str
    field_name: str | None = None
    numeric: NumericValue | None = None
    # Record ownership (a page may hold several packages / several records).
    group_key: str | None = None
    record_no: int | None = None
    row_no: int | None = None
    col_no: int | None = None
    # Coordinate evidence.
    bbox: BBox | None = None
    provider_bbox_raw: BBox | None = None
    provider_bbox_space: BBoxSpace = BBoxSpace.ORIG
    transform_ref: str | None = None
    # Review state.
    needs_review: bool = False
    review_reasons: tuple[str, ...] = ()
    anomalies: tuple[FieldAnomaly, ...] = ()
    suggestions: tuple[CorrectionSuggestion, ...] = ()

    def is_locatable(self) -> bool:
        """True when a real box exists that can be highlighted on the page."""
        return self.bbox is not None and not self.bbox.is_degenerate()


@dataclass(frozen=True, slots=True)
class ExpectedField:
    """One ground-truth row from a golden set — the unit of the accuracy denominator."""

    page_no: int
    field_name: str
    expected_numeric: NumericValue | None = None
    group_key: str | None = None
    record_no: int | None = None


class VerdictLabel(Enum):
    """Why a field was counted as wrong; several labels may coexist on one field."""

    CORRECT = "correct"
    MISSING = "missing"
    TYPE_MISMATCH = "type_mismatch"
    # The actual field is not the field the golden set asked about (wrong page or
    # wrong/unknown field name) — a different defect from wrong record ownership.
    FIELD_IDENTITY_MISMATCH = "field_identity_mismatch"
    RECORD_MISMATCH = "record_mismatch"
    VALUE_MISMATCH = "value_mismatch"
    UNIT_MISMATCH = "unit_mismatch"
    SEMANTICS_MISMATCH = "semantics_mismatch"


@dataclass(frozen=True, slots=True)
class FieldVerdict:
    """Outcome for exactly one expected field.

    An expected field occupies **one** slot in the denominator: labels describe why
    it failed but never multiply the count.
    """

    expected: ExpectedField
    labels: tuple[VerdictLabel, ...]

    @property
    def is_correct(self) -> bool:
        return self.labels == (VerdictLabel.CORRECT,)
