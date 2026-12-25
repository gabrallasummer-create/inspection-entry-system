"""Offline calibrator output retains image identity and cannot overwrite input."""

import base64
import hashlib
import json
import re
import stat

import pytest

from scripts.scan_calibrate import _SCRIPT, create_calibrator
from src.infrastructure.ocr.vision_geometry import controlled_generate_text_png


def test_calibrator_embeds_exact_image_identity_and_blocks_network(tmp_path):
    image, record = controlled_generate_text_png()
    source = tmp_path / "page.png"
    source.write_bytes(image)
    output = tmp_path / "calibrator.html"
    create_calibrator(source, output)
    html = output.read_text()
    metadata = re.search(r'<script id="metadata" type="application/json">(.*?)</script>', html)
    assert metadata is not None
    assert json.loads(metadata.group(1)) == {
        "width": record.width,
        "height": record.height,
        "image_sha256": hashlib.sha256(image).hexdigest(),
    }
    assert base64.b64encode(image).decode() in html
    script_hash = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    assert f"script-src 'sha256-{script_hash}'" in html
    assert "connect-src 'none'" in html
    assert "不代表原 PDF 页号" in html
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_output_is_exclusive_and_source_is_not_overwritten(tmp_path):
    image, _ = controlled_generate_text_png()
    source = tmp_path / "page.png"
    source.write_bytes(image)
    with pytest.raises(FileExistsError):
        create_calibrator(source, source)
    assert source.read_bytes() == image
    output = tmp_path / "existing.html"
    output.write_text("unchanged")
    with pytest.raises(FileExistsError):
        create_calibrator(source, output)
    assert output.read_text() == "unchanged"


def test_invalid_and_symlink_inputs_refused_before_output(tmp_path):
    image, _ = controlled_generate_text_png()
    source = tmp_path / "page.png"
    source.write_bytes(image[:30] + b"bad" + image[33:])
    output = tmp_path / "output.html"
    with pytest.raises(ValueError):
        create_calibrator(source, output)
    assert not output.exists()
    source.write_bytes(image)
    link = tmp_path / "link.png"
    link.symlink_to(source)
    with pytest.raises(OSError):
        create_calibrator(link, output)
    assert not output.exists()
