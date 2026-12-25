"""The deterministic PNG encoder that produces M3-b1 canonical page bytes.

Why this exists instead of Pillow: the rendered page bytes are fed into
``page-bundle-v1`` and therefore into every duplicate/reuse decision. A third-party
encoder would make those bytes a function of that library's version, and scope §5.10
requires an in-repository encoder (standard library ``zlib`` + ``struct``) so the output
is a function of *this* code only.

Known boundary of that guarantee, now **closed rather than assumed**: ``zlib``'s compressed
output is deterministic for a given build but is not specified across zlib versions. Since
the canonical page bytes *are* a zlib stream, the zlib actually loaded at runtime is part of
``render_params_digest`` (see ``zlib_runtime_version`` below) — so if it ever changes, every
PDF identity changes with it instead of silently diverging. That is the correct failure
direction: re-identifying stored pages is visible and reviewable, whereas one identity
pointing at two different byte streams is not. ``requires-python`` + ``uv.lock`` pin the
Python package set but were never proof about the zlib runtime, so they are **not** offered
as the argument here any more.

What "deterministic" means here, exactly: the same samples plus the same parameters
always produce byte-identical output. Nothing time-, path- or locale-dependent is
written, no metadata chunk is emitted, and the row filter is a parameter rather than a
heuristic — because a filter choice that changes between runs would change the digest
while leaving every pixel untouched.

One boundary this module does **not** own: determinism here is determinism of the
*encoder*, not of the *page*. What a page's samples are is decided by the renderer's
fixed PDFium flag set (``src/infrastructure/pdf/pdf_renderer.py``) — including
``FPDF_ANNOT``, so annotation appearance streams are part of every ``page_digest``. The
encoder and that flag set are two halves of one canonicalisation rule and must change
together: changing either alone rewrites the identity of pages that are already stored.
"""

from __future__ import annotations

import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_BIT_DEPTH = 8
_COLOR_TYPE_GRAY = 0
_COMPRESSION_METHOD = 0
_FILTER_METHOD = 0
_INTERLACE_NONE = 0

# Filter type 0 ("None"): each row is stored as-is. Kept as an explicit parameter so the
# choice is part of ``render_params_digest`` rather than an invisible implementation detail.
PNG_FILTER_NONE = 0

# Who compressed these bytes. The PNG is a zlib stream, so if this encoder were ever
# swapped for another one, the bytes would change and the identity has to change with them.
PNG_ENCODER_ID = "stdlib-zlib"


def zlib_runtime_version() -> str:
    """The zlib actually **loaded at runtime**, not the one CPython was compiled against.

    ``ZLIB_RUNTIME_VERSION`` (3.11+) is the one that decides the bytes; ``ZLIB_VERSION``
    only reports the build-time header and can disagree with it after a system upgrade.
    """
    runtime = getattr(zlib, "ZLIB_RUNTIME_VERSION", None)
    return str(runtime if runtime else zlib.ZLIB_VERSION)


def _chunk(tag: bytes, payload: bytes) -> bytes:
    """One PNG chunk: length + tag + payload + CRC32 over tag and payload."""
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def encode_gray8_png(
    samples: bytes,
    width: int,
    height: int,
    *,
    filter_type: int = PNG_FILTER_NONE,
    compress_level: int = 9,
) -> bytes:
    """Encode 8-bit greyscale samples as a minimal, deterministic PNG.

    ``samples`` is row-major with **exactly** ``width`` bytes per row: any renderer
    stride padding must be stripped by the caller, so the private memory layout of the
    renderer can never leak into the digest (§5.10).
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid image size {width}x{height}")
    if len(samples) != width * height:
        raise ValueError(f"expected {width * height} samples, got {len(samples)}")
    if filter_type != PNG_FILTER_NONE:
        raise ValueError(f"unsupported png filter {filter_type!r}")
    if not 0 <= compress_level <= 9:
        raise ValueError(f"compress_level out of range: {compress_level}")

    header = struct.pack(
        ">IIBBBBB",
        width,
        height,
        _BIT_DEPTH,
        _COLOR_TYPE_GRAY,
        _COMPRESSION_METHOD,
        _FILTER_METHOD,
        _INTERLACE_NONE,
    )
    raw = bytearray()
    for row in range(height):
        raw.append(filter_type)
        raw += samples[row * width : (row + 1) * width]
    return (
        PNG_SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), compress_level))
        + _chunk(b"IEND", b"")
    )


def chunk_types(data: bytes) -> tuple[str, ...]:
    """The chunk tags in file order, for contract assertions (no full decoder)."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG: signature missing")
    tags: list[str] = []
    offset = len(PNG_SIGNATURE)
    while offset < len(data):
        (length,) = struct.unpack(">I", data[offset : offset + 4])
        tag = data[offset + 4 : offset + 8]
        tags.append(tag.decode("latin-1"))
        offset += 12 + length
    return tuple(tags)


def ihdr(data: bytes) -> dict[str, int]:
    """Parse IHDR so tests can assert the physical contract without a decoder."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG: signature missing")
    (length,) = struct.unpack(">I", data[8:12])
    if data[12:16] != b"IHDR" or length != 13:
        raise ValueError("IHDR missing or malformed")
    width, height, depth, color, compression, filter_method, interlace = struct.unpack(
        ">IIBBBBB", data[16:29]
    )
    return {
        "width": width,
        "height": height,
        "bit_depth": depth,
        "color_type": color,
        "compression": compression,
        "filter_method": filter_method,
        "interlace": interlace,
    }
