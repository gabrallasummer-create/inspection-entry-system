"""Score reviewed cells exactly and keep uncertainty outside the exact-match count."""

import hashlib

import pytest

from scripts.scan_label_score import score_page
from src.infrastructure.ocr.vision_geometry import controlled_generate_text_png


@pytest.fixture
def sample():
    image, record = controlled_generate_text_png()
    width, height = record.width, record.height
    digest = hashlib.sha256(image).hexdigest()
    zones = [{"cell_id": str(i), "bbox": [4 + 34 * i, 10, 30, 50]} for i in range(6)]
    calibration = {
        "schema": 1,
        "page": 1,
        "width": width,
        "height": height,
        "image_sha256": digest,
        "cells": zones,
    }
    labels = {
        "schema": 1,
        "source_page": 3,
        "width": width,
        "height": height,
        "image_sha256": digest,
        "cells": [
            {**zone, "state": state, "text": text}
            for zone, (state, text) in zip(
                zones,
                [
                    ("readable", "0001.20"),
                    ("readable", "0.5"),
                    ("readable", "12"),
                    ("blank", None),
                    ("unclear", None),
                    ("unreviewed", None),
                ],
                strict=True,
            )
        ],
    }

    def observation(x, size, text):
        return {
            "raw_text": text,
            "confidence": 0.98,
            "bbox_origin": "lower-left normalized",
            "bbox": [x / width, 1 - 35 / height, size / width, 10 / height],
        }

    probe = {
        "schema": 1,
        "status": "PASS",
        "width": width,
        "height": height,
        "input_sha256": digest,
        "provider": "Apple Vision",
        "orientation": "up; pre-oriented pixels only",
        "perform_count": 1,
        "observations": [
            observation(10, 10, "0001.20"),
            observation(44, 10, "05"),
            observation(70, 10, "cross boundary"),
            observation(112, 8, "paper speck"),
        ],
    }
    return image, calibration, labels, probe


def test_exact_statistics_exclude_unreviewed_and_do_not_join_crossings(sample):
    result = score_page(*sample, source_page=3)
    assert result["reviewed_readable"] == 3
    assert result["reviewed_blank"] == 1
    assert result["counts"] == {
        "readable_exact": 1,
        "readable_different": 1,
        "readable_ocr_ambiguous": 1,
        "blank_with_text": 1,
        "unclear": 1,
        "unreviewed": 1,
    }


@pytest.mark.parametrize(
    ("problem", "error"),
    [
        ("image", "label image mismatch"),
        ("geometry", "label cells do not match calibration"),
        ("ocr_binding", "OCR result does not match image"),
        ("invented_blank_text", "invalid label state or text"),
    ],
)
def test_refuses_unbound_or_inconsistent_evidence(sample, problem, error):
    image, calibration, labels, probe = sample
    if problem == "image":
        labels["image_sha256"] = "0" * 64
    elif problem == "geometry":
        labels["cells"][0]["bbox"] = [1, 1, 10, 10]
    elif problem == "ocr_binding":
        probe.pop("input_sha256")
    else:
        labels["cells"][3]["text"] = "0"
    with pytest.raises(ValueError, match=error):
        score_page(image, calibration, labels, probe, source_page=3)


@pytest.mark.parametrize("origin", ["top-left normalized", None])
def test_rejects_unexpected_bbox_origin(sample, origin):
    image, calibration, labels, probe = sample
    probe["observations"][0]["bbox_origin"] = origin
    with pytest.raises(ValueError, match="unexpected OCR bbox origin"):
        score_page(image, calibration, labels, probe, source_page=3)


def test_requires_upright_probe_orientation(sample):
    image, calibration, labels, probe = sample
    probe["orientation"] = "left"
    with pytest.raises(ValueError, match="unexpected OCR page orientation"):
        score_page(image, calibration, labels, probe, source_page=3)


def test_rejects_extreme_bounding_box_that_cannot_project_to_pixels(sample):
    image, calibration, labels, probe = sample
    probe["observations"][0]["bbox"] = [-1e308, 0.7, 1.1e308, 0.1]
    probe.update(status="FAIL", code="OBSERVATION_OUT_OF_BOUNDS", out_of_bounds_indices=[0])
    with pytest.raises(ValueError, match="non-finite OCR pixel projection"):
        score_page(image, calibration, labels, probe, source_page=3)
