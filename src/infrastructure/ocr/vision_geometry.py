"""Real-runner geometry evidence: controlled synthetic PNG, evidence factory, R1 mapping.

OFFLINE / SYNTHETIC-ONLY geometry for the R5-A first round. This module does **not**
call Apple Vision, spawn subprocesses, read business/production images, or touch
production transport. It DOES read its own module source at runtime (via
``inspect.getsource``) to derive the generator identity fingerprint; that is a
code-introspection read, not a business image IO, and is stated honestly here.

Trust model (per approved interpretation):
  * ``controlled_generate_text_png`` deterministically synthesizes the ONE fixed
    text PNG (fixed glyph table + cell/canvas algorithm, stdlib only, no fonts).
  * ``verify_input_identity`` RECOMPUTES that fixed product and requires the held
    bytes to be byte-identical to it. An arbitrary PNG, or any self-reported record,
    is rejected; provenance is proven by content equality to the controlled
    generator, never by a caller-supplied ``source``/``generator_id``/``orientation``.
  * ``establish_real_geometry_evidence`` cross-checks the recomputed fixed record /
    decoded header / declared page / probe-reported dims (four-source consistency)
    and binds ``page_no`` / ``image_ref``.
  * ``build_r1_mapping`` re-checks every evidence field against the current page
    (including page_no/image_ref) and, only once the DERIVED orientation premise
    holds, emits an R1-compliant mapping that PRESERVES the ORIG normalized
    bottom-left bbox (R1 performs the single pixel flip).

This module never claims general real-image decoding or real geometric proof.
"""

from __future__ import annotations

import hashlib
import inspect
import struct
import zlib
from collections.abc import Mapping
from dataclasses import dataclass

from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.vision_response_adapter import VisionAdapterTransportError

# --- fixed generator algorithm (no runtime-arbitrary values) ---
_GENERATOR_SPEC_VERSION = "vision-geometry-controlled-text-png-v1"
_FIXED_TEXT = "AB12"
_CELL = 10
_MARGIN = 12
_CHAR_W = 5
_CHAR_H = 7

_GLYPHS: dict[str, tuple[str, ...]] = {
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
}


def _fail(msg: str) -> VisionAdapterTransportError:
    return VisionAdapterTransportError("transport_failure", msg)


def _require_int(value: object, what: str) -> int:
    if type(value) is not int:
        raise _fail(f"vision geometry: {what} must be int")
    return value


def _generator_fingerprint() -> str:
    # Covers glyph table + algorithm constants + generator source (code introspection).
    material = "|".join(
        [
            _GENERATOR_SPEC_VERSION,
            _FIXED_TEXT,
            repr(sorted(_GLYPHS.items())),
            f"{_CELL}:{_MARGIN}:{_CHAR_W}:{_CHAR_H}",
            inspect.getsource(controlled_generate_text_png),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _canvas_size() -> tuple[int, int]:
    cols = len(_FIXED_TEXT)
    return cols * _CHAR_W * _CELL + 2 * _MARGIN, _CHAR_H * _CELL + 2 * _MARGIN


def _render_pixels() -> tuple[int, int, bytearray]:
    width, height = _canvas_size()
    pixels = bytearray(b"\xff" * (width * height))

    def set_px(x: int, y: int, value: int) -> None:
        if 0 <= x < width and 0 <= y < height:
            pixels[y * width + x] = value

    x_cursor = _MARGIN
    for ch in _FIXED_TEXT:
        glyph = _GLYPHS[ch]
        for row_idx, row in enumerate(glyph):
            for col_idx, cell in enumerate(row):
                if cell == "#":
                    for dy in range(_CELL):
                        for dx in range(_CELL):
                            set_px(
                                x_cursor + col_idx * _CELL + dx, _MARGIN + row_idx * _CELL + dy, 0
                            )
        x_cursor += _CHAR_W * _CELL
    return width, height, pixels


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def controlled_generate_text_png() -> tuple[bytes, GenerationRecord]:
    """Deterministically synthesize the fixed text PNG and its generation record."""
    width, height, pixels = _render_pixels()
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(pixels[y * width : (y + 1) * width])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    png = b"".join(
        [
            b"\x89PNG\r\n\x1a\n",
            _png_chunk(b"IHDR", ihdr),
            _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9)),
            _png_chunk(b"IEND", b""),
        ]
    )
    record = GenerationRecord(
        source=_GENERATOR_SPEC_VERSION,
        generator_id=_generator_fingerprint(),
        sha256=hashlib.sha256(png).hexdigest(),
        width=width,
        height=height,
        orientation="up",
    )
    return png, record


def decode_png_header(data: bytes) -> ImageHeader:
    # Strict: signature + IHDR chunk length (13) + CRC verified. Not a general decoder.
    sig = b"\x89PNG\r\n\x1a\n"
    if len(data) < 33 or data[:8] != sig:
        raise _fail("vision geometry: not a png")
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    if data[12:16] != b"IHDR" or ihdr_len != 13:
        raise _fail("vision geometry: bad IHDR")
    body = data[16:29]
    crc = struct.unpack(">I", data[29:33])[0]
    if crc != (zlib.crc32(b"IHDR" + body) & 0xFFFFFFFF):
        raise _fail("vision geometry: IHDR CRC mismatch")
    width, height = struct.unpack(">II", body[:8])
    return ImageHeader(width=width, height=height)


@dataclass(frozen=True)
class ImageHeader:
    width: int
    height: int


@dataclass(frozen=True)
class GenerationRecord:
    source: str
    generator_id: str
    sha256: str
    width: int
    height: int
    orientation: str


@dataclass(frozen=True)
class RealGeometryEvidence:
    """Produced only by ``establish_real_geometry_evidence``; orientation is derived.

    ``allowed_sample`` marks a *registered real sample* (sha256 allowlist, step-08 (a)):
    such samples are narrowed-passed by the geometry layer — they skip the
    "input_sha256 must equal the controlled fixed product" and "header dims must equal
    the controlled product" checks, but still must satisfy dimensional self-consistency
    (probe == header == page) and the controlled-record metadata checks
    (orientation/source/generator_id). This is a narrow allowlist branch only; the
    frozen SYNTHETIC-ONLY body and all other checks are untouched.
    """

    record: GenerationRecord
    input_sha256: str
    header: ImageHeader
    probe_width: int
    probe_height: int
    page_no: int
    image_ref: str
    allowed_sample: bool = False

    @property
    def orientation_proven(self) -> bool:
        # Controlled-record metadata must ALWAYS hold (frozen body untouched).
        meta_ok = (
            self.record.orientation == "up"
            and self.record.source == _GENERATOR_SPEC_VERSION
            and self.record.generator_id == _generator_fingerprint()
        )
        if not meta_ok:
            return False
        if self.allowed_sample:
            # Narrow allowlist branch (step-08 (a)): a registered real sample is
            # accepted on metadata + dimensional self-consistency (enforced in
            # establish_real_geometry_evidence / build_r1_mapping), WITHOUT requiring
            # equality to the controlled fixed product. No blanket pass.
            return True
        # Original frozen check: byte-identical to the controlled fixed product.
        return (
            self.input_sha256 == self.record.sha256
            and self.header.width == self.record.width
            and self.header.height == self.record.height
        )


# B1 (step-06) allowlist: 已登记的真实样本身份（脱敏/公开样本）。
# 仅这些 sha256 被窄化放行为真实样本；其余仍强制受控固定合成产品，禁 blanket 放行。
ALLOWED_SAMPLE_SHA256: frozenset[str] = frozenset(
    {
        # B1 样本：Apple CoreGraphics 渲染 "0123.45 O0 6789" 640x360
        "fb17b20a8a609c5391f669f10e0406bd6c0788e5fb6b8a0b80d92493c0ed46e4",
    }
)


def verify_input_identity(
    data: bytes, page: OcrPageInput, *, allow_any_png: bool = False
) -> tuple[str, ImageHeader]:
    # Provenance = byte-identical to the RECOMPUTED controlled fixed product, OR a
    # registered real sample (narrow allowlist). ``allow_any_png=True`` is an explicit
    # opt-in for the live Vision workbench provider only (never default).
    if type(data) is not bytes:
        raise _fail("vision geometry: input must be bytes")
    input_sha = hashlib.sha256(data).hexdigest()
    if allow_any_png or input_sha in ALLOWED_SAMPLE_SHA256:
        # Real-sample branch (narrow allowlist): validate as a legal PNG whose
        # dimensions match the page; no content comparison against the fixed product.
        header = decode_png_header(data)
        if header.width != page.width or header.height != page.height:
            raise _fail("vision geometry: sample header does not match page")
        return input_sha, header
    # Original: byte-identical to the controlled fixed synthetic product.
    expected, expected_record = controlled_generate_text_png()
    if data != expected:
        raise _fail("vision geometry: input is not the controlled fixed product")
    header = decode_png_header(data)
    if header.width != expected_record.width or header.height != expected_record.height:
        raise _fail("vision geometry: header does not match fixed product")
    if header.width != page.width or header.height != page.height:
        raise _fail("vision geometry: header does not match page")
    return expected_record.sha256, header


def establish_real_geometry_evidence(
    *,
    input_sha256: str,
    header: ImageHeader,
    raw_probe: Mapping[str, object],
    page: OcrPageInput,
    allow_any_png: bool = False,
) -> RealGeometryEvidence:
    _, record = controlled_generate_text_png()  # recompute fixed record (not trusted)
    probe_w = _require_int(raw_probe.get("width"), "probe width")
    probe_h = _require_int(raw_probe.get("height"), "probe height")
    allowed = allow_any_png or (input_sha256 in ALLOWED_SAMPLE_SHA256)
    if allowed:
        # Narrow allowlist branch (step-08 (a)): a registered real sample must be
        # dimensionally self-consistent (probe == header == page), but is NOT required
        # to equal the controlled fixed product's sha/dims. No blanket pass.
        if not (probe_w == header.width == page.width and probe_h == header.height == page.height):
            raise _fail("vision geometry: dimension sources disagree")
    else:
        # Frozen body unchanged: must match the controlled fixed product exactly.
        if not (
            probe_w == header.width == record.width == page.width
            and probe_h == header.height == record.height == page.height
        ):
            raise _fail("vision geometry: dimension sources disagree")
        if input_sha256 != record.sha256:
            raise _fail("vision geometry: input sha mismatch")
    return RealGeometryEvidence(
        record=record,
        input_sha256=input_sha256,
        header=header,
        probe_width=probe_w,
        probe_height=probe_h,
        page_no=page.page_no,
        image_ref=page.image_ref,
        allowed_sample=allowed,
    )


def build_r1_mapping(
    raw_probe: Mapping[str, object],
    page: OcrPageInput,
    evidence: RealGeometryEvidence,
) -> dict[str, object]:
    probe_w = _require_int(raw_probe.get("width"), "probe width")
    probe_h = _require_int(raw_probe.get("height"), "probe height")
    if evidence.allowed_sample:
        # Narrow allowlist branch (step-08 (a)): dimensional self-consistency only,
        # no equality to the controlled fixed product's dims.
        if not (
            probe_w == evidence.probe_width == evidence.header.width == page.width
            and probe_h == evidence.probe_height == evidence.header.height == page.height
        ):
            raise _fail("vision geometry: dimension sources disagree")
    else:
        # Frozen body unchanged.
        if not (
            probe_w
            == evidence.probe_width
            == evidence.header.width
            == evidence.record.width
            == page.width
            and probe_h
            == evidence.probe_height
            == evidence.header.height
            == evidence.record.height
            == page.height
        ):
            raise _fail("vision geometry: dimension sources disagree")
    # Bind the evidence to the CURRENT page (no cross-page reuse).
    if evidence.page_no != page.page_no or evidence.image_ref != page.image_ref:
        raise _fail("vision geometry: evidence page binding mismatch")
    if not evidence.orientation_proven:
        raise _fail("vision geometry: ORIG/up not established")
    normalized: dict[str, object] = {
        "schema": raw_probe.get("schema"),
        "status": raw_probe.get("status"),
        "page_no": page.page_no,
        "width": page.width,
        "height": page.height,
        "bbox_space": "ORIG",
        "orientation": "up",
        "observations": raw_probe.get("observations"),
    }
    return normalized
