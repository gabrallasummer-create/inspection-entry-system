"""Second deterministic synthetic OCR adapter (mock B) — proves the port is swappable.

The point of a second adapter is a contract test: the *same* consumer code must work
against both. Mock B differs in exactly one observable way — it performs its own
geometry (a 2x upscale) and therefore returns boxes in the **PROC** space, declaring
the transform needed to map them back.

That declaration is the behaviour under test: a provider that rescales internally must
say so, otherwise a consumer would wrongly assume the identity transform and store
upscaled boxes as if they were original-page coordinates.

No network, no configuration reads, no clock.
"""

from src.domain.extraction.types import BBox, BBoxSpace, OcrPageInput, OcrResult, OcrToken

NAME = "synthetic-mock-b"
VERSION = "1.0.0-fixture"

# PROC -> ORIG for this adapter: divide by UPSCALE.
UPSCALE = 2.0
TRANSFORM_REF = "synthetic-mock-b/scale-2x"

_FIXTURES: dict[str, tuple[tuple[str, BBox, float], ...]] = {
    "SYNTHETIC-PAGE-1": (
        # Same readings as mock A, same ORIG geometry once divided by UPSCALE.
        ("12.5 ± 0.1 mm", BBox(x=200.0, y=240.0, width=180.0, height=48.0), 0.96),
        ("< 0.05 mm", BBox(x=200.0, y=320.0, width=160.0, height=48.0), 0.94),
        ("SYN-A100", BBox(x=200.0, y=400.0, width=240.0, height=52.0), 0.98),
    ),
}
_FALLBACK: tuple[tuple[str, BBox, float], ...] = (
    ("0.00 mm", BBox(x=20.0, y=20.0, width=80.0, height=40.0), 0.50),
)


class SyntheticUpscalingOcrProvider:
    """A fixed-response adapter whose boxes live in its own pre-processed space."""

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
        """Return the fixture with boxes in PROC space and the transform declared."""
        rows = _FIXTURES.get(page.image_ref, _FALLBACK)
        tokens = tuple(
            OcrToken(text=text, bbox=bbox, confidence=confidence) for text, bbox, confidence in rows
        )
        return OcrResult(
            page_no=page.page_no,
            tokens=tokens,
            provider=self.name,
            provider_version=self.version,
            bbox_space=BBoxSpace.PROC,
            transform_ref=TRANSFORM_REF,
        )
