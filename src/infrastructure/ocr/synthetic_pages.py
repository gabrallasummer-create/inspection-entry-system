"""Deterministic synthetic demo pages and the server-side fixture registry.

Why this exists: the OCR adapter ``mock_provider.py`` is keyed by ``image_ref`` and, for
an **unregistered** ``image_ref``, returns a *fabricated* result (fixed ``0.00 mm`` at a
fixed ``BBox(10,10,40,20)``). That box has no relation to whatever image was uploaded, so
it must never be shown as evidence. M3-a3 therefore only accepts pages that are
**registered here**: the upload path hashes the decoded bytes and rejects anything whose
``page_digest`` is not in this registry, *before* calling ``IngestionService.ingest()``.

The registry is authoritative for the geometry handed to ``PageInput`` (real pixel
``width``/``height``), so a client can never claim a size of its own.

Everything here is pure standard library (``zlib`` + ``struct``) — no Pillow, no new
dependency. Rendering is deterministic: the same :data:`GENERATION_VERSION` always
produces the same bytes, hence the same digest.
"""

import hashlib
import struct
import zlib
from dataclasses import dataclass

from src.infrastructure.ocr.synthetic_glyphs import CHAR_ADVANCE, glyph

# Bump whenever the drawing or encoding algorithm changes: the digest changes with it,
# which forces the fixture/mock alignment to be re-checked rather than silently drifting.
GENERATION_VERSION = "m3-a3-synthetic-1"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# 8-bit greyscale, colour type 0 — the smallest thing that is still a real PNG.
_BIT_DEPTH = 8
_COLOR_TYPE_GRAY = 0

BACKGROUND_GRAY = 245
INK_GRAY = 32
FRAME_GRAY = 140

INK = "#"


@dataclass(frozen=True, slots=True)
class _TextLine:
    """One line of text drawn with the 5x7 dot matrix, ``(x, y)`` = top-left origin."""

    text: str
    x: int
    y: int


@dataclass(frozen=True, slots=True)
class _Frame:
    """A 1px rectangle outline drawn around a fixture bbox (visual anchor only)."""

    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class _PageSpec:
    """The drawing recipe for one registered page."""

    key: str
    file_name: str
    width: int
    height: int
    lines: tuple[_TextLine, ...]
    frames: tuple[_Frame, ...]


@dataclass(frozen=True, slots=True)
class SyntheticPage:
    """A registered synthetic page: the ``image_ref`` fixture key plus its real bytes."""

    key: str
    file_name: str
    extension: str
    width: int
    height: int
    page_digest: str
    generation_version: str


# The text/boxes below mirror ``mock_provider._FIXTURES`` one-for-one: each fixture token
# is drawn at exactly its bbox origin, so the highlighted box really contains the text.
_PAGE_SPECS: tuple[_PageSpec, ...] = (
    _PageSpec(
        key="SYNTHETIC-PAGE-1",
        file_name="syn-page-1.png",
        width=300,
        height=260,
        lines=(
            _TextLine("SYNTHETIC PAGE 1", 10, 10),
            _TextLine("SIMULATED OCR DEMO", 10, 26),
            _TextLine("12.5±0.1 mm", 100, 120),
            _TextLine("<0.05 mm", 100, 160),
            _TextLine("SYN-A100", 100, 200),
            _TextLine("SYNTHETIC - NOT A REAL SCAN", 10, 240),
        ),
        frames=(
            _Frame(100, 120, 90, 24),
            _Frame(100, 160, 80, 24),
            _Frame(100, 200, 120, 26),
        ),
    ),
    _PageSpec(
        key="SYNTHETIC-PAGE-2",
        file_name="syn-page-2.png",
        width=300,
        height=260,
        lines=(
            _TextLine("SYNTHETIC PAGE 2", 10, 10),
            _TextLine("SIMULATED OCR DEMO", 10, 26),
            _TextLine("1.25E-3 inch", 80, 100),
            _TextLine("3/O/5", 80, 140),
            _TextLine("SYNTHETIC - NOT A REAL SCAN", 10, 240),
        ),
        frames=(
            _Frame(80, 100, 110, 24),
            _Frame(80, 140, 60, 24),
        ),
    ),
)

_SPEC_BY_KEY: dict[str, _PageSpec] = {spec.key: spec for spec in _PAGE_SPECS}

_BYTES_CACHE: dict[str, bytes] = {}


def _chunk(tag: bytes, payload: bytes) -> bytes:
    """One PNG chunk: length + tag + payload + CRC32 over tag and payload."""
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def _encode_png(gray: bytes, width: int, height: int) -> bytes:
    """Encode 8-bit greyscale samples as a minimal PNG (filter type 0 on every row)."""
    header = struct.pack(">IIBBBBB", width, height, _BIT_DEPTH, _COLOR_TYPE_GRAY, 0, 0, 0)
    raw = bytearray()
    for row in range(height):
        raw.append(0)  # filter type: None
        raw += gray[row * width : (row + 1) * width]
    return (
        PNG_SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _chunk(b"IEND", b"")
    )


def _draw_text(canvas: bytearray, width: int, height: int, line: _TextLine) -> None:
    """Stamp one line of 5x7 glyphs at the line origin, clipping at the canvas edge."""
    for index, char in enumerate(line.text):
        origin_x = line.x + index * CHAR_ADVANCE
        for row_index, row in enumerate(glyph(char)):
            pixel_y = line.y + row_index
            if not 0 <= pixel_y < height:
                continue
            base = pixel_y * width
            for col_index, cell in enumerate(row):
                if cell != INK:
                    continue
                pixel_x = origin_x + col_index
                if 0 <= pixel_x < width:
                    canvas[base + pixel_x] = INK_GRAY


def _draw_frame(canvas: bytearray, width: int, height: int, frame: _Frame) -> None:
    """Draw a 1px rectangle outline at the fixture bbox (clipped to the canvas)."""
    x_end = frame.x + frame.width - 1
    y_end = frame.y + frame.height - 1
    for pixel_x in range(frame.x, x_end + 1):
        for pixel_y in (frame.y, y_end):
            if 0 <= pixel_x < width and 0 <= pixel_y < height:
                canvas[pixel_y * width + pixel_x] = FRAME_GRAY
    for pixel_y in range(frame.y, y_end + 1):
        for pixel_x in (frame.x, x_end):
            if 0 <= pixel_x < width and 0 <= pixel_y < height:
                canvas[pixel_y * width + pixel_x] = FRAME_GRAY


def _render(spec: _PageSpec) -> bytes:
    """Render one page spec to PNG bytes (pure function of the spec)."""
    canvas = bytearray(bytes([BACKGROUND_GRAY]) * (spec.width * spec.height))
    for frame in spec.frames:
        _draw_frame(canvas, spec.width, spec.height, frame)
    for line in spec.lines:
        _draw_text(canvas, spec.width, spec.height, line)
    return _encode_png(bytes(canvas), spec.width, spec.height)


def render_page(key: str) -> bytes:
    """Render (and cache) the PNG bytes of a registered page; unknown key -> ``KeyError``."""
    spec = _SPEC_BY_KEY.get(key)
    if spec is None:
        raise KeyError(key)
    cached = _BYTES_CACHE.get(key)
    if cached is None:
        cached = _render(spec)
        _BYTES_CACHE[key] = cached
    return cached


def _build_page(spec: _PageSpec) -> SyntheticPage:
    data = render_page(spec.key)
    return SyntheticPage(
        key=spec.key,
        file_name=spec.file_name,
        extension="png",
        width=spec.width,
        height=spec.height,
        page_digest=hashlib.sha256(data).hexdigest(),
        generation_version=GENERATION_VERSION,
    )


# Generated once at import and cached, so ``page_bytes()`` and ``page_digest`` can never
# disagree: the digest is SHA-256 of the very bytes this module hands out.
_PAGES: tuple[SyntheticPage, ...] = tuple(_build_page(spec) for spec in _PAGE_SPECS)
_PAGE_BY_KEY: dict[str, SyntheticPage] = {page.key: page for page in _PAGES}
_PAGE_BY_DIGEST: dict[str, SyntheticPage] = {page.page_digest: page for page in _PAGES}


def all_pages() -> tuple[SyntheticPage, ...]:
    """Every registered synthetic page, in registry order."""
    return _PAGES


def page_bytes(key: str) -> bytes:
    """The exact PNG bytes registered under ``key``; unknown key -> ``KeyError``."""
    if key not in _PAGE_BY_KEY:
        raise KeyError(key)
    return render_page(key)


def lookup_by_digest(page_digest: str) -> SyntheticPage | None:
    """The page registered with this SHA-256 digest, or ``None`` if unregistered."""
    return _PAGE_BY_DIGEST.get(page_digest)


def is_registered_digest(page_digest: str) -> bool:
    """Whether these bytes may enter the ingest pipeline at all (F2 pre-check)."""
    return page_digest in _PAGE_BY_DIGEST


def digest_of(data: bytes) -> str:
    """SHA-256 of raw page bytes — the single hashing rule used by registry and upload."""
    return hashlib.sha256(data).hexdigest()
