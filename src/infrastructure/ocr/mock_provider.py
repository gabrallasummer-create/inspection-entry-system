"""Deterministic synthetic OCR adapter (mock A).

Why this exists: M3-a1 must exercise the whole extraction contract **without** a real
engine, real credentials or real scans. The responses below are fixed synthetic
fixtures, so they prove the *contract* (tokens, boxes, provider identity) and nothing
else — they are never evidence of OCR accuracy.

Boxes are returned in the **ORIG** space because this adapter receives the original
image and performs no geometry of its own; the transform is therefore the identity.

No network, no configuration reads, no clock.
"""

from src.domain.extraction.types import BBox, BBoxSpace, OcrPageInput, OcrResult, OcrToken

NAME = "synthetic-mock-a"
VERSION = "1.0.0-fixture"

# Synthetic fixtures only — every value is fabricated for tests and must be labelled
# SYNTHETIC wherever it is surfaced to a human.
_FIXTURES: dict[str, tuple[tuple[str, BBox, float], ...]] = {
    "SYNTHETIC-PAGE-1": (
        ("12.5±0.1 mm", BBox(x=100.0, y=120.0, width=90.0, height=24.0), 0.97),
        ("<0.05 mm", BBox(x=100.0, y=160.0, width=80.0, height=24.0), 0.95),
        ("SYN-A100", BBox(x=100.0, y=200.0, width=120.0, height=26.0), 0.99),
    ),
    "SYNTHETIC-PAGE-2": (
        ("1.25E-3 inch", BBox(x=80.0, y=100.0, width=110.0, height=24.0), 0.93),
        ("3/O/5", BBox(x=80.0, y=140.0, width=60.0, height=24.0), 0.88),
    ),
}
_FALLBACK: tuple[tuple[str, BBox, float], ...] = (
    ("0.00 mm", BBox(x=10.0, y=10.0, width=40.0, height=20.0), 0.50),
)


class SyntheticOcrProvider:
    """A fixed-response adapter implementing the ``OcrProvider`` port."""

    def __init__(self, name: str = NAME, version: str = VERSION) -> None:
        self._name = name
        self._version = version

    @property
    def name(self) -> str:
        return self._name

    @property
    def version(self) -> str:
        return self._version

    def extract(self, page: OcrPageInput) -> OcrResult:
        """Return the fixture for ``page.image_ref``; boxes are already in ORIG space."""
        rows = _FIXTURES.get(page.image_ref, _FALLBACK)
        tokens = tuple(
            OcrToken(text=text, bbox=bbox, confidence=confidence) for text, bbox, confidence in rows
        )
        return OcrResult(
            page_no=page.page_no,
            tokens=tokens,
            provider=self.name,
            provider_version=self.version,
            bbox_space=BBoxSpace.ORIG,
            transform_ref=None,
        )
