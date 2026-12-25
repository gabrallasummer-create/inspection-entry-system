"""Re-test values and hand-written corrections, both kept as explicit evidence.

* Slash-separated re-tests: the **later** value wins and the earlier one is retained.
  This applies to **numeric** fields only — a slash in a date, a serial number or free
  text is part of the value, so the caller states the field kind and the parser never
  guesses. Incomplete segments (``12.5/`` or ``/0.1``) or runs of slashes
  (``12.5//0.1``) are not a clean re-test either: nothing is adopted silently, the field
  is reported as not-a-retest and a human is needed.
* Strike-overs: a **clear** correction adopts the new value and keeps the old one as
  evidence; when the replacement relation is **unclear** the field is suspended for a
  human and nothing is decided here.

Pure logic: no IO, no configuration, no clock.
"""

from dataclasses import dataclass
from enum import Enum

from src.domain.extraction.types import (
    REASON_UNCLEAR_STRIKEOVER,
    RetestEvidence,
    StrikeoverClarity,
    StrikeoverEvidence,
)

SEPARATOR = "/"
_STRIKEOVER_MARKERS = ("→", "->", "=>")


class FieldKind(Enum):
    """What the text represents — decides whether a slash means "re-test"."""

    NUMERIC = "numeric"
    DATE = "date"
    CODE = "code"
    TEXT = "text"


@dataclass(frozen=True, slots=True)
class RetestOutcome:
    """Parsed re-test plus the fields derived from it."""

    evidence: RetestEvidence
    selected: str | None
    retained: tuple[str, ...]


def parse_retest(raw: str, kind: FieldKind) -> RetestEvidence:
    """Split a slash-separated reading.

    Only ``NUMERIC`` fields treat a slash as a re-test; for every other kind the slash
    is part of the value and nothing is adopted. Even for numerics, an incomplete run
    (a trailing/leading/empty segment) is **not** a clean re-test — the later value is
    not silently taken, the field is left for a human.
    """
    text = raw.strip()
    raw_parts = text.split(SEPARATOR)
    segments = tuple(part.strip() for part in raw_parts)
    non_empty = tuple(part for part in segments if part)

    if kind is not FieldKind.NUMERIC:
        return RetestEvidence(
            raw_text=raw,
            values=non_empty,
            selected=None,
            is_retest=False,
            evidence=f"{kind.value} 字段中的斜杠不算复测，保留原串 {raw!r}",
        )

    if len(raw_parts) == 1:
        return RetestEvidence(
            raw_text=raw,
            values=non_empty,
            selected=non_empty[0] if non_empty else None,
            is_retest=False,
            evidence=f"无复测分隔符，原值 {raw!r}",
        )

    if len(non_empty) != len(raw_parts):
        # A missing or repeated segment means the reading is incomplete; adopting the
        # tail would invent a value the page did not actually state.
        return RetestEvidence(
            raw_text=raw,
            values=non_empty,
            selected=None,
            is_retest=False,
            evidence=f"复测片段不完整（{raw!r}），交人工复核，不自行取值",
        )

    selected = segments[-1]
    retained = segments[:-1]
    return RetestEvidence(
        raw_text=raw,
        values=segments,
        selected=selected,
        is_retest=True,
        evidence=f"复测：取后值 {selected!r}，保留前值 {', '.join(retained)}",
    )


def parse_strikeover(raw: str) -> StrikeoverEvidence:
    """Classify a hand correction; unclear replacements are suspended, never guessed."""
    text = raw.strip()
    marker = next((item for item in _STRIKEOVER_MARKERS if item in text), None)
    if marker is None:
        return StrikeoverEvidence(
            raw_text=raw,
            old_value=None,
            new_value=None,
            clarity=StrikeoverClarity.NONE,
            needs_review=False,
            evidence="无划改标记",
        )

    left, _, right = text.partition(marker)
    old_value = left.strip() or None
    new_value = right.strip() or None
    # A value containing a separator means more than one candidate survived the strike.
    ambiguous = any(
        any(sep in value for sep in (SEPARATOR, "、", ",", ";"))
        for value in (old_value, new_value)
        if value
    )
    clear = old_value is not None and new_value is not None and not ambiguous

    if clear:
        return StrikeoverEvidence(
            raw_text=raw,
            old_value=old_value,
            new_value=new_value,
            clarity=StrikeoverClarity.CLEAR,
            needs_review=False,
            evidence=f"清晰划改：取新值 {new_value!r}，保留旧值 {old_value!r}",
        )
    return StrikeoverEvidence(
        raw_text=raw,
        old_value=old_value,
        new_value=new_value,
        clarity=StrikeoverClarity.UNCLEAR,
        needs_review=True,
        evidence=(
            f"不清晰划改（{REASON_UNCLEAR_STRIKEOVER}）：替换关系不清，交人工校对，不自行取值"
        ),
    )
