"""Numeric parsing that keeps what the page actually said.

Three promises (M3 scope §5.1):

* a measurement keeps its **qualifier** (``<0.05``) and its **uncertainty**
  (``12.5±0.1``) instead of collapsing into a bare scalar;
* an incomplete (``12.5±``), multi-segment (``12.5±0.1±0.2``) or non-finite/negative
  uncertainty is never silently adopted — the uncertainty is dropped, ``raw_text`` is
  kept and the field is flagged ``uncertainty_invalid`` so it cannot be consumed as a
  plain scalar downstream;
* ``O`` read as ``0`` is emitted as a **suggestion only** — ``applied`` stays ``False``
  and the field is flagged for review, it never silently becomes the confirmed value;
* unparseable text keeps ``raw_text`` with ``value=None`` rather than being dropped.

Pure logic: no IO, no configuration, no clock.
"""

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from src.domain.extraction.types import (
    REASON_GLYPH_SUGGESTION,
    REASON_UNCERTAINTY_INVALID,
    REASON_UNKNOWN_UNIT,
    REASON_UNPARSEABLE,
    CorrectionSuggestion,
    NumericValue,
    Qualifier,
)
from src.domain.extraction.units import canonical_unit

# A conservative prior for "this glyph confusion is likely": it is a review hint,
# not a measured accuracy — the value is never used to auto-confirm anything.
SUGGESTION_CONFIDENCE = 0.5

_QUALIFIER_TOKENS: tuple[tuple[str, Qualifier], ...] = (
    ("<=", Qualifier.LE),
    (">=", Qualifier.GE),
    ("≤", Qualifier.LE),
    ("≥", Qualifier.GE),
    ("<", Qualifier.LT),
    (">", Qualifier.GT),
)

_UNCERTAINTY_SPLIT = re.compile(r"\s*(?:±|\+/-|\+\-)\s*")
_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_TRAILING_UNIT = re.compile(r"(?P<unit>[A-Za-zμµ%°]+|[\u4e00-\u9fff]+)\s*$")


@dataclass(frozen=True, slots=True)
class ParsedNumeric:
    """Parse outcome: the value plus every hint a reviewer needs."""

    numeric: NumericValue
    suggestions: tuple[CorrectionSuggestion, ...] = ()
    needs_review: bool = False
    reasons: tuple[str, ...] = ()


def _fold(text: str) -> str:
    """NFKC-fold so full-width digits and letters become ASCII equivalents."""
    return unicodedata.normalize("NFKC", text).strip()


def _take_qualifier(text: str) -> tuple[Qualifier, str]:
    for token, qualifier in _QUALIFIER_TOKENS:
        if text.startswith(token):
            return qualifier, text[len(token) :].strip()
    return Qualifier.NONE, text


def _take_unit(text: str) -> tuple[str | None, str, str | None]:
    """Split a trailing unit off the number; unknown units are *not* guessed.

    Returns ``(unit, remainder, unknown_token)``. When the trailing word is not a known
    unit it is stripped from the number anyway (so ``12.5 furlong`` still parses as
    ``12.5``) but reported back, and the field is flagged ``unknown_unit`` instead of
    being given an invented unit.
    """
    match = _TRAILING_UNIT.search(text)
    if match is None:
        return None, text, None
    candidate = match.group("unit")
    remainder = text[: match.start()].strip()
    if canonical_unit(candidate) is None:
        return None, remainder, candidate
    return candidate, remainder, None


def _glyph_suggestion(number_text: str) -> tuple[str, bool]:
    """Return ``(corrected_text, changed)`` for an ``O`` that sits among digits.

    Only applied when the ``O`` is adjacent to a digit, which is the situation where a
    sloppy glyph is plausible; the result is offered, never adopted.
    """
    chars = list(number_text)
    changed = False
    for index, char in enumerate(chars):
        if char not in {"O", "o", "D"}:
            continue
        previous = chars[index - 1] if index > 0 else ""
        following = chars[index + 1] if index + 1 < len(chars) else ""
        if previous.isdigit() or following.isdigit():
            chars[index] = "0"
            changed = True
    return "".join(chars), changed


def parse_numeric(raw: str) -> ParsedNumeric:
    """Parse one measurement, preserving qualifier / uncertainty / original text."""
    text = _fold(raw)
    if not text:
        return ParsedNumeric(
            numeric=NumericValue(raw_text=raw or ""),
            needs_review=True,
            reasons=(REASON_UNPARSEABLE,),
        )

    qualifier, text = _take_qualifier(text)
    unit, text, unknown_unit = _take_unit(text)
    if unknown_unit is not None:
        # The number is kept, the unit is left empty and the field goes to review.
        reasons: list[str] = [REASON_UNKNOWN_UNIT]
    else:
        reasons = []

    uncertainty: Decimal | None = None
    uncertainty_invalid = False
    parts = _UNCERTAINTY_SPLIT.split(text)
    if len(parts) >= 2:
        # The number lives before the first '±'; everything after describes the
        # uncertainty and must be a single finite, non-negative value — otherwise the
        # reading is incomplete/ambiguous and must go to review rather than be silently
        # flattened into a bare scalar.
        text = parts[0].strip()
        if len(parts) > 2:
            uncertainty_invalid = True
        else:
            uncertainty_text = parts[1].strip()
            try:
                uncertainty = Decimal(uncertainty_text)
            except InvalidOperation:
                uncertainty = None
                uncertainty_invalid = True
            else:
                if not uncertainty.is_finite() or uncertainty < 0:
                    uncertainty = None
                    uncertainty_invalid = True
    if uncertainty_invalid:
        reasons.append(REASON_UNCERTAINTY_INVALID)

    suggestions: tuple[CorrectionSuggestion, ...] = ()
    value: Decimal | None = None

    candidate = text.replace(" ", "")
    if _NUMBER.match(candidate):
        try:
            value = Decimal(candidate)
        except InvalidOperation:
            value = None

    if value is None:
        corrected, changed = _glyph_suggestion(candidate)
        if changed:
            try:
                Decimal(corrected)
            except InvalidOperation:
                corrected_value = None
            else:
                corrected_value = Decimal(corrected)
            if corrected_value is not None:
                suggestions = (
                    CorrectionSuggestion(
                        original=raw,
                        suggested=corrected,
                        reason="glyph_confusion_o_to_0",
                        confidence=SUGGESTION_CONFIDENCE,
                        applied=False,
                    ),
                )
                reasons.append(REASON_GLYPH_SUGGESTION)
        if not suggestions:
            reasons.append(REASON_UNPARSEABLE)

    numeric = NumericValue(
        raw_text=raw,
        value=value,
        unit=unit,
        qualifier=qualifier,
        uncertainty=uncertainty,
        uncertainty_invalid=uncertainty_invalid,
    )
    return ParsedNumeric(
        numeric=numeric,
        suggestions=suggestions,
        needs_review=bool(suggestions)
        or value is None
        or unknown_unit is not None
        or uncertainty_invalid,
        reasons=tuple(dict.fromkeys(reasons)),
    )
