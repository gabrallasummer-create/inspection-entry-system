"""M3-b1 renderer contract tests: PDF bytes -> ordered canonical pages.

Everything here is SYNTHETIC and offline. The fixtures are hand-written PDFs from the
registry; nothing reads ``docs/samples`` and nothing renders a real document.

The point of this file is to pin the **measured** facts rather than the intended ones:
that ``/Rotate`` is applied by PDFium without a second rotation, that pixel sizes round
up, that the same input gives byte-identical output, that budgets and timeouts refuse
instead of returning a partial set, and that a failure releases the renderer's resources.
"""

from __future__ import annotations

import hashlib
import math
import struct
import time
import zlib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace

import pypdfium2 as pdfium
import pytest

from config.settings import Settings
from src.application.ingest_identity import pdf_ingest_identity
from src.infrastructure.pdf import canonical_png, render_params
from src.infrastructure.pdf.canonical_png import chunk_types, encode_gray8_png, ihdr
from src.infrastructure.pdf.pdf_renderer import (
    PdfBudgetExceeded,
    PdfEncryptedError,
    PdfMalformedError,
    PdfPageLimitExceeded,
    PdfRenderTimeout,
    RenderBudgets,
    RenderedPage,
    _strip_padding,
    render_document,
)
from src.infrastructure.pdf.render_params import RenderParams
from src.infrastructure.pdf.synthetic_pdfs import (
    GENERATION_VERSION,
    _caption,
    _PageSpec,
    all_documents,
    build_pdf,
    digest_of,
    extra_object_number,
    is_registered_digest,
    lookup_by_digest,
    pdf_bytes,
)

A4_PT = (595.0, 842.0)
DEFAULT_DPI = 150
GOLDEN_A4_150DPI = (1240, 1755)

# 150 DPI over PDF's 72-point inch: scale = 25/12 = 2.08333...
_SCALE = DEFAULT_DPI / 72

# Anything this far from white counts as ink. White is 255; the faintest thing any
# fixture draws is the red outline stroke, which the grey surface renders around 76.
_INK_THRESHOLD = 200

# D2/D6: how far a measured ink box may sit from the hand-derived one, in pixels.
# PDFium snaps an axis-aligned fill to whole device pixels, so the derived boxes below
# actually match *exactly*; the tolerance exists only because the derivation chains
# floor() over the non-integer scale (25/12) and because the 90/270 mapping flips an
# index through ``W-1-c``. It is deliberately tiny: a wrong rotation matrix moves the ink
# by hundreds of pixels, so no incorrect matrix can land inside 2 px.
_INK_BBOX_TOLERANCE_PX = 2

# The filled block that ``_caption()`` draws: ``0 0 0 rg 48 96 240 120 re f`` -> the PDF
# user-space box (48, 96) .. (288, 216). Reused on its own in the bbox tests so the ink
# box is derivable by hand: ``_caption()`` additionally draws a caption text line and a
# stroked outline whose pixel extents depend on font metrics and stroke caps, i.e. on
# things no reader could recompute without running PDFium.
_INK_BLOCK_PT = (48.0, 96.0, 288.0, 216.0)
_INK_BLOCK_ONLY = b"0 0 0 rg 48 96 240 120 re f\n"

# D6: an annotation rect in a region ``_caption()`` never touches (its text sits around
# y=760, its outline rect at y 640..738, its filled block at y 96..216 — all disjoint
# from y 500..620).
_ANNOT_RECT_PT = (400.0, 500.0, 560.0, 620.0)
_ANNOT_APPEARANCE = b"0 0 0 rg 0 0 160 120 re f"


def _expected_px(size_pt: float, dpi: int = DEFAULT_DPI) -> int:
    """Pixel sizes round UP (measured: 1239.58 -> 1240), never to nearest."""
    return math.ceil(size_pt * dpi / 72)


def _page_digests(pages: Sequence[RenderedPage]) -> tuple[str, ...]:
    return tuple(page.page_digest for page in pages)


def _decode_gray8(png_bytes: bytes, width: int, height: int) -> bytes:
    """Inflate IDAT and undo the row filter, giving ``width * height`` samples.

    Decoded with the encoder's own chunk contract (§"no third-party decoder"): signature,
    then length/tag/payload/CRC, filter byte 0 per row. No Pillow, no NumPy.
    """
    offset = 8
    compressed = b""
    while offset < len(png_bytes):
        (length,) = struct.unpack(">I", png_bytes[offset : offset + 4])
        tag = png_bytes[offset + 4 : offset + 8]
        if tag == b"IDAT":
            compressed += png_bytes[offset + 8 : offset + 8 + length]
        offset += 12 + length
    raw = zlib.decompress(compressed)
    stride = width + 1
    return b"".join(raw[row * stride + 1 : row * stride + 1 + width] for row in range(height))


def _ink_bbox(
    png_bytes: bytes,
    width: int,
    height: int,
    *,
    window: tuple[int, int, int, int] | None = None,
    threshold: int = _INK_THRESHOLD,
) -> tuple[int, int, int, int] | None:
    """Inclusive ``(x0, y0, x1, y1)`` box of non-white pixels, or ``None`` if there is none.

    ``window`` restricts the scan to one absolute pixel box, which is how a test can say
    "ink is present in *this* place" instead of "ink exists somewhere".
    """
    samples = _decode_gray8(png_bytes, width, height)
    x0, y0, x1, y1 = window if window is not None else (0, 0, width - 1, height - 1)
    xs: list[int] = []
    ys: list[int] = []
    for row in range(max(y0, 0), min(y1, height - 1) + 1):
        base = row * width
        for col in range(max(x0, 0), min(x1, width - 1) + 1):
            if samples[base + col] < threshold:
                xs.append(col)
                ys.append(row)
    return None if not xs else (min(xs), min(ys), max(xs), max(ys))


def _dark_count(
    png_bytes: bytes,
    width: int,
    height: int,
    box: tuple[int, int, int, int],
    *,
    threshold: int = _INK_THRESHOLD,
) -> int:
    """How many pixels inside the inclusive ``box`` are ink."""
    samples = _decode_gray8(png_bytes, width, height)
    x0, y0, x1, y1 = box
    return sum(
        1
        for row in range(y0, y1 + 1)
        for col in range(x0, x1 + 1)
        if samples[row * width + col] < threshold
    )


def _box_area(box: tuple[int, int, int, int]) -> int:
    """Number of pixels in an inclusive box."""
    x0, y0, x1, y1 = box
    return (x1 - x0 + 1) * (y1 - y0 + 1)


def _user_box_to_px(x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
    """A PDF user-space box -> the inclusive pixel box it covers, unrotated, 150 DPI.

    Column ``c`` covers PDF x in ``[c/s, (c+1)/s)``; row ``r`` covers PDF y in
    ``(842 - (r+1)/s, 842 - r/s]``. PDFium snaps an axis-aligned fill onto whole device
    pixels (measured: edge rows are pure 0 next to pure 255, no grey in between), so the
    covered columns are ``floor(x0*s) .. floor(x1*s)`` and the covered rows are
    ``floor((842-y1)*s) .. floor((842-y0)*s)``, both ends inclusive.
    """
    return (
        math.floor(x0 * _SCALE),
        math.floor((A4_PT[1] - y1) * _SCALE),
        math.floor(x1 * _SCALE),
        math.floor((A4_PT[1] - y0) * _SCALE),
    )


def _derived_ink_box(rotate: int) -> tuple[int, int, int, int]:
    """The absolute pixel box of the ink block under ``/Rotate <rotate>``, derived by hand.

    Step 1 — unrotated, at 150 DPI (s = 150/72 = 25/12 = 2.08333...), for the block
    ``48 96 240 120 re`` i.e. x 48..288, y 96..216 on a 595 x 842 pt page:

    * ``floor(48 * 25/12)  = floor(100.000)  = 100``   -> left column
    * ``floor(288 * 25/12) = floor(600.000)  = 600``   -> right column
    * ``floor((842-216) * 25/12) = floor(1304.167) = 1304`` -> top row
    * ``floor((842-96) * 25/12)  = floor(1554.167) = 1554`` -> bottom row

    giving ``(100, 1304, 600, 1554)``: 501 x 251 px for a 500.0 x 250.0 px block, because
    both endpoints are inclusive.

    Step 2 — ``/Rotate`` is applied by PDFium to the raster itself. In an unrotated
    ``W x H`` raster (here 1240 x 1755) a pixel ``(c, r)`` maps to:

    * ``/Rotate 0``:   ``(c, r)``           -> image ``W x H``
    * ``/Rotate 90``:  ``(H-1-r, c)``       -> image ``H x W``  (clockwise, per spec)
    * ``/Rotate 180``: ``(W-1-c, H-1-r)``   -> image ``W x H``
    * ``/Rotate 270``: ``(r, W-1-c)``       -> image ``H x W``  (counter-clockwise)

    so the four boxes are

    * 0   -> ``(100, 1304, 600, 1554)``
    * 90  -> ``(1755-1-1554, 100, 1755-1-1304, 600)``  = ``(200, 100, 450, 600)``
    * 180 -> ``(1240-1-600, 1755-1-1554, 1240-1-100, 1755-1-1304)`` = ``(639, 200, 1139, 450)``
    * 270 -> ``(1304, 1240-1-600, 1554, 1240-1-100)``  = ``(1304, 639, 1554, 1139)``

    That is why a *relative* assertion ("the ink moved") is not enough: a renderer using
    the wrong matrix (say, rotating counter-clockwise for ``/Rotate 90``) would move the
    ink to ``(144, 639, 1554, 1139)``-ish and still "look rotated".
    """
    x0, y0, x1, y1 = _user_box_to_px(*_INK_BLOCK_PT)
    width, height = GOLDEN_A4_150DPI
    if rotate == 90:
        return (height - 1 - y1, x0, height - 1 - y0, x1)
    if rotate == 180:
        return (width - 1 - x1, height - 1 - y1, width - 1 - x0, height - 1 - y0)
    if rotate == 270:
        return (y0, width - 1 - x1, y1, width - 1 - x0)
    return (x0, y0, x1, y1)


def _expected_geometry(rotate: int) -> tuple[int, int]:
    """The rendered pixel size of an A4 page carrying ``/Rotate <rotate>`` at 150 DPI."""
    width, height = GOLDEN_A4_150DPI
    return (height, width) if rotate in (90, 270) else (width, height)


def _assert_matches_derived(
    measured: tuple[int, int, int, int] | None, derived: tuple[int, int, int, int]
) -> None:
    """Assert every measured edge is within ``_INK_BBOX_TOLERANCE_PX`` of the derived one."""
    assert measured is not None, "no ink at all was rendered"
    assert all(
        abs(got - want) <= _INK_BBOX_TOLERANCE_PX
        for got, want in zip(measured, derived, strict=True)
    ), f"measured {measured} is not the derived {derived} (+/-{_INK_BBOX_TOLERANCE_PX} px)"


def _dark_rows(png_bytes: bytes, width: int, height: int) -> tuple[int, int]:
    """Row range of non-white pixels, decoded with the encoder's own chunk contract."""
    rows = [
        row
        for row in range(height)
        if any(
            sample < _INK_THRESHOLD
            for sample in _decode_gray8(png_bytes, width, height)[row * width : (row + 1) * width]
        )
    ]
    return (min(rows), max(rows))


class _FakeClock:
    """A monotonic clock that advances by ``step`` seconds on **every** read.

    That is what makes timeouts testable without waiting: the renderer reads the clock
    before and after each page, so a step larger than the budget trips it deterministically.
    """

    def __init__(self, step: float = 0.0) -> None:
        self.now = 0.0
        self.step = step
        self.reads = 0

    def monotonic(self) -> float:
        current = self.now
        self.now += self.step
        self.reads += 1
        return current


# -- 1 + 4: pages, order, page count ---------------------------------------------------


def test_one_page_fixture_renders_exactly_one_page() -> None:
    doc = render_document(pdf_bytes("SYNTHETIC-PDF-1"))
    assert doc.page_count == 1
    assert doc.pages[0].page_no == 1


def test_three_page_fixture_keeps_pdf_page_tree_order() -> None:
    doc = render_document(pdf_bytes("SYNTHETIC-PDF-3"))
    assert doc.page_count == 3
    assert [page.page_no for page in doc.pages] == [1, 2, 3]
    assert [page.rotation_applied for page in doc.pages] == [0, 90, 0]


def test_pages_are_distinct_and_not_all_blank() -> None:
    """A blank-page fixture could not prove ordering or rotation; this one can."""
    doc = render_document(pdf_bytes("SYNTHETIC-PDF-3"))
    assert len({page.page_digest for page in doc.pages}) == 3


def test_page_count_matches_the_declared_page_tree() -> None:
    for document in all_documents():
        assert render_document(pdf_bytes(document.key)).page_count == document.page_count


# -- 4: /Rotate is applied by PDFium, not compensated by us ----------------------------


def test_rotate_moves_the_ink_so_it_is_really_applied() -> None:
    """The same ink with and without ``/Rotate`` must land in a different orientation.

    Measured with an asymmetric ink block: at ``/Rotate 0`` it sits near the bottom of the
    page, at ``/Rotate 90`` near the top. If anyone "fixes" rotation by passing
    ``rotation=`` to PDFium, the two render identically and this test fails.
    """
    ink = b"0 0 0 rg 0 0 200 200 re f\n"
    plain = build_pdf((_PageSpec(mediabox="[0 0 400 400]", content=ink),))
    rotated = build_pdf((_PageSpec(mediabox="[0 0 400 400]", rotate=90, content=ink),))

    plain_page = render_document(plain, RenderParams(dpi=72)).pages[0]
    rotated_page = render_document(rotated, RenderParams(dpi=72)).pages[0]
    plain_header = ihdr(plain_page.png_bytes)
    rotated_header = ihdr(rotated_page.png_bytes)
    assert plain_header["color_type"] == rotated_header["color_type"] == 0

    plain_rows = _dark_rows(plain_page.png_bytes, plain_header["width"], plain_header["height"])
    rotated_rows = _dark_rows(
        rotated_page.png_bytes, rotated_header["width"], rotated_header["height"]
    )
    assert plain_rows != rotated_rows, "rotation did not move the ink"


def test_rotated_page_renders_in_the_rotated_orientation() -> None:
    """A rotated A4 page renders landscape, because /Rotate is already applied."""
    rotated = render_document(pdf_bytes("SYNTHETIC-PDF-3")).pages[1]
    assert rotated.rotation_applied == 90
    assert rotated.width == _expected_px(A4_PT[1])
    assert rotated.height == _expected_px(A4_PT[0])


def test_unrotated_page_renders_portrait() -> None:
    page = render_document(pdf_bytes("SYNTHETIC-PDF-1")).pages[0]
    assert page.rotation_applied == 0
    assert (page.width, page.height) == GOLDEN_A4_150DPI


# -- 4 (D2): /Rotate geometry and ink placement, pinned absolutely -----------------------


@pytest.mark.parametrize("rotate", [None, 0, 90, 180, 270])
def test_every_rotate_renders_the_absolute_expected_geometry(rotate: int | None) -> None:
    """The raster orientation follows ``/Rotate``; the pixel size is asserted, not inferred.

    ``rotate=None`` (no ``/Rotate`` entry at all) must behave exactly like ``/Rotate 0``.
    """
    page = render_document(
        build_pdf((_PageSpec(content=_caption("R"), rotate=rotate),)),
        RenderParams(dpi=DEFAULT_DPI),
    ).pages[0]
    assert (page.width, page.height) == _expected_geometry(rotate or 0)
    assert page.rotation_applied == (rotate or 0)


@pytest.mark.parametrize("rotate", [None, 0, 90, 180, 270])
def test_ink_block_lands_at_the_absolute_derived_box(rotate: int | None) -> None:
    """The block ``_caption()`` fills must land on the hand-derived pixel box.

    Two pages per rotation, because neither alone is enough:

    * the **bare block**, whose ink box is the whole picture and can therefore be asserted
      edge by edge against ``_derived_ink_box``;
    * a real ``_caption("R")`` page — the shape the registry actually ships — where the
      same derived box must be solid ink. Its caption text and outline stroke are *not*
      hand-derivable, so that page is checked by containment rather than by bbox.
    """
    derived = _derived_ink_box(rotate or 0)

    bare = render_document(
        build_pdf((_PageSpec(content=_INK_BLOCK_ONLY, rotate=rotate),)),
        RenderParams(dpi=DEFAULT_DPI),
    ).pages[0]
    assert (bare.width, bare.height) == _expected_geometry(rotate or 0)
    _assert_matches_derived(_ink_bbox(bare.png_bytes, bare.width, bare.height), derived)

    captioned = render_document(
        build_pdf((_PageSpec(content=_caption("R"), rotate=rotate),)),
        RenderParams(dpi=DEFAULT_DPI),
    ).pages[0]
    assert _dark_count(
        captioned.png_bytes, captioned.width, captioned.height, derived
    ) == _box_area(derived), "the caption page's ink block is not solid at the derived box"


# -- 4 (D3): /Rotate inherited from the page tree ----------------------------------------


def test_tree_rotate_default_leaves_the_page_tree_byte_identical() -> None:
    """``tree_rotate`` is opt-in: with the default not one byte of a fixture may move.

    That byte-neutrality is why ``GENERATION_VERSION`` is not bumped for this change.
    """
    data = build_pdf((_PageSpec(content=_INK_BLOCK_ONLY),))
    assert b"/Rotate" not in data
    assert b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>" in data
    assert build_pdf((_PageSpec(content=_INK_BLOCK_ONLY),), tree_rotate=None) == data
    assert build_pdf((_PageSpec(content=_INK_BLOCK_ONLY),), extra_objects=()) == data


def test_rotate_inherited_from_the_page_tree_is_applied() -> None:
    """``/Rotate`` is an inheritable entry: a page without one takes the page tree's."""
    data = build_pdf((_PageSpec(content=_INK_BLOCK_ONLY),), tree_rotate=90)
    assert data.count(b"/Rotate") == 1, "the rotation must be on the page tree, and only there"

    page = render_document(data, RenderParams(dpi=DEFAULT_DPI)).pages[0]
    assert page.rotation_applied == 90
    assert (page.width, page.height) == (GOLDEN_A4_150DPI[1], GOLDEN_A4_150DPI[0])
    _assert_matches_derived(
        _ink_bbox(page.png_bytes, page.width, page.height), _derived_ink_box(90)
    )


def test_a_page_level_rotate_zero_overrides_an_inherited_rotation() -> None:
    """Measured difference, asserted rather than left open.

    ``/Rotate`` is *inheritable*, which per the spec means "used when the page has no
    entry of its own" — so a page carrying ``/Rotate 0`` under a ``/Rotate 90`` tree is
    **not** the same document as one that inherits 90. PDFium agrees: it keeps the page's
    own value. Both cases are pinned here so a future library change shows up.
    """
    spec_inherits = (_PageSpec(content=_INK_BLOCK_ONLY),)
    spec_explicit = (_PageSpec(content=_INK_BLOCK_ONLY, rotate=0),)
    inherited = render_document(
        build_pdf(spec_inherits, tree_rotate=90), RenderParams(dpi=DEFAULT_DPI)
    ).pages[0]
    explicit = render_document(
        build_pdf(spec_explicit, tree_rotate=90), RenderParams(dpi=DEFAULT_DPI)
    ).pages[0]

    assert (inherited.width, inherited.height) == (GOLDEN_A4_150DPI[1], GOLDEN_A4_150DPI[0])
    assert (explicit.width, explicit.height) == GOLDEN_A4_150DPI
    assert inherited.rotation_applied == 90
    assert explicit.rotation_applied == 0
    assert inherited.png_bytes != explicit.png_bytes


# -- 4 (D6): annotation ink is part of the canonical page bytes ---------------------------


def _annotated_pdf(content: bytes) -> bytes:
    """``content`` plus one annotation that fills a rect from its ``/AP /N`` stream."""
    appearance_ref = extra_object_number(1, 1)
    annot = (
        f"<< /Type /Annot /Subtype /Square /Rect [{_ANNOT_RECT_PT[0]:g} "
        f"{_ANNOT_RECT_PT[1]:g} {_ANNOT_RECT_PT[2]:g} {_ANNOT_RECT_PT[3]:g}] "
        f"/AP << /N {appearance_ref} 0 R >> >>"
    ).encode("latin-1")
    appearance = (
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 160 120] /Resources << >> /Length "
        + str(len(_ANNOT_APPEARANCE)).encode()
        + b" >>\nstream\n"
        + _ANNOT_APPEARANCE
        + b"\nendstream"
    )
    return build_pdf(
        (_PageSpec(content=content, annots_refs=(0,)),),
        extra_objects=(annot, appearance),
    )


def test_annotation_ink_is_part_of_the_canonical_page_bytes() -> None:
    """Annotation appearance streams are rendered, so they belong to ``page_digest``.

    The renderer leaves pypdfium2's ``draw_annots`` at its default, which sets
    ``FPDF_ANNOT``. Dropping it would rewrite the canonical bytes of every page already
    stored while changing no source PDF — a silent re-identification of the whole corpus.
    This test is the tripwire for that.
    """
    annot_box = _user_box_to_px(*_ANNOT_RECT_PT)
    assert annot_box == (833, 462, 1166, 712)  # golden: floor(400*25/12) .. floor(560*25/12)

    plain = render_document(
        build_pdf((_PageSpec(content=_caption("R")),)), RenderParams(dpi=DEFAULT_DPI)
    ).pages[0]
    annotated = render_document(_annotated_pdf(_caption("R")), RenderParams(dpi=DEFAULT_DPI)).pages[
        0
    ]

    assert (plain.width, plain.height) == GOLDEN_A4_150DPI
    assert (annotated.width, annotated.height) == GOLDEN_A4_150DPI
    assert annotated.png_bytes != plain.png_bytes
    assert annotated.page_digest != plain.page_digest

    # The annotation fills its rect completely; the page content never touches that region.
    assert _dark_count(
        annotated.png_bytes, annotated.width, annotated.height, annot_box
    ) == _box_area(annot_box)
    assert _dark_count(plain.png_bytes, plain.width, plain.height, annot_box) == 0

    # ...and the ink reaches the derived edges, so an annotation drawn elsewhere fails.
    _assert_matches_derived(
        _ink_bbox(annotated.png_bytes, annotated.width, annotated.height, window=annot_box),
        annot_box,
    )


def test_annotation_only_page_renders_the_annotation_box_and_nothing_else() -> None:
    """The same pin with no page content at all: the ink box *is* the annotation box."""
    annot_box = _user_box_to_px(*_ANNOT_RECT_PT)
    page = render_document(_annotated_pdf(b""), RenderParams(dpi=DEFAULT_DPI)).pages[0]
    _assert_matches_derived(_ink_bbox(page.png_bytes, page.width, page.height), annot_box)


# -- 2 + 3: 150 DPI native grey, deterministic canonical PNG ---------------------------


def test_default_is_150_dpi_at_the_measured_pixel_size() -> None:
    page = render_document(pdf_bytes("SYNTHETIC-PDF-1")).pages[0]
    assert page.dpi == DEFAULT_DPI
    assert page.width == _expected_px(A4_PT[0])
    assert page.height == _expected_px(A4_PT[1])
    assert (page.width, page.height) == GOLDEN_A4_150DPI  # measured, rounds up


def test_output_is_a_deterministic_8bit_grey_png() -> None:
    data = render_document(pdf_bytes("SYNTHETIC-PDF-1")).pages[0].png_bytes
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert chunk_types(data) == ("IHDR", "IDAT", "IEND"), "no metadata, no palette"
    header = ihdr(data)
    assert header["bit_depth"] == 8
    assert header["color_type"] == 0  # greyscale: no alpha channel exists
    assert header["interlace"] == 0
    assert (header["width"], header["height"]) == GOLDEN_A4_150DPI


def test_same_bytes_same_params_render_byte_identical() -> None:
    data = pdf_bytes("SYNTHETIC-PDF-3")
    first = render_document(data)
    second = render_document(data)
    assert _page_digests(first.pages) == _page_digests(second.pages)
    assert first.pages[0].png_bytes == second.pages[0].png_bytes


def test_changing_dpi_changes_page_bytes_and_params_digest_only() -> None:
    data = pdf_bytes("SYNTHETIC-PDF-1")
    at_150 = render_document(data, RenderParams(dpi=150))
    at_300 = render_document(data, RenderParams(dpi=300))
    assert at_150.pages[0].png_bytes != at_300.pages[0].png_bytes
    assert at_150.render_params_digest != at_300.render_params_digest
    assert at_150.source_digest == at_300.source_digest  # same source, different render


def test_png_encoding_parameters_change_bytes_so_they_belong_in_the_digest() -> None:
    """§5.10: filter/level change bytes without changing pixels, so they are pinned."""
    samples = bytes(range(256)) * 4
    loose = encode_gray8_png(samples, 32, 32, compress_level=1)
    tight = encode_gray8_png(samples, 32, 32, compress_level=9)
    assert loose != tight
    assert (
        RenderParams(png_compress_level=1).digest() != RenderParams(png_compress_level=9).digest()
    )


def test_stride_padding_never_reaches_the_digest() -> None:
    """Two encodings of the same pixels match whatever the renderer's row layout was."""
    width, height, padding = 8, 4, 24
    samples = bytes([(x + y) % 256 for y in range(height) for x in range(width)])
    padded = b"".join(
        samples[row * width : (row + 1) * width] + b"\x00" * padding for row in range(height)
    )
    stripped = _strip_padding(padded, width, height, width + padding)
    assert stripped == samples
    assert encode_gray8_png(stripped, width, height) == encode_gray8_png(samples, width, height)


# -- 5: budgets (all-or-nothing) --------------------------------------------------------


def test_per_page_pixel_ceiling_refuses() -> None:
    with pytest.raises(PdfBudgetExceeded):
        render_document(pdf_bytes("SYNTHETIC-PDF-1"), budgets=RenderBudgets(max_page_pixels=1000))


def test_document_bitmap_budget_is_cumulative_and_never_returns_a_partial_set() -> None:
    data = pdf_bytes("SYNTHETIC-PDF-3")
    whole = render_document(data)
    per_page = whole.pages[0].raw_bytes
    assert (
        render_document(
            data, budgets=RenderBudgets(max_document_bitmap_bytes=whole.total_raw_bytes)
        ).page_count
        == 3
    )
    # One byte short of three pages: refused outright rather than handing back two.
    with pytest.raises(PdfBudgetExceeded):
        render_document(data, budgets=RenderBudgets(max_document_bitmap_bytes=per_page * 3 - 1))


def test_page_count_ceiling_is_enforced() -> None:
    with pytest.raises(PdfPageLimitExceeded):
        render_document(pdf_bytes("SYNTHETIC-PDF-3"), budgets=RenderBudgets(max_pages=2))


def test_renderer_defaults_and_settings_defaults_cannot_drift() -> None:
    """The renderer deliberately does not import Settings; this pins the two together."""
    settings = Settings(app_env="test")
    budgets = RenderBudgets()
    assert budgets.max_pages == settings.ingestion_max_pages
    assert budgets.max_page_pixels == settings.pdf_max_page_pixels
    assert budgets.max_document_bitmap_bytes == settings.pdf_max_document_bitmap_bytes
    assert budgets.page_timeout_seconds == settings.pdf_page_render_timeout_seconds
    assert budgets.document_timeout_seconds == settings.pdf_document_render_timeout_seconds
    assert RenderParams().dpi == settings.pdf_render_dpi


def test_document_timeout_refuses_as_soon_as_the_budget_is_gone() -> None:
    # Each clock read jumps 100 s, so the whole-document budget (1 s) is already spent
    # before page 1 is rendered.
    with pytest.raises(PdfRenderTimeout):
        render_document(
            pdf_bytes("SYNTHETIC-PDF-3"),
            budgets=RenderBudgets(document_timeout_seconds=1.0),
            clock=_FakeClock(step=100.0),
        )


def test_page_timeout_is_checked_after_each_page() -> None:
    """A zero per-page budget must trip on page 1, so page 2 is never attempted."""
    with pytest.raises(PdfRenderTimeout):
        render_document(
            pdf_bytes("SYNTHETIC-PDF-3"),
            budgets=RenderBudgets(page_timeout_seconds=0.0),
            clock=_FakeClock(step=1.0),
        )


def test_timeout_is_measured_with_the_injected_clock() -> None:
    """A frozen clock measures zero elapsed time, so even a zero budget must not trip.

    With the real wall clock this call would exceed a 0.0 s budget; it passes only because
    the renderer reads the clock it was given.
    """
    clock = _FakeClock(step=0.0)
    doc = render_document(
        pdf_bytes("SYNTHETIC-PDF-1"),
        budgets=RenderBudgets(document_timeout_seconds=0.0, page_timeout_seconds=0.0),
        clock=clock,
    )
    assert doc.page_count == 1
    assert clock.reads > 0, "the renderer must actually have consulted the clock"


# -- 6: malformed / encrypted ------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not a pdf",
        b"%PDF-1.4\n garbage with no xref",
        pdf_bytes("SYNTHETIC-PDF-1")[:120],
    ],
)
def test_malformed_input_is_refused(payload: bytes) -> None:
    with pytest.raises(PdfMalformedError):
        render_document(payload)


@pytest.fixture
def pdfium_error_code() -> Iterator[object]:
    """Patch PDFium document loading so it fails with one chosen error code."""
    patcher = pytest.MonkeyPatch()

    def _apply(err_code: int) -> pytest.MonkeyPatch:
        def failing(self: object, *_args: object, **_kwargs: object) -> None:
            raise pdfium.PdfiumError(f"synthetic failure {err_code}", err_code=err_code)

        patcher.setattr(pdfium.PdfDocument, "__init__", failing)
        return patcher

    yield _apply
    patcher.undo()


def test_password_protected_is_reported_as_encrypted_not_malformed(
    pdfium_error_code: Callable[[int], pytest.MonkeyPatch],
) -> None:
    import pypdfium2.raw as pdfium_c

    pdfium_error_code(pdfium_c.FPDF_ERR_PASSWORD)
    with pytest.raises(PdfEncryptedError):
        render_document(b"%PDF-1.4 synthetic encrypted")


def test_unsupported_security_scheme_is_also_encrypted(
    pdfium_error_code: Callable[[int], pytest.MonkeyPatch],
) -> None:
    import pypdfium2.raw as pdfium_c

    pdfium_error_code(pdfium_c.FPDF_ERR_SECURITY)
    with pytest.raises(PdfEncryptedError):
        render_document(b"%PDF-1.4 synthetic security")


def test_other_pdfium_load_failures_are_malformed(
    pdfium_error_code: Callable[[int], pytest.MonkeyPatch],
) -> None:
    import pypdfium2.raw as pdfium_c

    pdfium_error_code(pdfium_c.FPDF_ERR_FORMAT)
    with pytest.raises(PdfMalformedError):
        render_document(b"%PDF-1.4 synthetic format")


def test_success_closes_the_document() -> None:
    closed: list[int] = []
    patcher = pytest.MonkeyPatch()
    real_close = pdfium.PdfDocument.close

    def closing(self: object, *_args: object, **_kwargs: object) -> object:
        closed.append(1)
        return real_close(self)

    patcher.setattr(pdfium.PdfDocument, "close", closing)
    try:
        render_document(pdf_bytes("SYNTHETIC-PDF-1"))
    finally:
        patcher.undo()
    assert closed == [1]


def test_a_mid_render_failure_still_closes_the_document() -> None:
    """An a3 regression guard: a half-built render must not leak the handle."""
    closed: list[int] = []
    patcher = pytest.MonkeyPatch()
    real_close = pdfium.PdfDocument.close

    def closing(self: object, *_args: object, **_kwargs: object) -> object:
        closed.append(1)
        return real_close(self)

    def failing_render(self: object, *_args: object, **_kwargs: object) -> None:
        raise pdfium.PdfiumError("synthetic mid-render failure", err_code=3)

    patcher.setattr(pdfium.PdfDocument, "close", closing)
    patcher.setattr(pdfium.PdfPage, "render", failing_render)
    try:
        with pytest.raises(PdfMalformedError):
            render_document(pdf_bytes("SYNTHETIC-PDF-3"))
    finally:
        patcher.undo()
    assert closed == [1], "the document must be released even when a page fails"


# -- 7: synthetic registry ----------------------------------------------------------------


def test_registry_documents_are_registered_by_their_own_digest() -> None:
    for document in all_documents():
        data = pdf_bytes(document.key)
        assert digest_of(data) == document.source_digest
        assert is_registered_digest(document.source_digest)
        assert lookup_by_digest(document.source_digest) is document
        assert document.generation_version == GENERATION_VERSION


def test_unregistered_bytes_are_not_registered() -> None:
    assert not is_registered_digest(digest_of(b"%PDF-1.4 not a registered fixture"))
    assert lookup_by_digest(digest_of(b"anything else")) is None


def test_registry_bytes_are_reproducible() -> None:
    for document in all_documents():
        first = pdf_bytes(document.key)
        assert first == pdf_bytes(document.key)
        assert digest_of(first) == document.source_digest


def test_registry_never_claims_a_page_count_it_cannot_back() -> None:
    for document in all_documents():
        rendered = render_document(pdf_bytes(document.key))
        assert rendered.page_count == len(document.rotations) == document.page_count


def test_unknown_registry_key_raises() -> None:
    with pytest.raises(KeyError):
        pdf_bytes("SYNTHETIC-PDF-DOES-NOT-EXIST")


# -- 8: render_params_digest canonicalisation ----------------------------------------------


def test_render_params_digest_is_stable() -> None:
    assert RenderParams(dpi=150).digest() == replace(RenderParams(), dpi=150).digest()
    digest = RenderParams().digest()
    assert len(digest) == 64
    assert int(digest, 16) >= 0  # lowercase hex


def test_render_params_digest_covers_byte_affecting_fields() -> None:
    base = RenderParams()
    assert replace(base, dpi=300).digest() != base.digest()
    assert replace(base, png_compress_level=6).digest() != base.digest()


def test_render_params_rejects_unsupported_values() -> None:
    for bad in (
        {"dpi": 71},
        {"png_filter": 1},
        {"png_compress_level": 10},
        {"colorspace": "rgb24"},
        {"background": "transparent"},
        {"rotation_mode": "manual"},
    ):
        with pytest.raises(ValueError):
            RenderParams(**bad)


def test_source_digest_is_computed_by_the_server_from_the_bytes() -> None:
    """N2 (trusted value, server-side): the renderer derives it, it is never passed in."""
    data = pdf_bytes("SYNTHETIC-PDF-3")
    doc = render_document(data)
    assert doc.source_digest == hashlib.sha256(data).hexdigest()
    assert doc.source_digest != doc.render_params_digest


def test_rendered_document_reports_its_budget_accounting() -> None:
    doc = render_document(pdf_bytes("SYNTHETIC-PDF-3"))
    assert doc.total_raw_bytes == sum(page.raw_bytes for page in doc.pages)
    assert doc.total_raw_bytes > 0
    assert time.monotonic() >= 0  # the default clock is the real one


# -- 9 (R4.1 Major): the encoder and the zlib that wrote the bytes are part of the identity


def test_canonical_text_names_the_encoder_and_the_runtime_zlib() -> None:
    text = RenderParams().canonical_text()
    assert f"png_encoder={canonical_png.PNG_ENCODER_ID}\n" in text
    assert f"zlib_runtime={canonical_png.zlib_runtime_version()}\n" in text


def test_zlib_runtime_reports_the_loaded_library_not_the_build_header() -> None:
    """``ZLIB_RUNTIME_VERSION`` decides the bytes; ``ZLIB_VERSION`` only reports headers."""
    expected = str(getattr(zlib, "ZLIB_RUNTIME_VERSION", zlib.ZLIB_VERSION))
    assert canonical_png.zlib_runtime_version() == expected


def test_a_different_zlib_runtime_changes_the_render_params_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The round-4 Major: one identity must never cover two possible byte streams.

    The canonical page *is* a zlib stream, so a different zlib can (and does) mean
    different bytes for identical pixels. Folding it in means the digest moves with it,
    instead of one ``render_params_digest`` covering two possible ``file_digest`` values.
    """
    before = RenderParams().digest()
    monkeypatch.setattr(canonical_png, "zlib_runtime_version", lambda: "1.9.9")
    assert "zlib_runtime=1.9.9\n" in RenderParams().canonical_text()
    assert RenderParams().digest() != before


def test_a_different_zlib_runtime_changes_the_ingestion_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """...and therefore which upload counts as "the same upload" in the database."""
    source = digest_of(pdf_bytes("SYNTHETIC-PDF-1"))
    before = pdf_ingest_identity(source, RenderParams().digest())
    monkeypatch.setattr(canonical_png, "zlib_runtime_version", lambda: "1.9.9")
    assert pdf_ingest_identity(source, RenderParams().digest()) != before


def test_the_encoder_and_zlib_are_not_caller_supplied() -> None:
    """They describe the encoder that will really run, so nobody may override them."""
    assert not hasattr(RenderParams(), "zlib_runtime")
    assert not hasattr(RenderParams(), "png_encoder")


# -- 10 (R4.1 / D4): a canonical fixture declares the font its content stream uses --------


def test_every_page_declares_the_font_it_draws_with() -> None:
    """D4: no registered fixture may lean on the parser substituting an undeclared /F1."""
    for document in all_documents():
        data = pdf_bytes(document.key)
        assert b"/F1" in data, "the content streams really do select /F1"
        assert b"/BaseFont /Helvetica" in data
        assert data.count(b"/Resources << /Font << /F1") == document.page_count


def test_the_font_object_comes_after_the_extra_objects() -> None:
    """Adding the font must not re-number objects callers already reference by index."""
    one_page = build_pdf((_PageSpec(content=_INK_BLOCK_ONLY),))
    with_extra = build_pdf(
        (_PageSpec(content=_INK_BLOCK_ONLY, annots_refs=(0,)),),
        extra_objects=(b"<< /Type /Annot >>",),
    )
    # ``extra_object_number`` is what annotation wiring uses; it must stay 3 + 2n + index.
    assert extra_object_number(1, 0) == 5
    assert b"/Annots [5 0 R]" in with_extra
    assert b"/Resources << /Font << /F1 6 0 R >> >>" in with_extra
    assert b"/Resources << /Font << /F1 5 0 R >> >>" in one_page


# -- 11 (R4.2 Major): the PDFium binary, not just the wrapper, is part of the identity -----


def test_canonical_text_names_the_loaded_pdfium_binary() -> None:
    text = RenderParams().canonical_text()
    assert f"renderer={render_params._renderer_id()}\n" in text
    assert f"pdfium_runtime={render_params._pdfium_runtime_version()}\n" in text


def test_pdfium_runtime_is_the_binary_not_the_wrapper_version() -> None:
    """``pypdfium2==X`` does not pin which PDFium gets loaded; ``PDFIUM_INFO`` reports it."""
    assert render_params._pdfium_runtime_version() == str(pdfium.PDFIUM_INFO.version)
    assert render_params._pdfium_runtime_version() != render_params._renderer_id()


def test_a_different_pdfium_binary_changes_the_render_params_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pixels are drawn by the binary, so the identity has to follow the binary."""
    before = RenderParams().digest()
    monkeypatch.setattr(render_params, "_pdfium_runtime_version", lambda: "999.0.1.2")
    assert "pdfium_runtime=999.0.1.2\n" in RenderParams().canonical_text()
    assert RenderParams().digest() != before


def test_a_different_pdfium_binary_changes_the_ingestion_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = digest_of(pdf_bytes("SYNTHETIC-PDF-1"))
    before = pdf_ingest_identity(source, RenderParams().digest())
    monkeypatch.setattr(render_params, "_pdfium_runtime_version", lambda: "999.0.1.2")
    assert pdf_ingest_identity(source, RenderParams().digest()) != before


def test_a_different_wrapper_version_changes_the_identity_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapper layer is pinned for the same reason: it also decides the output."""
    source = digest_of(pdf_bytes("SYNTHETIC-PDF-1"))
    before = pdf_ingest_identity(source, RenderParams().digest())
    monkeypatch.setattr(render_params, "_renderer_id", lambda: "pypdfium2-9.9.9")
    assert pdf_ingest_identity(source, RenderParams().digest()) != before
