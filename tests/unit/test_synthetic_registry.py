"""A3-T35: the registered synthetic pages are real, readable PNGs.

The point of this test is the last one: a highlighted box is only evidence when the
**text pixels really sit at the fixture bbox origin**. A blank page (or a page whose
text floats somewhere else) would make every downstream bbox claim fiction.

Everything here is pure standard library — the PNG is parsed by hand because the unit
has a zero-new-dependency constraint (no Pillow).
"""

import struct
import zlib
from hashlib import sha256

import pytest

from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider
from src.infrastructure.ocr.synthetic_pages import (
    BACKGROUND_GRAY,
    INK_GRAY,
    PNG_SIGNATURE,
    all_pages,
    page_bytes,
)

# How far the first ink pixel of a fixture token may sit from its declared bbox
# origin. The 5x7 dot matrix starts drawing inside the first glyph, so a couple of
# columns of blank padding are expected; anything beyond this means the drawing and
# the mock bbox have drifted apart.
ORIGIN_TOLERANCE = 8


def _chunks(data: bytes) -> dict[bytes, bytes]:
    """Parse a PNG into ``{tag: payload}``, verifying every chunk CRC."""
    assert data[:8] == PNG_SIGNATURE, "not a PNG"
    chunks: dict[bytes, bytes] = {}
    offset = 8
    while offset < len(data):
        (length,) = struct.unpack(">I", data[offset : offset + 4])
        tag = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        (crc,) = struct.unpack(">I", data[offset + 8 + length : offset + 12 + length])
        assert crc == zlib.crc32(tag + payload) & 0xFFFFFFFF, f"bad CRC for {tag!r}"
        chunks[tag] = payload
        offset += 12 + length
    return chunks


def _decode_gray(data: bytes) -> tuple[int, int, bytes]:
    """Return ``(width, height, samples)`` of an 8-bit greyscale, filter-0 PNG."""
    chunks = _chunks(data)
    width, height, bit_depth, color_type, _compression, _filter, _interlace = struct.unpack(
        ">IIBBBBB", chunks[b"IHDR"]
    )
    assert bit_depth == 8 and color_type == 0, "expected 8-bit greyscale"
    raw = zlib.decompress(chunks[b"IDAT"])
    assert len(raw) == height * (width + 1), "unexpected raster size"
    samples = bytearray()
    for row in range(height):
        start = row * (width + 1)
        assert raw[start] == 0, "only filter type 0 is produced by the renderer"
        samples += raw[start + 1 : start + 1 + width]
    return width, height, bytes(samples)


def _pixel_at(samples: bytes, width: int, x: int, y: int) -> int:
    return samples[y * width + x]


def test_registry_digest_is_the_sha256_of_the_bytes_it_hands_out():
    for page in all_pages():
        data = page_bytes(page.key)
        assert page.page_digest == sha256(data).hexdigest(), page.key
        assert len(page.page_digest) == 64


def test_every_registered_page_parses_as_a_png_of_the_registered_size():
    for page in all_pages():
        data = page_bytes(page.key)
        assert data.startswith(PNG_SIGNATURE)
        width, height, samples = _decode_gray(data)
        assert (width, height) == (page.width, page.height), page.key
        assert len(samples) == page.width * page.height
        assert page.extension == "png"
        assert page.generation_version


def test_pages_are_not_blank():
    for page in all_pages():
        _width, _height, samples = _decode_gray(page_bytes(page.key))
        non_background = sum(1 for value in samples if value != BACKGROUND_GRAY)
        ink = sum(1 for value in samples if value == INK_GRAY)
        assert non_background > 200, f"{page.key} looks blank"
        assert ink > 200, f"{page.key} carries no ink pixels"


@pytest.mark.parametrize("page", all_pages(), ids=lambda page: page.key)
def test_text_is_drawn_at_the_fixture_bbox_origin(page):
    """The mock's boxes must land on real text, not on empty background."""
    width, height, samples = _decode_gray(page_bytes(page.key))
    provider = SyntheticOcrProvider()
    result = provider.extract(
        OcrPageInput(page_no=1, image_ref=page.key, width=width, height=height)
    )
    assert result.tokens, f"{page.key} produced no tokens"

    for token in result.tokens:
        x = int(token.bbox.x)
        y = int(token.bbox.y)
        box_w = int(token.bbox.width)
        box_h = int(token.bbox.height)
        assert 0 <= x < width and 0 <= y < height, token.text
        assert box_w > 0 and box_h > 0, token.text

        ink_in_box = [
            (px, py)
            for py in range(y, min(y + box_h, height))
            for px in range(x, min(x + box_w, width))
            if _pixel_at(samples, width, px, py) == INK_GRAY
        ]
        assert ink_in_box, f"{page.key}: no ink inside the box of {token.text!r}"

        nearest = min((px - x) + (py - y) for px, py in ink_in_box)
        assert nearest <= ORIGIN_TOLERANCE, (
            f"{page.key}: the first ink pixel of {token.text!r} is {nearest}px away "
            f"from the declared bbox origin ({x}, {y})"
        )
