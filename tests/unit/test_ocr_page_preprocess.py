"""Unit tests for deterministic Gray8 OCR page preprocessing."""

from __future__ import annotations

import struct
import zlib

import pytest

from src.domain.extraction.types import BBox
from src.infrastructure.ocr.page_preprocess import (
    CropBox,
    decode_gray8_png,
    map_proc_bbox_to_orig,
    preprocess_page,
    remap_vision_normalized_bbox_to_orig,
    remap_vision_payload_to_orig,
    split_vertical_strips,
)
from src.infrastructure.pdf.canonical_png import PNG_SIGNATURE, encode_gray8_png
from src.infrastructure.pdf.pdf_renderer import RenderBudgets, render_document
from src.infrastructure.pdf.render_params import RenderParams
from src.infrastructure.pdf.synthetic_pdfs import all_documents, pdf_bytes


def _chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def _asymmetric_marker_png(
    width: int = 20,
    height: int = 12,
    marker: BBox | None = None,
) -> tuple[bytes, BBox]:
    box = BBox(x=4.0, y=2.0, width=4.0, height=3.0) if marker is None else marker
    buf = bytearray([250]) * (width * height)
    x0 = int(box.x)
    x1 = int(box.x + box.width)
    y0 = int(box.y)
    y1 = int(box.y + box.height)
    for r in range(y0, y1):
        for c in range(x0, x1):
            buf[r * width + c] = 17
    return encode_gray8_png(bytes(buf), width, height), box


def _dark_bbox(samples: bytes, width: int, height: int, dark_val: int = 17) -> BBox:
    xs: list[int] = []
    ys: list[int] = []
    for r in range(height):
        for c in range(width):
            if samples[r * width + c] == dark_val:
                xs.append(c)
                ys.append(r)
    assert xs and ys
    return BBox(
        x=float(min(xs)),
        y=float(min(ys)),
        width=float(max(xs) - min(xs) + 1),
        height=float(max(ys) - min(ys) + 1),
    )


@pytest.mark.parametrize("rotation_deg", [0, 90, 180, 270])
def test_rotation_pad_and_inverse_bbox_roundtrip(rotation_deg: int) -> None:
    orig_png, orig_box = _asymmetric_marker_png(20, 12)
    page = preprocess_page(
        orig_png,
        rotation_deg=rotation_deg,
        pad_px=(3, 5, 2, 4),
    )
    pw, ph, psamples = decode_gray8_png(page.png_bytes)
    assert (pw, ph) == (page.proc_width, page.proc_height)

    # Border padding must hold white fill value 255
    assert psamples[0] == 255
    assert psamples[-1] == 255

    proc_marker = _dark_bbox(psamples, pw, ph)
    mapped = map_proc_bbox_to_orig(proc_marker, page)
    assert mapped == orig_box
    assert mapped is not None and not mapped.clipped


def test_crop_plus_rotation_roundtrips_marker() -> None:
    orig_png, orig_box = _asymmetric_marker_png(24, 14, BBox(x=6.0, y=3.0, width=5.0, height=4.0))
    crop = CropBox(x=2, y=4, width=10, height=16)
    page = preprocess_page(
        orig_png,
        rotation_deg=90,
        pad_px=(4, 6, 4, 6),
        crop_box=crop,
    )
    pw, ph, psamples = decode_gray8_png(page.png_bytes)
    assert (pw, ph) == (18, 28)
    proc_marker = _dark_bbox(psamples, pw, ph)
    mapped = map_proc_bbox_to_orig(proc_marker, page)
    assert mapped == orig_box


def test_padding_edge_clipping_and_pure_margin_rejection() -> None:
    orig_png, _ = _asymmetric_marker_png(20, 12)
    page = preprocess_page(orig_png, pad_px=(5, 4, 5, 4))

    # Box extending into left/top margin clips cleanly back to ORIG page border
    clipped = map_proc_bbox_to_orig(BBox(x=2.0, y=1.0, width=7.0, height=6.0), page)
    assert clipped == BBox(x=0.0, y=0.0, width=4.0, height=3.0, clipped=True)

    # Box wholly inside left white padding yields None rather than fabricating a box
    assert map_proc_bbox_to_orig(BBox(x=0.0, y=0.0, width=4.0, height=3.0), page) is None


@pytest.mark.parametrize("rotation_deg", [0, 90])
def test_split_vertical_strips_covers_width_and_is_deterministic(rotation_deg: int) -> None:
    orig_png, orig_box = _asymmetric_marker_png(24, 16, BBox(x=9.0, y=4.0, width=4.0, height=3.0))
    strips_a = split_vertical_strips(
        orig_png,
        strip_count=4,
        overlap_ratio=0.08,
        pad_ratio=0.25,
        rotation_deg=rotation_deg,
    )
    strips_b = split_vertical_strips(
        orig_png,
        strip_count=4,
        overlap_ratio=0.08,
        pad_ratio=0.25,
        rotation_deg=rotation_deg,
    )
    assert len(strips_a) == 4
    assert [s.sha256 for s in strips_a] == [s.sha256 for s in strips_b]
    assert [s.png_bytes for s in strips_a] == [s.png_bytes for s in strips_b]

    rot_w = 16 if rotation_deg == 90 else 24
    covered: set[int] = set()
    roundtrip_hits = 0
    for strip in strips_a:
        covered.update(range(strip.crop_box.x, strip.crop_box.x + strip.crop_box.width))
        pw, ph, psamples = decode_gray8_png(strip.png_bytes)
        dark_coords = [(c, r) for r in range(ph) for c in range(pw) if psamples[r * pw + c] == 17]
        if len(dark_coords) == int(orig_box.width * orig_box.height):
            proc_marker = _dark_bbox(psamples, pw, ph)
            mapped = map_proc_bbox_to_orig(proc_marker, strip)
            assert mapped == orig_box
            roundtrip_hits += 1

    assert covered == set(range(rot_w))
    assert roundtrip_hits >= 1


def test_decode_and_preprocess_error_guards() -> None:
    valid_png, _ = _asymmetric_marker_png(10, 8)

    with pytest.raises(ValueError, match="signature"):
        decode_gray8_png(b"not-a-png" + b"\x00" * 40)

    # Corrupt CRC on IHDR
    corrupted = bytearray(valid_png)
    corrupted[30] ^= 0xFF
    with pytest.raises(ValueError, match="CRC mismatch"):
        decode_gray8_png(bytes(corrupted))

    # Unsupported color type (RGBA = 6)
    bad_ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)
    rgba_png = (
        PNG_SIGNATURE
        + _chunk(b"IHDR", bad_ihdr)
        + _chunk(b"IDAT", zlib.compress(b"\x00" * 20))
        + _chunk(b"IEND", b"")
    )
    with pytest.raises(ValueError, match="8-bit grayscale"):
        decode_gray8_png(rgba_png)

    # Unsupported filter byte (1 instead of 0)
    bad_filter_ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0)
    bad_filter_png = (
        PNG_SIGNATURE
        + _chunk(b"IHDR", bad_filter_ihdr)
        + _chunk(b"IDAT", zlib.compress(b"\x01\x00\x00\x00\x00\x00"))
        + _chunk(b"IEND", b"")
    )
    with pytest.raises(ValueError, match="filter type 0"):
        decode_gray8_png(bad_filter_png)

    # Oversized zlib stream (zip-bomb guard)
    tiny_ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0)
    bomb_png = (
        PNG_SIGNATURE
        + _chunk(b"IHDR", tiny_ihdr)
        + _chunk(b"IDAT", zlib.compress(b"\x00" * 500))
        + _chunk(b"IEND", b"")
    )
    with pytest.raises(ValueError, match="oversized"):
        decode_gray8_png(bomb_png)

    # Trailing bytes after IEND
    with pytest.raises(ValueError, match="trailing bytes"):
        decode_gray8_png(valid_png + b"extra")

    # Invalid preprocess args
    with pytest.raises(ValueError, match="rotation_deg"):
        preprocess_page(valid_png, rotation_deg=45)
    with pytest.raises(ValueError, match="pad_ratio"):
        preprocess_page(valid_png, pad_ratio=-0.1)
    with pytest.raises(ValueError, match="pad_px"):
        preprocess_page(valid_png, pad_ratio=0.1, pad_px=(1, 1, 1, 1))
    with pytest.raises(ValueError, match="crop_box"):
        preprocess_page(valid_png, crop_box=CropBox(x=8, y=0, width=4, height=4))
    with pytest.raises(ValueError, match="fill"):
        preprocess_page(valid_png, fill=256)
    with pytest.raises(ValueError, match="strip_count"):
        split_vertical_strips(valid_png, strip_count=0)
    with pytest.raises(ValueError, match="overlap_ratio"):
        split_vertical_strips(valid_png, overlap_ratio=0.5)


def test_compatible_with_pdf_renderer_output() -> None:
    pdf_doc = all_documents()[0]
    rendered = render_document(
        pdf_bytes(pdf_doc.key),
        RenderParams(dpi=72),
        RenderBudgets(
            max_pages=5,
            max_page_pixels=5_000_000,
            max_document_bitmap_bytes=64 * 1024 * 1024,
            page_timeout_seconds=10.0,
            document_timeout_seconds=30.0,
        ),
    )
    first_page = rendered.pages[0]
    prepped = preprocess_page(first_page.png_bytes, pad_ratio=0.12)
    assert prepped.orig_width == first_page.width
    assert prepped.orig_height == first_page.height
    assert prepped.proc_width > first_page.width
    assert prepped.proc_height > first_page.height
    strips = split_vertical_strips(first_page.png_bytes, strip_count=4, pad_ratio=0.12)
    assert len(strips) == 4


@pytest.mark.parametrize("rotation_deg", [0, 90, 180, 270])
def test_remap_vision_payload_roundtrips_all_rotations(rotation_deg: int) -> None:
    orig_w, orig_h = 20, 12
    orig_box = BBox(x=4.0, y=2.0, width=4.0, height=3.0)
    orig_png, _ = _asymmetric_marker_png(orig_w, orig_h, orig_box)
    page = preprocess_page(orig_png, rotation_deg=rotation_deg, pad_px=(4, 3, 5, 6))
    pw, ph, psamples = decode_gray8_png(page.png_bytes)
    proc_box = _dark_bbox(psamples, pw, ph)
    proc_ll = [
        proc_box.x / pw,
        1.0 - (proc_box.y + proc_box.height) / ph,
        proc_box.width / pw,
        proc_box.height / ph,
    ]
    payload: dict[str, object] = {
        "schema": 1,
        "status": "PASS",
        "width": float(pw),
        "height": float(ph),
        "observations": [
            {"raw_text": "MARKER", "confidence": 0.95, "bbox": proc_ll},
            {"raw_text": "MARGIN_NOISE", "confidence": 0.2, "bbox": [0.0, 0.0, 0.05, 0.05]},
        ],
    }
    remapped, dropped = remap_vision_payload_to_orig(payload, page)
    assert dropped == 1
    assert remapped["width"] == orig_w
    assert remapped["height"] == orig_h
    assert remapped["proc_input_sha256"] == page.sha256
    assert remapped["proc_transform_ref"] == page.proc_to_orig.ref
    obs_list = remapped["observations"]
    assert isinstance(obs_list, list) and len(obs_list) == 1
    got = obs_list[0]
    assert got["raw_text"] == "MARKER"
    assert got["orig_bbox_clipped"] is False
    expected_ll = [
        orig_box.x / orig_w,
        1.0 - (orig_box.y + orig_box.height) / orig_h,
        orig_box.width / orig_w,
        orig_box.height / orig_h,
    ]
    assert got["bbox"] == pytest.approx(expected_ll, abs=1e-9)


def test_remap_vision_edge_clipping_and_validation() -> None:
    orig_png, _ = _asymmetric_marker_png(20, 12)
    page = preprocess_page(orig_png, pad_px=(5, 4, 5, 4))
    pw, ph = page.proc_width, page.proc_height
    res = remap_vision_normalized_bbox_to_orig([0.0, 1.0 - 8.0 / ph, 9.0 / pw, 8.0 / ph], page)
    assert res is not None
    coords, clipped = res
    assert clipped is True
    assert coords[0] >= 0.0 and coords[1] >= 0.0
    assert coords[0] + coords[2] <= 1.0 and coords[1] + coords[3] <= 1.0

    with pytest.raises(ValueError, match="4-element sequence"):
        remap_vision_normalized_bbox_to_orig([0.1, 0.2, 0.3], page)
    with pytest.raises(ValueError, match="positive"):
        remap_vision_normalized_bbox_to_orig([0.1, 0.2, 0.0, 0.3], page)
    with pytest.raises(ValueError, match="mismatch"):
        remap_vision_payload_to_orig({"width": 999, "height": ph, "observations": []}, page)
