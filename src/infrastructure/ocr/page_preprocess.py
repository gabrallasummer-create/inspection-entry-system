"""Deterministic stdlib OCR page preprocessing: rotate, crop, pad, and strip-split.

Pure byte-level image transforms built strictly on Python's standard library plus
the repository's deterministic Gray8 PNG encoder (``canonical_png``) and corner-safe
``Transform`` geometry. Zero third-party imaging dependencies, zero clock/IO, and
exact inverse ``PROC -> ORIG`` top-left pixel mappings.
"""

from __future__ import annotations

import hashlib
import math
import struct
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from src.domain.extraction.transform import Transform
from src.domain.extraction.types import BBox
from src.infrastructure.pdf.canonical_png import (
    PNG_FILTER_NONE,
    PNG_SIGNATURE,
    encode_gray8_png,
)

MAX_PREPROCESS_PIXELS = 20_000_000
VALID_ROTATIONS: tuple[int, ...] = (0, 90, 180, 270)
_MAX_STRIP_COUNT = 32


@dataclass(frozen=True, slots=True)
class CropBox:
    """Pixel crop rectangle in rotated top-left coordinates."""

    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        if any(type(v) is not int for v in (self.x, self.y, self.width, self.height)):
            raise ValueError("CropBox coordinates must be ints")
        if self.x < 0 or self.y < 0 or self.width <= 0 or self.height <= 0:
            raise ValueError("CropBox must have non-negative origin and positive size")


@dataclass(frozen=True, slots=True)
class PreprocessedPage:
    """Deterministic derived Gray8 PNG plus exact inverse ``PROC -> ORIG`` mapping."""

    orig_width: int
    orig_height: int
    proc_width: int
    proc_height: int
    rotation_deg: int
    crop_box: CropBox
    pad_left: int
    pad_top: int
    pad_right: int
    pad_bottom: int
    png_bytes: bytes
    sha256: str
    proc_to_orig: Transform


def decode_gray8_png(data: bytes) -> tuple[int, int, bytes]:
    """Strictly decode an 8-bit grayscale PNG (filter type 0, non-interlaced).

    Rejects truncated chunks, CRC mismatches, unsupported bit depths/color types,
    trailing data after ``IEND``, zip-bomb / oversized zlib payloads, and scanlines
    using filters other than ``PNG_FILTER_NONE``.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33:
        raise ValueError("invalid PNG payload")
    raw = bytes(data)
    if raw[:8] != PNG_SIGNATURE:
        raise ValueError("missing PNG signature")

    offset = 8
    seen_ihdr = False
    seen_iend = False
    width = 0
    height = 0
    idat_chunks: list[bytes] = []

    while offset < len(raw):
        if seen_iend:
            raise ValueError("trailing bytes after IEND")
        if offset + 12 > len(raw):
            raise ValueError("truncated PNG chunk header")
        length = struct.unpack(">I", raw[offset : offset + 4])[0]
        tag = raw[offset + 4 : offset + 8]
        data_start = offset + 8
        data_end = data_start + length
        crc_end = data_end + 4
        if crc_end > len(raw):
            raise ValueError("truncated PNG chunk payload")
        payload = raw[data_start:data_end]
        crc = struct.unpack(">I", raw[data_end:crc_end])[0]
        if crc != (zlib.crc32(tag + payload) & 0xFFFFFFFF):
            raise ValueError(f"CRC mismatch in PNG chunk {tag!r}")

        if not seen_ihdr:
            if tag != b"IHDR" or length != 13:
                raise ValueError("first PNG chunk must be valid 13-byte IHDR")
            width, height, bit_depth, color_type, comp, flt, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            if width <= 0 or height <= 0 or width * height > MAX_PREPROCESS_PIXELS:
                raise ValueError(f"PNG dimensions out of bounds: {width}x{height}")
            if (bit_depth, color_type, comp, flt, interlace) != (8, 0, 0, 0, 0):
                raise ValueError("only 8-bit grayscale PNG with standard compression is supported")
            seen_ihdr = True
        elif tag == b"IHDR":
            raise ValueError("duplicate IHDR chunk")
        elif tag == b"IDAT":
            idat_chunks.append(payload)
        elif tag == b"IEND":
            if length != 0:
                raise ValueError("IEND chunk must be empty")
            seen_iend = True

        offset = crc_end

    if not seen_ihdr or not seen_iend or not idat_chunks:
        raise ValueError("incomplete PNG structure")

    expected_scanline_bytes = height * (width + 1)
    decompressor = zlib.decompressobj()
    try:
        decompressed = decompressor.decompress(b"".join(idat_chunks), expected_scanline_bytes + 1)
        tail = decompressor.flush()
    except zlib.error as exc:
        raise ValueError("invalid zlib stream in IDAT") from exc

    if decompressor.unconsumed_tail or not decompressor.eof or tail:
        raise ValueError("oversized or unconsumed zlib stream in IDAT")
    if len(decompressed) != expected_scanline_bytes:
        raise ValueError("decompressed scanline byte count mismatch")

    stride = width + 1
    samples = bytearray(width * height)
    for row in range(height):
        src_start = row * stride
        if decompressed[src_start] != PNG_FILTER_NONE:
            raise ValueError("only PNG filter type 0 is supported")
        dst_start = row * width
        samples[dst_start : dst_start + width] = decompressed[src_start + 1 : src_start + stride]
    return width, height, bytes(samples)


def _rotate_samples(
    samples: bytes, width: int, height: int, rotation_deg: int
) -> tuple[int, int, bytes]:
    if rotation_deg == 0:
        return width, height, samples
    if rotation_deg == 180:
        return width, height, samples[::-1]
    if rotation_deg == 90:
        out = bytearray()
        for r in range(width):
            out.extend(samples[r::width][::-1])
        return height, width, bytes(out)
    if rotation_deg == 270:
        out = bytearray()
        for r in range(width):
            out.extend(samples[width - 1 - r :: width])
        return height, width, bytes(out)
    raise ValueError(f"unsupported rotation_deg: {rotation_deg!r}")


def _resolve_padding(
    crop: CropBox,
    *,
    pad_ratio: float,
    pad_px: tuple[int, int, int, int] | None,
) -> tuple[int, int, int, int]:
    if type(pad_ratio) is bool or not isinstance(pad_ratio, (int, float)):
        raise ValueError("pad_ratio must be numeric")
    if not math.isfinite(pad_ratio) or pad_ratio < 0.0:
        raise ValueError("pad_ratio must be finite and non-negative")
    if pad_px is not None:
        if pad_ratio != 0.0:
            raise ValueError("specify either pad_px or non-zero pad_ratio, not both")
        if len(pad_px) != 4 or any(type(p) is not int or p < 0 for p in pad_px):
            raise ValueError("pad_px must be 4 non-negative ints (left, top, right, bottom)")
        return pad_px
    pad_x = int(round(crop.width * pad_ratio / 2.0))
    pad_y = int(round(crop.height * pad_ratio / 2.0))
    return pad_x, pad_y, pad_x, pad_y


def _build_inverse_transform(
    *,
    orig_width: int,
    orig_height: int,
    rotation_deg: int,
    crop: CropBox,
    pad_left: int,
    pad_top: int,
    pad_right: int,
    pad_bottom: int,
) -> Transform:
    dx = crop.x - pad_left
    dy = crop.y - pad_top
    ref = (
        f"preprocess-v1:rot{rotation_deg}"
        f":crop{crop.x},{crop.y},{crop.width},{crop.height}"
        f":pad{pad_left},{pad_top},{pad_right},{pad_bottom}"
    )
    if rotation_deg == 0:
        return Transform(a=1.0, b=0.0, c=0.0, d=1.0, e=float(dx), f=float(dy), ref=ref)
    if rotation_deg == 90:
        return Transform(
            a=0.0,
            b=1.0,
            c=-1.0,
            d=0.0,
            e=float(dy),
            f=float(orig_height - dx),
            ref=ref,
        )
    if rotation_deg == 180:
        return Transform(
            a=-1.0,
            b=0.0,
            c=0.0,
            d=-1.0,
            e=float(orig_width - dx),
            f=float(orig_height - dy),
            ref=ref,
        )
    if rotation_deg == 270:
        return Transform(
            a=0.0,
            b=-1.0,
            c=1.0,
            d=0.0,
            e=float(orig_width - dy),
            f=float(dx),
            ref=ref,
        )
    raise ValueError(f"unsupported rotation_deg: {rotation_deg!r}")


def _preprocess_rotated(
    orig_w: int,
    orig_h: int,
    rot_w: int,
    rot_h: int,
    rot_samples: bytes,
    *,
    rotation_deg: int,
    pad_ratio: float,
    pad_px: tuple[int, int, int, int] | None,
    crop_box: CropBox | None,
    fill: int,
) -> PreprocessedPage:
    if type(fill) is not int or not 0 <= fill <= 255:
        raise ValueError("fill must be an int in [0, 255]")

    crop = CropBox(0, 0, rot_w, rot_h) if crop_box is None else crop_box
    if crop.x + crop.width > rot_w or crop.y + crop.height > rot_h:
        raise ValueError("crop_box exceeds rotated image dimensions")

    pad_left, pad_top, pad_right, pad_bottom = _resolve_padding(
        crop, pad_ratio=pad_ratio, pad_px=pad_px
    )
    proc_w = crop.width + pad_left + pad_right
    proc_h = crop.height + pad_top + pad_bottom
    if proc_w * proc_h > MAX_PREPROCESS_PIXELS:
        raise ValueError(f"preprocessed pixel count exceeds budget: {proc_w}x{proc_h}")

    out_samples = bytearray([fill]) * (proc_w * proc_h)
    for row in range(crop.height):
        src_start = (crop.y + row) * rot_w + crop.x
        dst_start = (pad_top + row) * proc_w + pad_left
        out_samples[dst_start : dst_start + crop.width] = rot_samples[
            src_start : src_start + crop.width
        ]

    encoded = encode_gray8_png(bytes(out_samples), proc_w, proc_h)
    transform = _build_inverse_transform(
        orig_width=orig_w,
        orig_height=orig_h,
        rotation_deg=rotation_deg,
        crop=crop,
        pad_left=pad_left,
        pad_top=pad_top,
        pad_right=pad_right,
        pad_bottom=pad_bottom,
    )
    return PreprocessedPage(
        orig_width=orig_w,
        orig_height=orig_h,
        proc_width=proc_w,
        proc_height=proc_h,
        rotation_deg=rotation_deg,
        crop_box=crop,
        pad_left=pad_left,
        pad_top=pad_top,
        pad_right=pad_right,
        pad_bottom=pad_bottom,
        png_bytes=encoded,
        sha256=hashlib.sha256(encoded).hexdigest(),
        proc_to_orig=transform,
    )


def preprocess_page(
    png_bytes: bytes,
    *,
    rotation_deg: int = 0,
    pad_ratio: float = 0.0,
    pad_px: tuple[int, int, int, int] | None = None,
    crop_box: CropBox | None = None,
    fill: int = 255,
) -> PreprocessedPage:
    """Rotate, optionally crop, white-pad, and deterministically re-encode a Gray8 PNG."""
    if type(rotation_deg) is not int or rotation_deg not in VALID_ROTATIONS:
        raise ValueError(f"rotation_deg must be one of {VALID_ROTATIONS}")
    orig_w, orig_h, orig_samples = decode_gray8_png(png_bytes)
    rot_w, rot_h, rot_samples = _rotate_samples(orig_samples, orig_w, orig_h, rotation_deg)
    return _preprocess_rotated(
        orig_w,
        orig_h,
        rot_w,
        rot_h,
        rot_samples,
        rotation_deg=rotation_deg,
        pad_ratio=pad_ratio,
        pad_px=pad_px,
        crop_box=crop_box,
        fill=fill,
    )


def split_vertical_strips(
    png_bytes: bytes,
    *,
    strip_count: int = 6,
    overlap_ratio: float = 0.03,
    pad_ratio: float = 0.12,
    rotation_deg: int = 0,
    fill: int = 255,
) -> tuple[PreprocessedPage, ...]:
    """Split a rotated Gray8 PNG into overlapping vertical strips with white padding."""
    if type(strip_count) is not int or not 1 <= strip_count <= _MAX_STRIP_COUNT:
        raise ValueError(f"strip_count must be an int in [1, {_MAX_STRIP_COUNT}]")
    if type(overlap_ratio) is bool or not isinstance(overlap_ratio, (int, float)):
        raise ValueError("overlap_ratio must be numeric")
    if not math.isfinite(overlap_ratio) or not 0.0 <= overlap_ratio < 0.5:
        raise ValueError("overlap_ratio must be finite in [0.0, 0.5)")
    if type(rotation_deg) is not int or rotation_deg not in VALID_ROTATIONS:
        raise ValueError(f"rotation_deg must be one of {VALID_ROTATIONS}")

    orig_w, orig_h, orig_samples = decode_gray8_png(png_bytes)
    rot_w, rot_h, rot_samples = _rotate_samples(orig_samples, orig_w, orig_h, rotation_deg)
    if strip_count > rot_w:
        raise ValueError("strip_count exceeds rotated width")

    overlap = int(round(rot_w * overlap_ratio))
    strips: list[PreprocessedPage] = []
    for idx in range(strip_count):
        base_x0 = (idx * rot_w) // strip_count
        base_x1 = ((idx + 1) * rot_w) // strip_count
        x0 = max(0, base_x0 - overlap)
        x1 = min(rot_w, base_x1 + overlap) if idx < strip_count - 1 else rot_w
        crop = CropBox(x=x0, y=0, width=x1 - x0, height=rot_h)
        strips.append(
            _preprocess_rotated(
                orig_w,
                orig_h,
                rot_w,
                rot_h,
                rot_samples,
                rotation_deg=rotation_deg,
                pad_ratio=pad_ratio,
                pad_px=None,
                crop_box=crop,
                fill=fill,
            )
        )
    return tuple(strips)


def map_proc_bbox_to_orig(bbox: BBox, page: PreprocessedPage) -> BBox | None:
    """Map a top-left pixel ``BBox`` from ``PROC`` space back to ``ORIG`` space."""
    return page.proc_to_orig.apply_bbox(
        bbox,
        page_width=page.orig_width,
        page_height=page.orig_height,
    )


def _bound_unit_span(start: float, span: float) -> tuple[float, float]:
    clamped_start = min(1.0, max(0.0, start))
    clamped_span = max(0.0, span)
    while clamped_start + clamped_span > 1.0:
        clamped_span = math.nextafter(1.0 - clamped_start, 0.0)
    return clamped_start, clamped_span


def remap_vision_normalized_bbox_to_orig(
    bbox_ll: Sequence[float | int],
    page: PreprocessedPage,
) -> tuple[list[float], bool] | None:
    """Map a Vision lower-left normalized ``PROC`` bbox back to ``ORIG`` lower-left [0, 1]."""
    if isinstance(bbox_ll, (str, bytes)) or len(bbox_ll) != 4:
        raise ValueError("bbox_ll must be a 4-element sequence")
    coords: list[float] = []
    for item in bbox_ll:
        if type(item) is bool or not isinstance(item, (int, float)):
            raise ValueError("bbox_ll coordinates must be numeric")
        val = float(item)
        if not math.isfinite(val):
            raise ValueError("bbox_ll coordinates must be finite")
        coords.append(val)
    min_x, min_y, width, height = coords
    if width <= 0.0 or height <= 0.0:
        raise ValueError("bbox_ll width and height must be positive")

    proc_box = BBox(
        x=min_x * page.proc_width,
        y=(1.0 - min_y - height) * page.proc_height,
        width=width * page.proc_width,
        height=height * page.proc_height,
    )
    orig = map_proc_bbox_to_orig(proc_box, page)
    if orig is None:
        return None

    min_x_o, w_o = _bound_unit_span(
        orig.x / page.orig_width,
        orig.width / page.orig_width,
    )
    min_y_o, h_o = _bound_unit_span(
        1.0 - (orig.y + orig.height) / page.orig_height,
        orig.height / page.orig_height,
    )
    if w_o <= 0.0 or h_o <= 0.0:
        return None
    return ([min_x_o, min_y_o, w_o, h_o], orig.clipped)


def _require_dim(value: object, expected: int, name: str) -> None:
    if (
        type(value) is bool
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
    ):
        raise ValueError(f"payload {name} must match preprocessed page dimensions")
    if float(value) != float(expected):
        raise ValueError(f"payload {name} mismatch: expected {expected}, got {value!r}")


def remap_vision_payload_to_orig(
    payload: Mapping[str, object],
    page: PreprocessedPage,
) -> tuple[dict[str, object], int]:
    """Remap a raw Vision probe payload from ``PROC`` coordinates back to ``ORIG``."""
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")
    _require_dim(payload.get("width"), page.proc_width, "width")
    _require_dim(payload.get("height"), page.proc_height, "height")

    raw_obs = payload.get("observations")
    if not isinstance(raw_obs, list):
        raise ValueError("payload observations must be a list")

    remapped_obs: list[dict[str, object]] = []
    dropped_margin = 0
    for item in raw_obs:
        if not isinstance(item, Mapping):
            raise ValueError("each observation must be a mapping")
        bbox_val = item.get("bbox")
        if not isinstance(bbox_val, (list, tuple)):
            raise ValueError("observation bbox must be a 4-element list")
        remapped = remap_vision_normalized_bbox_to_orig(bbox_val, page)
        if remapped is None:
            dropped_margin += 1
            continue
        coords, clipped = remapped
        copied = dict(item)
        copied["bbox"] = coords
        copied["orig_bbox_clipped"] = clipped
        remapped_obs.append(copied)

    out = dict(payload)
    out["width"] = page.orig_width
    out["height"] = page.orig_height
    out["observations"] = remapped_obs
    out["proc_transform_ref"] = page.proc_to_orig.ref
    out["proc_input_sha256"] = page.sha256
    return out, dropped_margin
