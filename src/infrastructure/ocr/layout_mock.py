"""Synthetic layout detection (fixture-level only).

Real layout analysis (and its accuracy) is out of scope. This module offers two
fixture-level entry points:

* :func:`resolve_layout` — resolve a layout from **page-bundle metadata only** (a trusted
  ``declared_layout`` or a per-page ``layout_hint``). This is what the ``layout`` stage
  consumes and it never looks at OCR tokens.
* :func:`detect_layout` / :func:`detect_layout_from_boxes` — a deterministic geometric
  classifier over token boxes, kept for a real engine / existing callers. It is *not*
  used by the M3-a2 ``layout`` stage.

The classification is intentionally simple and honest:

* two or more distinct token columns -> ``table``;
* a single column with two or more distinct rows -> ``form``;
* anything else -> ``unknown`` (which the pipeline routes to human review rather than
  guessing).

Pure logic: consumes domain value objects only, performs no IO, reads no configuration
and uses no clock.
"""

from collections.abc import Iterable

from src.domain.extraction.types import BBox, OcrToken

LAYOUT_TABLE = "table"
LAYOUT_FORM = "form"
LAYOUT_UNKNOWN = "unknown"

LAYOUT_TYPES = (LAYOUT_TABLE, LAYOUT_FORM, LAYOUT_UNKNOWN)

# A token's x/y is grouped into a column/row band when within this many pixels of an
# already established band. This is a fixture heuristic, not a calibrated parameter.
_BAND_TOLERANCE = 12.0


def resolve_layout(*, declared_layout: str | None = None, hint: str | None = None) -> str:
    """Resolve a layout from metadata: trusted declaration first, then a page hint.

    Only a value in :data:`LAYOUT_TYPES` is accepted; anything else (or nothing) yields
    ``unknown`` so the pipeline routes to human review instead of guessing.
    """
    for candidate in (declared_layout, hint):
        if candidate is None:
            continue
        folded = candidate.strip().lower()
        if folded in LAYOUT_TYPES:
            return folded
    return LAYOUT_UNKNOWN


def _distinct_bands(values: Iterable[float], tolerance: float = _BAND_TOLERANCE) -> int:
    """Count how many separated bands ``values`` form (ordered, tolerance-merged)."""
    bands: list[float] = []
    for value in sorted(values):
        if not bands or value - bands[-1] > tolerance:
            bands.append(value)
        else:
            bands[-1] = (bands[-1] + value) / 2
    return len(bands)


def detect_layout(tokens: tuple[OcrToken, ...]) -> str:
    """Classify a page's token geometry as ``table`` / ``form`` / ``unknown``."""
    if not tokens:
        return LAYOUT_UNKNOWN
    x_bands = _distinct_bands(token.bbox.x for token in tokens)
    y_bands = _distinct_bands(token.bbox.y for token in tokens)
    if x_bands >= 2:
        return LAYOUT_TABLE
    if y_bands >= 2:
        return LAYOUT_FORM
    return LAYOUT_UNKNOWN


def detect_layout_from_boxes(boxes: tuple[BBox, ...]) -> str:
    """Same classifier for callers holding boxes without token text."""
    return detect_layout(tuple(OcrToken(text="", bbox=box, confidence=0.0) for box in boxes))
