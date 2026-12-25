"""Unit tests for the synthetic layout helpers — pure, fixture-level, no IO.

Covers both retained entry points: :func:`resolve_layout` (the metadata-only resolver
the ``layout`` stage now consumes) and the geometric :func:`detect_layout` /
:func:`detect_layout_from_boxes` classifier kept for a real engine or existing callers.
"""

from src.domain.extraction.types import BBox, OcrToken
from src.infrastructure.ocr.layout_mock import (
    LAYOUT_FORM,
    LAYOUT_TABLE,
    LAYOUT_UNKNOWN,
    detect_layout,
    detect_layout_from_boxes,
    resolve_layout,
)


def _token(x: float, y: float) -> OcrToken:
    return OcrToken(text="t", bbox=BBox(x=x, y=y, width=10.0, height=10.0), confidence=0.9)


# -- resolve_layout (metadata only) ---------------------------------------------------


def test_resolve_layout_prefers_the_trusted_declaration() -> None:
    assert resolve_layout(declared_layout="table", hint="form") == LAYOUT_TABLE
    assert resolve_layout(declared_layout="TABLE") == LAYOUT_TABLE


def test_resolve_layout_falls_back_to_the_hint_then_unknown() -> None:
    assert resolve_layout(hint="form") == LAYOUT_FORM
    assert resolve_layout(hint="  Form ") == LAYOUT_FORM
    assert resolve_layout(declared_layout="bogus", hint="table") == LAYOUT_TABLE
    assert resolve_layout(hint="not-a-layout") == LAYOUT_UNKNOWN
    assert resolve_layout() == LAYOUT_UNKNOWN
    assert resolve_layout(declared_layout="   ", hint="") == LAYOUT_UNKNOWN


# -- geometric classifier (retained) --------------------------------------------------


def test_detect_layout_classifies_columns_and_rows() -> None:
    assert detect_layout((_token(10, 10), _token(100, 10))) == LAYOUT_TABLE
    assert detect_layout((_token(10, 10), _token(10, 100))) == LAYOUT_FORM
    assert detect_layout((_token(10, 10),)) == LAYOUT_UNKNOWN
    assert detect_layout(()) == LAYOUT_UNKNOWN


def test_detect_layout_from_boxes_matches_the_token_classifier() -> None:
    columns = (BBox(x=10, y=10, width=5, height=5), BBox(x=100, y=10, width=5, height=5))
    rows = (BBox(x=10, y=10, width=5, height=5), BBox(x=10, y=100, width=5, height=5))
    assert detect_layout_from_boxes(columns) == LAYOUT_TABLE
    assert detect_layout_from_boxes(rows) == LAYOUT_FORM
    assert detect_layout_from_boxes(()) == LAYOUT_UNKNOWN
