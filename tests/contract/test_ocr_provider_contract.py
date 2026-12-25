"""Contract test for the ``OcrProvider`` port.

The point of this file is *interchangeability*: two independently written synthetic
adapters must be consumable by the exact same code, and the second one — which
pre-processes the image internally — must declare the geometry it applied so boxes can
be mapped back to the original page.

Everything here is synthetic. A green run proves the contract is implementable and that
the mapping is fail-closed; it says nothing whatsoever about real OCR accuracy.

The consumer below is deliberately minimal: M3-a1 stops at the port + domain logic, so
the adapter-facing wiring lives in the test rather than in an application service that
does not exist yet.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from src.domain.extraction.parsers import parse_numeric
from src.domain.extraction.ports import OcrProvider
from src.domain.extraction.transform import Transform
from src.domain.extraction.types import (
    REASON_BBOX_DEGENERATE,
    REASON_BBOX_OFF_PAGE,
    REASON_TRANSFORM_INVALID,
    BBox,
    BBoxSpace,
    ExtractedField,
    FieldSource,
    OcrPageInput,
    OcrResult,
    OcrToken,
)
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider
from src.infrastructure.ocr.mock_provider_alt import (
    TRANSFORM_REF,
    UPSCALE,
    SyntheticUpscalingOcrProvider,
)

# A synthetic page; image_ref is opaque to the domain and resolved by infrastructure.
PAGE = OcrPageInput(page_no=1, image_ref="SYNTHETIC-PAGE-1", width=1240, height=1754, dpi=300)

# How a consumer resolves a declared transform. In production this registry is built
# from the pre-processing record; here it holds the single transform the alt mock uses.
TRANSFORMS: Mapping[str, Transform] = {
    TRANSFORM_REF: Transform.scaling(1.0 / UPSCALE, 1.0 / UPSCALE, ref=TRANSFORM_REF),
}


def ingest(
    provider: OcrProvider,
    page: OcrPageInput,
    transforms: Mapping[str, Transform] = TRANSFORMS,
) -> tuple[ExtractedField, ...]:
    """The shared consumer: turn provider tokens into auditable fields.

    Typed against the protocol, so any adapter that satisfies it can be passed in.
    Mapping rules (fail-closed — a box that cannot be located becomes ``None``):

    * ``ORIG`` boxes need no geometry, the identity map is applied (and still clipped);
    * ``PROC`` boxes require a declared transform; an absent/unknown/invalid one means
      the field is kept without a box instead of being silently treated as original.
    """
    result = provider.extract(page)
    fields: list[ExtractedField] = []

    for token in result.tokens:
        reasons: list[str] = []
        mapped: BBox | None = None

        if token.bbox.is_degenerate():
            reasons.append(REASON_BBOX_DEGENERATE)
        elif result.bbox_space is BBoxSpace.ORIG:
            mapped = Transform.identity().apply_bbox(
                token.bbox, page_width=page.width, page_height=page.height
            )
            if mapped is None:
                reasons.append(REASON_BBOX_OFF_PAGE)
        else:
            transform = transforms.get(result.transform_ref or "")
            if result.transform_ref is None or transform is None or not transform.is_valid():
                reasons.append(REASON_TRANSFORM_INVALID)
            else:
                mapped = transform.apply_bbox(
                    token.bbox, page_width=page.width, page_height=page.height
                )
                if mapped is None:
                    reasons.append(REASON_BBOX_OFF_PAGE)

        parsed = parse_numeric(token.text)
        fields.append(
            ExtractedField(
                page_no=page.page_no,
                raw_text=token.text,
                source=FieldSource.UNKNOWN,
                confidence=token.confidence,
                provider=result.provider,
                provider_version=result.provider_version,
                numeric=parsed.numeric,
                bbox=mapped,
                provider_bbox_raw=token.bbox,
                provider_bbox_space=result.bbox_space,
                transform_ref=result.transform_ref,
                needs_review=bool(reasons) or parsed.needs_review,
                review_reasons=tuple(reasons) + parsed.reasons,
                suggestions=parsed.suggestions,
            )
        )
    return tuple(fields)


@dataclass(frozen=True)
class _BrokenGeometryProvider:
    """A synthetic adapter used only to prove the consumer fails closed."""

    bbox_space: BBoxSpace
    transform_ref: str | None
    # Locatable by default; callers that want to prove a failure pass their own boxes.
    boxes: tuple[BBox, ...] = (
        BBox(x=100.0, y=100.0, width=50.0, height=20.0),
        BBox(x=200.0, y=100.0, width=50.0, height=20.0),
    )

    @property
    def name(self) -> str:
        return "synthetic-broken-geometry"

    @property
    def version(self) -> str:
        return "1.0.0-fixture"

    def extract(self, page: OcrPageInput) -> OcrResult:
        tokens = tuple(OcrToken(text="1.0 mm", bbox=bbox, confidence=0.9) for bbox in self.boxes)
        return OcrResult(
            page_no=page.page_no,
            tokens=tokens,
            provider=self.name,
            provider_version=self.version,
            bbox_space=self.bbox_space,
            transform_ref=self.transform_ref,
        )


PROVIDERS = (SyntheticOcrProvider(), SyntheticUpscalingOcrProvider())


def _semantics(field: ExtractedField) -> tuple[object, ...]:
    """The comparable measurement semantics — deliberately excluding ``raw_text``.

    The two mocks spell the same reading differently (``12.5±0.1 mm`` vs
    ``12.5 ± 0.1 mm``), so string equality is the wrong comparison here; the value,
    unit, qualifier and uncertainty are what must survive an adapter swap.
    """
    numeric = field.numeric
    assert numeric is not None
    return (numeric.value, numeric.unit, numeric.qualifier, numeric.uncertainty)


def test_both_adapters_satisfy_the_port():
    for provider in PROVIDERS:
        assert isinstance(provider, OcrProvider), type(provider).__name__
        assert provider.name
        assert provider.version


def test_contract_holds_for_both_adapters():
    """One consumer, two adapters: page echoed, identity recorded, tokens produced."""
    for provider in PROVIDERS:
        result = provider.extract(PAGE)
        assert result.page_no == PAGE.page_no
        assert result.tokens, provider.name
        assert result.provider == provider.name
        assert result.provider_version == provider.version
        for token in result.tokens:
            assert token.text
            assert 0.0 <= token.confidence <= 1.0


def test_swapping_the_adapter_keeps_the_readings():
    """The same consumer sees the same measurements whichever adapter is plugged in."""
    from_a = ingest(PROVIDERS[0], PAGE)
    from_b = ingest(PROVIDERS[1], PAGE)
    assert len(from_a) == len(from_b) == 3
    for field_a, field_b in zip(from_a, from_b, strict=True):
        assert _semantics(field_a) == _semantics(field_b), (field_a.raw_text, field_b.raw_text)
        # The text as written on the page is preserved, not normalised away.
        assert field_a.raw_text and field_b.raw_text


def test_proc_boxes_map_back_to_the_same_original_geometry():
    """Mock B upscales internally; its declared transform must undo exactly that."""
    orig_boxes = [field.bbox for field in ingest(SyntheticOcrProvider(), PAGE)]
    mapped_boxes = [field.bbox for field in ingest(SyntheticUpscalingOcrProvider(), PAGE)]
    assert mapped_boxes == orig_boxes  # 100/120/90/24 — not the 200/240/180/48 it returned
    assert all(box is not None and box.clipped is False for box in mapped_boxes)


def test_raw_provider_box_is_never_overwritten_by_the_mapped_one():
    alt = ingest(SyntheticUpscalingOcrProvider(), PAGE)
    for field in alt:
        assert field.provider_bbox_space is BBoxSpace.PROC
        assert field.transform_ref == TRANSFORM_REF
        assert field.provider_bbox_raw is not None
        # The evidence keeps what the provider said: 2x the original geometry.
        assert field.provider_bbox_raw.x == (field.bbox.x * UPSCALE if field.bbox else None)

    direct = ingest(SyntheticOcrProvider(), PAGE)
    for field in direct:
        assert field.provider_bbox_space is BBoxSpace.ORIG
        assert field.transform_ref is None
        assert field.provider_bbox_raw == field.bbox
        assert field.is_locatable()


def test_unknown_or_missing_transform_fails_closed():
    """A PROC box with no usable transform keeps the field but drops the false box."""
    for ref in (None, "no-such-transform"):
        provider = _BrokenGeometryProvider(bbox_space=BBoxSpace.PROC, transform_ref=ref)
        fields = ingest(provider, PAGE)
        assert len(fields) == 2
        for field in fields:
            assert field.bbox is None
            assert field.is_locatable() is False
            assert field.needs_review is True
            assert REASON_TRANSFORM_INVALID in field.review_reasons
            # The provider's own box stays as evidence; only the mapping is refused.
            assert field.provider_bbox_raw is not None
            assert field.provider_bbox_space is BBoxSpace.PROC


def test_unusable_boxes_are_flagged_not_fabricated():
    boxes = (
        BBox(x=10.0, y=10.0, width=0.0, height=5.0),  # degenerate
        BBox(x=5000.0, y=10.0, width=20.0, height=10.0),  # entirely off-page
    )
    provider = _BrokenGeometryProvider(bbox_space=BBoxSpace.ORIG, transform_ref=None, boxes=boxes)
    degenerate, off_page = ingest(provider, PAGE)
    assert degenerate.bbox is None and REASON_BBOX_DEGENERATE in degenerate.review_reasons
    assert off_page.bbox is None and REASON_BBOX_OFF_PAGE in off_page.review_reasons
    # The field survives in both cases — a broken box must not delete a reading.
    assert degenerate.raw_text == off_page.raw_text == "1.0 mm"
    assert degenerate.numeric is not None and degenerate.numeric.value is not None


def test_unknown_image_ref_yields_the_fallback_without_io():
    """An unrecognised reference returns the fallback fixture; nothing is fetched."""
    unknown = OcrPageInput(page_no=9, image_ref="NOT-A-KNOWN-FIXTURE", width=100, height=100)
    for provider in PROVIDERS:
        result = provider.extract(unknown)
        assert result.tokens
        assert result.page_no == 9
