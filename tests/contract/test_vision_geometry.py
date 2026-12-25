"""Contract tests for real-runner geometry evidence (R5-A, in-process, no subprocess).

Covers the controlled fixed-product provenance (arbitrary PNG / self-reported record
rejected), strict PNG header, four-source dim binding, derived orientation, cross-page
binding, and ``build_r1_mapping`` preserving the ORIG normalized bottom-left bbox so
R1 performs the single pixel flip. No Apple Vision, no subprocess, no real images.
"""

from __future__ import annotations

import hashlib
import os

import pytest

from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.vision_geometry import (
    GenerationRecord,
    ImageHeader,
    RealGeometryEvidence,
    build_r1_mapping,
    controlled_generate_text_png,
    decode_png_header,
    establish_real_geometry_evidence,
    verify_input_identity,
)
from src.infrastructure.ocr.vision_response_adapter import (
    VisionAdapterTransportError,
    decode_vision_response,
)

# B1 (step-06) 已登记真实样本（脱敏/公开，Apple CoreGraphics 渲染 "0123.45 O0 6789" 640x360）。
# 仅本地存在时运行；CI/无样本环境自动 skip（不依赖 binary）。
SAMPLE_PATH = os.path.expanduser("~/x20-ocr-bin/sample_text.png")
SAMPLE_SHA256 = "fb17b20a8a609c5391f669f10e0406bd6c0788e5fb6b8a0b80d92493c0ed46e4"


def _gen() -> tuple[bytes, GenerationRecord]:
    return controlled_generate_text_png()


def _page_for(
    record: GenerationRecord, *, page_no: int = 1, image_ref: str = "page-1.png"
) -> OcrPageInput:
    return OcrPageInput(
        page_no=page_no, image_ref=image_ref, width=record.width, height=record.height
    )


# --- controlled generator ---
def test_generate_deterministic_and_record_consistent() -> None:
    png, record = _gen()
    assert hashlib.sha256(png).hexdigest() == record.sha256
    header = decode_png_header(png)
    assert (header.width, header.height) == (record.width, record.height)
    assert record.orientation == "up"
    png2, record2 = _gen()
    assert png2 == png and record2 == record


def test_generator_id_distinct_from_content_hash() -> None:
    _, record = _gen()
    assert record.generator_id != record.sha256
    int(record.generator_id, 16)


def test_decode_png_header_rejects_non_png() -> None:
    with pytest.raises(VisionAdapterTransportError):
        decode_png_header(b"not-a-png")


# --- provenance: only the controlled fixed product is accepted ---
def test_verify_input_identity_ok() -> None:
    png, record = _gen()
    page = _page_for(record)
    sha, header = verify_input_identity(png, page)
    assert sha == record.sha256
    assert (header.width, header.height) == (page.width, page.height)


def test_verify_input_identity_rejects_non_fixed_product() -> None:
    # arbitrary bytes (even with a plausible PNG prefix) are NOT the fixed product
    png, record = _gen()
    page = _page_for(record)
    with pytest.raises(VisionAdapterTransportError):
        verify_input_identity(png + b"x", page)
    with pytest.raises(VisionAdapterTransportError):
        verify_input_identity(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, page)


def test_verify_input_identity_page_mismatch() -> None:
    png, record = _gen()
    bad = OcrPageInput(page_no=1, image_ref="p.png", width=record.width + 1, height=record.height)
    with pytest.raises(VisionAdapterTransportError):
        verify_input_identity(png, bad)


# --- four-source evidence ---
def test_establish_four_source_ok() -> None:
    png, record = _gen()
    page = _page_for(record)
    evidence = establish_real_geometry_evidence(
        input_sha256=record.sha256,
        header=ImageHeader(record.width, record.height),
        raw_probe={"width": record.width, "height": record.height},
        page=page,
    )
    assert evidence.orientation_proven is True
    assert evidence.probe_width == record.width


def test_establish_dimension_disagree() -> None:
    png, record = _gen()
    page = _page_for(record)
    with pytest.raises(VisionAdapterTransportError):
        establish_real_geometry_evidence(
            input_sha256=record.sha256,
            header=ImageHeader(record.width, record.height),
            raw_probe={"width": record.width + 1, "height": record.height},
            page=page,
        )


def test_orientation_proven_is_derived_not_free_bool() -> None:
    _, record = _gen()
    evidence = RealGeometryEvidence(
        record=record,
        input_sha256="0" * 64,
        header=ImageHeader(record.width, record.height),
        probe_width=record.width,
        probe_height=record.height,
        page_no=1,
        image_ref="p.png",
    )
    assert evidence.orientation_proven is False


# --- build_r1_mapping: preserve normalized bbox; R1 single flip; cross-page reject ---
def test_build_r1_mapping_preserves_bbox_and_r1_single_flip() -> None:
    png, record = _gen()
    page = _page_for(record)
    observations = [{"raw_text": "AB12", "confidence": 0.9, "bbox": [0.1, 0.2, 0.3, 0.4]}]
    raw = {
        "schema": 1,
        "status": "PASS",
        "width": record.width,
        "height": record.height,
        "observations": observations,
    }
    evidence = establish_real_geometry_evidence(
        input_sha256=record.sha256,
        header=ImageHeader(record.width, record.height),
        raw_probe=raw,
        page=page,
    )
    mapping = build_r1_mapping(raw, page, evidence)
    assert mapping["observations"] == observations
    assert mapping["bbox_space"] == "ORIG" and mapping["orientation"] == "up"
    assert mapping["page_no"] == page.page_no
    result = decode_vision_response(mapping, page)
    tok = result.tokens[0]
    w = float(page.width)
    h = float(page.height)
    assert tok.bbox.x == pytest.approx(0.1 * w)
    assert tok.bbox.y == pytest.approx((1.0 - 0.2 - 0.4) * h)  # single flip
    assert tok.bbox.width == pytest.approx(0.3 * w)
    assert tok.bbox.height == pytest.approx(0.4 * h)


def test_build_r1_mapping_cross_page_rejected() -> None:
    png, record = _gen()
    page_a = _page_for(record, page_no=1, image_ref="a.png")
    raw = {"width": record.width, "height": record.height}
    evidence = establish_real_geometry_evidence(
        input_sha256=record.sha256,
        header=ImageHeader(record.width, record.height),
        raw_probe=raw,
        page=page_a,
    )
    page_b = _page_for(record, page_no=2, image_ref="b.png")
    with pytest.raises(VisionAdapterTransportError):
        build_r1_mapping(raw, page_b, evidence)


def test_build_r1_mapping_dimension_disagree() -> None:
    png, record = _gen()
    page = _page_for(record)
    evidence = establish_real_geometry_evidence(
        input_sha256=record.sha256,
        header=ImageHeader(record.width, record.height),
        raw_probe={"width": record.width, "height": record.height},
        page=page,
    )
    with pytest.raises(VisionAdapterTransportError):
        build_r1_mapping({"width": record.width + 5, "height": record.height}, page, evidence)


def test_build_r1_mapping_orientation_not_proven() -> None:
    _, record = _gen()
    page = _page_for(record)
    evidence = RealGeometryEvidence(
        record=record,
        input_sha256="0" * 64,
        header=ImageHeader(record.width, record.height),
        probe_width=record.width,
        probe_height=record.height,
        page_no=page.page_no,
        image_ref=page.image_ref,
    )
    with pytest.raises(VisionAdapterTransportError):
        build_r1_mapping({"width": record.width, "height": record.height}, page, evidence)


# --- B1 (step-06) real-sample narrow allowlist branch (verify_input_identity 改动证据) ---
def test_verify_input_identity_real_sample_allowlist_branch(monkeypatch) -> None:
    png, record = _gen()  # legal PNG bytes (controlled product, reused as a stand-in sample)
    sample_sha = hashlib.sha256(png).hexdigest()
    monkeypatch.setattr(
        "src.infrastructure.ocr.vision_geometry.ALLOWED_SAMPLE_SHA256",
        frozenset({sample_sha}),
    )
    page = _page_for(record)  # dimensions match the page
    sha, header = verify_input_identity(png, page)
    # allowlist branch returns the sample's own sha (not the fixed-product record sha)
    assert sha == sample_sha
    assert (header.width, header.height) == (page.width, page.height)


def test_verify_input_identity_real_sample_dimension_mismatch(monkeypatch) -> None:
    png, record = _gen()
    sample_sha = hashlib.sha256(png).hexdigest()
    monkeypatch.setattr(
        "src.infrastructure.ocr.vision_geometry.ALLOWED_SAMPLE_SHA256",
        frozenset({sample_sha}),
    )
    bad_page = OcrPageInput(
        page_no=1, image_ref="p.png", width=record.width + 1, height=record.height
    )
    with pytest.raises(VisionAdapterTransportError):
        verify_input_identity(png, bad_page)


def test_verify_input_identity_real_sample_not_in_allowlist_falls_through(monkeypatch) -> None:
    png, record = _gen()
    monkeypatch.setattr(
        "src.infrastructure.ocr.vision_geometry.ALLOWED_SAMPLE_SHA256",
        frozenset(),
    )
    page = _page_for(record)
    # empty allowlist -> original controlled fixed-product path still applies (no blanket accept)
    sha, _ = verify_input_identity(png, page)
    assert sha == record.sha256


@pytest.mark.skipif(not os.path.exists(SAMPLE_PATH), reason="需要本地登记的真实样本（step-06/B1）")
def test_verify_input_identity_registered_real_sample_passes() -> None:
    with open(SAMPLE_PATH, "rb") as fh:
        data = fh.read()
    page = OcrPageInput(page_no=1, image_ref=SAMPLE_PATH, width=640, height=360)
    sha, header = verify_input_identity(data, page)
    assert sha == SAMPLE_SHA256
    assert (header.width, header.height) == (640, 360)
