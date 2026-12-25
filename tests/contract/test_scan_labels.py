"""The offline worksheet binds manual labels to the calibrated source page."""

import base64
import hashlib
import json
import re
import stat

import pytest

from scripts.scan_labels import _SCRIPT, create_labels_page
from src.infrastructure.ocr.vision_geometry import controlled_generate_text_png


@pytest.fixture
def inputs(tmp_path):
    image, record = controlled_generate_text_png()
    source = tmp_path / "page.png"
    source.write_bytes(image)
    calibration = {
        "schema": 1,
        "page": 1,
        "width": record.width,
        "height": record.height,
        "image_sha256": hashlib.sha256(image).hexdigest(),
        "cells": [{"cell_id": "</script><b>label</b>", "bbox": [1, 2, 15, 20]}],
    }
    geometry = tmp_path / "calibration.json"
    geometry.write_text(json.dumps(calibration))
    return source, geometry, calibration, tmp_path / "labels.html"


def test_worksheet_binds_identity_and_escapes_labels(inputs):
    source, geometry, calibration, output = inputs
    create_labels_page(source, geometry, output, source_page=7)
    result = output.read_text()
    data = re.search(r'<script type="application/json" id="metadata">(.*?)</script>', result)
    assert data is not None and "<" not in data.group(1)
    assert json.loads(data.group(1)) == {
        **{key: value for key, value in calibration.items() if key != "page"},
        "source_page": 7,
    }
    assert "&lt;/script&gt;&lt;b&gt;label&lt;/b&gt;" in result
    assert base64.b64encode(source.read_bytes()).decode() in result
    digest = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in result
    assert "default-src 'none'" in result and "form-action 'none'" in result
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_worksheet_refuses_mismatched_image_and_existing_output(inputs):
    source, geometry, calibration, output = inputs
    geometry.write_text(json.dumps({**calibration, "image_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="image mismatch"):
        create_labels_page(source, geometry, output, source_page=2)
    assert not output.exists()
    geometry.write_text(json.dumps(calibration))
    output.write_text("existing")
    with pytest.raises(FileExistsError):
        create_labels_page(source, geometry, output, source_page=2)
    assert output.read_text() == "existing"
