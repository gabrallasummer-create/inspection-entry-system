"""Diagnostic evidence remains reviewable without becoming accepted OCR input."""

import json
import re
import stat

import pytest

from scripts.scan_review import build_review, render_page
from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.vision_geometry import controlled_generate_text_png
from src.infrastructure.ocr.vision_response_adapter import (
    VisionAdapterError,
    decode_vision_response,
)


def sample():
    png, record = controlled_generate_text_png()
    payload = {
        "schema": 1,
        "status": "PASS",
        "width": record.width,
        "height": record.height,
        "observations": [
            {"raw_text": "0001 2.05", "bbox": [0.1, 0.2, 0.3, 0.4], "confidence": 0.6}
        ],
    }
    return png, payload


def test_review_keeps_text_confidence_and_flips_coordinates_once():
    png, payload = sample()
    content = render_page(png, payload, 3)
    assert "0001 2.05" in content
    assert "0.600" in content
    assert "低置信度" in content
    assert 'id="p3-o0"' in content
    match = re.search(r'<rect x="[^"]+" y="([^"]+)"', content)
    assert match is not None
    assert float(match[1]) == pytest.approx(37.6)  # lower-left to top-left
    assert "[0.1, 0.2, 0.3, 0.4]" in content


@pytest.mark.parametrize("bbox", [[-0.0003, 0.2, 0.7, 0.06], [0.32, 0.948, 0.284, 0.055]])
def test_boundary_evidence_retained_but_strict_adapter_rejects(bbox):
    png, payload = sample()
    payload.update(status="FAIL", code="OBSERVATION_OUT_OF_BOUNDS", out_of_bounds_indices=[0])
    payload["observations"][0]["bbox"] = bbox
    content = render_page(png, payload, 1)
    assert json.dumps(bbox) in content
    assert "越界，待核对" in content
    normalized = dict(payload, page_no=1, bbox_space="ORIG", orientation="up")
    page = OcrPageInput(
        page_no=1, image_ref="local.png", width=payload["width"], height=payload["height"]
    )
    with pytest.raises(VisionAdapterError):
        decode_vision_response(normalized, page)


def test_text_cannot_inject_html_or_svg():
    png, payload = sample()
    payload["observations"][0]["raw_text"] = '</title><script>alert("x")</script>&'
    content = render_page(png, payload, 1)
    assert "<script>" not in content
    assert "&lt;script&gt;" in content


@pytest.mark.parametrize(
    "patch",
    [
        {"schema": True},
        {"schema": 2},
        {"width": True},
        {"width": 1},
        {"status": "FAIL", "code": "VISION_PERFORM_FAILED"},
        {"observations": None},
    ],
)
def test_malformed_or_unreviewable_response_rejected(patch):
    png, payload = sample()
    payload.update(patch)
    with pytest.raises(ValueError):
        render_page(png, payload, 1)


@pytest.mark.parametrize(
    "bbox", [[0, 0, 0, 1], [0, 0, float("nan"), 1], [True, 0, 1, 1], [0, 0, 1]]
)
def test_invalid_box_rejected(bbox):
    png, payload = sample()
    payload["observations"][0]["bbox"] = bbox
    with pytest.raises(ValueError):
        render_page(png, payload, 1)


@pytest.mark.parametrize("indices", [[], [1], [False], [0, 0], None])
def test_boundary_indices_must_match_geometry(indices):
    png, payload = sample()
    payload.update(status="FAIL", code="OBSERVATION_OUT_OF_BOUNDS", out_of_bounds_indices=indices)
    payload["observations"][0]["bbox"] = [-0.01, 0.1, 0.5, 0.5]
    with pytest.raises(ValueError):
        render_page(png, payload, 1)


def test_outside_box_cannot_be_presented_as_pass():
    png, payload = sample()
    payload["observations"][0]["bbox"] = [-0.01, 0.1, 0.5, 0.5]
    with pytest.raises(ValueError):
        render_page(png, payload, 1)


def test_build_is_owner_only_self_contained_and_does_not_overwrite(tmp_path):
    png, payload = sample()
    (tmp_path / "upright-1.png").write_bytes(png)
    (tmp_path / "ocr-1.json").write_text(json.dumps(payload))
    output = tmp_path / "review.html"
    build_review(tmp_path, 1, output)
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    content = output.read_text()
    assert "data:image/png;base64," in content
    assert "Content-Security-Policy" in content
    assert "不能保存修改" in content
    with pytest.raises(FileExistsError):
        build_review(tmp_path, 1, output)
    assert output.read_text() == content


def test_failed_page_leaves_no_partial_report(tmp_path):
    png, payload = sample()
    (tmp_path / "upright-1.png").write_bytes(png)
    (tmp_path / "ocr-1.json").write_text(json.dumps(payload))
    output = tmp_path / "review.html"
    with pytest.raises(FileNotFoundError):
        build_review(tmp_path, 2, output)
    assert not output.exists()


def test_corrupt_header_rejected():
    png, payload = sample()
    with pytest.raises(ValueError):
        render_page(png[:30] + b"xxx" + png[33:], payload, 1)


def calibration_for(png, payload, page=1):
    import hashlib

    return {
        "schema": 1,
        "page": page,
        "width": payload["width"],
        "height": payload["height"],
        "image_sha256": hashlib.sha256(png).hexdigest(),
        "cells": [{"cell_id": "A1", "bbox": [20, 30, 75, 60]}],
    }


def test_calibration_assigns_only_strictly_contained_box_after_single_y_flip():
    png, payload = sample()
    calibration = calibration_for(png, payload)
    payload["observations"].append(
        {"raw_text": "second", "bbox": [0.4, 0.2, 0.2, 0.4], "confidence": 0.9}
    )
    content = render_page(png, payload, 1, calibration=calibration)
    assert "候选单元格：A1" in content
    assert "单元格未确定" in content
    assert 'stroke="#067647"' in content
    assert "待核对" in content


def test_calibration_ids_are_escaped():
    png, payload = sample()
    calibration = calibration_for(png, payload)
    calibration["cells"][0]["cell_id"] = '<script>"&'
    content = render_page(png, payload, 1, calibration=calibration)
    assert "<script>" not in content
    assert "&lt;script&gt;" in content


@pytest.mark.parametrize(
    "patch",
    [
        {"schema": True},
        {"page": 2},
        {"width": 100},
        {"height": 100},
        {"image_sha256": "0" * 64},
        {"cells": []},
        {"cells": [{"cell_id": "x", "bbox": [-1, 0, 3, 3]}]},
        {"cells": [{"cell_id": "x", "bbox": [1, 1, True, 3]}]},
        {"cells": [{"cell_id": "x", "bbox": [1, 1, 3, 3]}, {"cell_id": "y", "bbox": [2, 2, 3, 3]}]},
        {"extra": 1},
    ],
)
def test_bad_calibration_rejects_without_silent_fallback(patch):
    png, payload = sample()
    calibration = calibration_for(png, payload)
    calibration.update(patch)
    with pytest.raises(ValueError):
        render_page(png, payload, 1, calibration=calibration)


def test_failed_calibration_does_not_create_report(tmp_path):
    png, payload = sample()
    (tmp_path / "upright-1.png").write_bytes(png)
    (tmp_path / "ocr-1.json").write_text(json.dumps(payload))
    calibration = calibration_for(png, payload, page=2)
    path = tmp_path / "calibration.json"
    path.write_text(json.dumps(calibration))
    output = tmp_path / "review.html"
    with pytest.raises(ValueError):
        build_review(tmp_path, 1, output, calibration_path=path)
    assert not output.exists()


def test_calibration_cli_file_cannot_be_null(tmp_path):
    path = tmp_path / "calibration.json"
    path.write_text("null")
    with pytest.raises(ValueError):
        build_review(tmp_path, 1, tmp_path / "review.html", calibration_path=path)
