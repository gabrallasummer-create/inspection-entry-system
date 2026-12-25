"""Strict bounded PNG validation for manually reviewed single-page originals.

No OCR, image repair, metadata alteration or field inference occurs here. Only
non-interlaced 8-bit gray/gray-alpha/RGB/RGBA inputs are accepted.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

MAX_BYTES = 8_000_000
MAX_PIXELS = 20_000_000
MAX_DECOMPRESSED = 64_000_000
MAX_DIMENSION = 10000
_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ManualPngError(ValueError):
    """A malformed, unsupported or over-budget PNG."""


@dataclass(frozen=True, slots=True)
class PngInfo:
    width: int
    height: int


def _exif_upright(data: bytes) -> bool:
    # TIFF IFD0 orientation controls browser image orientation. Reject malformed
    # primary IFDs and any orientation other than 1, instead of guessing.
    if len(data) < 8 or data[:2] not in (b"II", b"MM"):
        return False
    endian = "<" if data[:2] == b"II" else ">"
    if struct.unpack_from(endian + "H", data, 2)[0] != 42:
        return False
    offset = struct.unpack_from(endian + "I", data, 4)[0]
    if offset < 8 or offset + 2 > len(data):
        return False
    count = struct.unpack_from(endian + "H", data, offset)[0]
    if count > 256 or offset + 2 + count * 12 + 4 > len(data):
        return False
    found = False
    for i in range(count):
        pos = offset + 2 + i * 12
        tag, kind, items = struct.unpack_from(endian + "HHI", data, pos)
        if tag == 0x0112:
            if found or kind != 3 or items != 1:
                return False
            found = True
            if struct.unpack_from(endian + "H", data, pos + 8)[0] != 1:
                return False
    return True


def inspect_manual_png(data: bytes) -> PngInfo:
    if type(data) is not bytes or not 0 < len(data) <= MAX_BYTES or not data.startswith(_SIGNATURE):
        raise ManualPngError("invalid image")
    offset = len(_SIGNATURE)
    width = height = channels = 0
    chunks: list[bytes] = []
    seen: set[bytes] = set()
    started = finished = False
    chunk_count = 0
    while offset < len(data):
        chunk_count += 1
        if chunk_count > 4096:
            raise ManualPngError("too many chunks")
        if offset + 12 > len(data):
            raise ManualPngError("invalid chunk")
        length = struct.unpack_from(">I", data, offset)[0]
        end = offset + 12 + length
        if end > len(data):
            raise ManualPngError("invalid chunk")
        kind, payload = data[offset + 4 : offset + 8], data[offset + 8 : end - 4]
        crc = struct.unpack_from(">I", data, end - 4)[0]
        if zlib.crc32(kind + payload) & 0xFFFFFFFF != crc:
            raise ManualPngError("invalid chunk")
        if offset == 8 and kind != b"IHDR":
            raise ManualPngError("invalid header")
        if kind == b"IHDR":
            if offset != 8 or kind in seen or len(payload) != 13:
                raise ManualPngError("invalid header")
            width, height, bits, color, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color, 0)
            if (
                bits != 8
                or not channels
                or compression
                or filtering
                or interlace
                or not 0 < width <= MAX_DIMENSION
                or not 0 < height <= MAX_DIMENSION
                or width * height > MAX_PIXELS
                or (width * channels + 1) * height > MAX_DECOMPRESSED
            ):
                raise ManualPngError("unsupported or over budget")
            seen.add(kind)
        elif kind == b"IDAT":
            if b"IHDR" not in seen or finished:
                raise ManualPngError("invalid data order")
            started = True
            chunks.append(payload)
        elif kind == b"IEND":
            if not started or length != 0 or end != len(data):
                raise ManualPngError("invalid end")
            finished = True
            offset = end
            break
        else:
            # Restrict ancillary chunks to known safe shapes; metadata is retained
            # in original bytes and no arbitrary compressed profile is decoded.
            if started or kind in seen or kind not in (b"sRGB", b"gAMA", b"cHRM", b"pHYs", b"eXIf"):
                raise ManualPngError("unsupported chunk")
            if (
                kind != b"eXIf"
                and length != {b"sRGB": 1, b"gAMA": 4, b"cHRM": 32, b"pHYs": 9}[kind]
            ):
                raise ManualPngError("invalid metadata")
            if kind == b"eXIf" and (length > 65536 or not _exif_upright(payload)):
                raise ManualPngError("invalid orientation")
            seen.add(kind)
        offset = end
    if not finished or offset != len(data) or not chunks:
        raise ManualPngError("incomplete image")
    expected = (width * channels + 1) * height
    try:
        decoder = zlib.decompressobj()
        pixels = decoder.decompress(b"".join(chunks), expected + 1)
    except zlib.error:
        raise ManualPngError("invalid compressed data") from None
    if (
        len(pixels) != expected
        or not decoder.eof
        or decoder.unused_data
        or decoder.unconsumed_tail
        or any(pixels[row * (width * channels + 1)] > 4 for row in range(height))
    ):
        raise ManualPngError("invalid image data")
    return PngInfo(width, height)
