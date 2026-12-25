"""Offline contract tests for wiring OCR_PROVIDER=vision into FastAPI uploads."""

from __future__ import annotations

import hashlib
import struct
import zlib
from base64 import b64encode
from pathlib import Path
from typing import Any

import pytest
from conftest import authenticated_client
from pydantic import SecretStr

from config.settings import Settings
from src.api import deps
from src.api.main import create_app
from src.infrastructure.ocr.bound_bytes_provider import MAX_INPUT_BYTES
from src.infrastructure.ocr.vision_response_adapter import PROVIDER_NAME, PROVIDER_VERSION
from tests.contract.test_resource_ownership_migration import ok


def _minimal_png(width: int = 32, height: int = 24, marker: bytes = b"real-scan") -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\xff\xff\xff" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"tEXt", b"Comment\x00" + marker)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _vision_settings(tmp_path: Path, db: Path, *, binary: str, sha: str) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        db_url=SecretStr(f"sqlite:///{db}"),
        storage_local_path=tmp_path / "storage",
        ocr_provider="vision",
        vision_probe_binary=binary,
        vision_probe_binary_sha256=sha,
    )


def test_create_app_validates_vision_probe_binary(tmp_path: Path) -> None:
    db = tmp_path / "v.db"
    ok(db, "upgrade", "head")
    with pytest.raises(ValueError, match="ocr_provider=vision"):
        create_app(_vision_settings(tmp_path, db, binary="", sha=""))

    binary = tmp_path / "probe"
    binary.write_bytes(b"fake-vision-bin")
    with pytest.raises(ValueError, match="ocr_provider=vision"):
        create_app(_vision_settings(tmp_path, db, binary=str(binary), sha="0" * 64))


def test_vision_mode_accepts_real_png_and_mock_mode_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "vision.db"
    ok(db, "upgrade", "head")
    binary = tmp_path / "probe"
    binary.write_bytes(b"fake-vision-bin")
    sha = hashlib.sha256(b"fake-vision-bin").hexdigest()

    class _FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            self._input_source = kwargs["input_source"]

        def run(self, req: Any) -> Any:
            return req

    class _FakeTransport:
        def __init__(self, runner: Any) -> None:
            self._runner = runner

        def extract(self, page: Any) -> dict[str, object]:
            return {
                "schema": 1,
                "status": "PASS",
                "page_no": page.page_no,
                "width": page.width,
                "height": page.height,
                "bbox_space": "ORIG",
                "orientation": "up",
                "observations": [
                    {
                        "raw_text": "14.43",
                        "confidence": 0.96,
                        "bbox": [0.1, 0.2, 0.3, 0.1],
                    }
                ],
            }

    monkeypatch.setattr(deps, "VisionProbeRunner", _FakeRunner)
    monkeypatch.setattr(deps, "ControlledTransport", _FakeTransport)

    png = _minimal_png(32, 24)
    vision_settings = _vision_settings(tmp_path, db, binary=str(binary), sha=sha)
    with authenticated_client(vision_settings) as client:
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["integrations"]["ocr"] == f"{PROVIDER_NAME}@{PROVIDER_VERSION}"

        upload = client.post(
            "/api/v1/uploads",
            json={
                "detection_date": "2026-12-19",
                "pages": [{"file_name": "real.png", "data_base64": b64encode(png).decode()}],
            },
        )
        assert upload.status_code == 201, upload.text
        body = upload.json()
        assert body["synthetic"] is False
        assert body["pages"][0]["field_count"] == 1
        batch_id = body["batch_id"]

        orig = client.get(f"/api/v1/batches/{batch_id}/pages/1/orig")
        assert orig.status_code == 200 and orig.content == png

        fields = client.get(f"/api/v1/batches/{batch_id}/pages/1/fields")
        assert fields.status_code == 200
        items = fields.json()
        assert len(items) == 1
        assert items[0]["raw_text"] == "14.43"
        assert items[0]["bbox"] is not None
        assert items[0]["confidence"] == pytest.approx(0.96)

        bad_b64 = b64encode(b"not-a-png").decode()
        bad_png = client.post(
            "/api/v1/uploads",
            json={
                "detection_date": "2026-12-19",
                "pages": [{"file_name": "bad.png", "data_base64": bad_b64}],
            },
        )
        assert bad_png.status_code == 415
        assert bad_png.json()["code"] == "UNSUPPORTED_INPUT"

        huge = _minimal_png(16, 16, marker=b"x" * (MAX_INPUT_BYTES + 1))
        too_big = client.post(
            "/api/v1/uploads",
            json={
                "detection_date": "2026-12-19",
                "pages": [{"file_name": "huge.png", "data_base64": b64encode(huge).decode()}],
            },
        )
        assert too_big.status_code == 413
        assert too_big.json()["code"] == "FILE_TOO_LARGE"

    # Verify allow_any_png stays strictly opt-in in vision_geometry.
    from src.domain.extraction.types import OcrPageInput
    from src.infrastructure.ocr.vision_geometry import verify_input_identity
    from src.infrastructure.ocr.vision_response_adapter import VisionAdapterTransportError

    page = OcrPageInput(page_no=1, image_ref="vision-opt-in", width=32, height=24)
    with pytest.raises(VisionAdapterTransportError):
        verify_input_identity(png, page)
    verified_sha, verified_header = verify_input_identity(png, page, allow_any_png=True)
    assert verified_sha == hashlib.sha256(png).hexdigest()
    assert (verified_header.width, verified_header.height) == (32, 24)

    # Under mock mode, the exact same unregistered PNG must still be refused.
    mock_settings = Settings(
        _env_file=None,
        app_env="test",
        db_url=SecretStr(f"sqlite:///{db}"),
        storage_local_path=tmp_path / "storage",
        ocr_provider="mock",
    )
    with authenticated_client(mock_settings) as client:
        refused = client.post(
            "/api/v1/uploads",
            json={
                "detection_date": "2026-12-19",
                "pages": [{"file_name": "real.png", "data_base64": b64encode(png).decode()}],
            },
        )
        assert refused.status_code == 415
        assert refused.json()["code"] == "SYNTHETIC_FIXTURE_REQUIRED"


def _minimal_single_page_pdf() -> bytes:
    """Build a valid minimal single-page PDF using pypdfium2."""
    import io

    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument.new()
    try:
        doc.new_page(200, 150)
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()
    finally:
        doc.close()


def test_vision_mode_accepts_real_pdf_and_mock_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "vision_pdf.db"
    ok(db, "upgrade", "head")
    binary = tmp_path / "probe"
    binary.write_bytes(b"fake-vision-bin")
    sha = hashlib.sha256(b"fake-vision-bin").hexdigest()

    class _FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            self._input_source = kwargs["input_source"]

        def run(self, req: Any) -> Any:
            return req

    class _FakeTransport:
        def __init__(self, runner: Any) -> None:
            self._runner = runner

        def extract(self, page: Any) -> dict[str, object]:
            return {
                "schema": 1,
                "status": "PASS",
                "page_no": page.page_no,
                "width": page.width,
                "height": page.height,
                "bbox_space": "ORIG",
                "orientation": "up",
                "observations": [
                    {
                        "raw_text": "PDF-OK",
                        "confidence": 0.95,
                        "bbox": [0.1, 0.2, 0.3, 0.1],
                    }
                ],
            }

    monkeypatch.setattr(deps, "VisionProbeRunner", _FakeRunner)
    monkeypatch.setattr(deps, "ControlledTransport", _FakeTransport)

    pdf_bytes = _minimal_single_page_pdf()
    vision_settings = Settings(
        _env_file=None,
        app_env="test",
        db_url=SecretStr(f"sqlite:///{db}"),
        storage_local_path=tmp_path / "storage",
        ocr_provider="vision",
        vision_probe_binary=str(binary),
        vision_probe_binary_sha256=sha,
        pdf_ingest_enabled=True,
    )
    with authenticated_client(vision_settings) as client:
        up = client.post(
            "/api/v1/uploads",
            json={
                "detection_date": "2026-12-25",
                "pages": [
                    {"file_name": "scan_real.pdf", "data_base64": b64encode(pdf_bytes).decode()}
                ],
            },
        )
        assert up.status_code == 201, up.text
        body = up.json()
        assert body["synthetic"] is False
        assert body["pages"][0]["field_count"] == 1

    mock_settings = Settings(
        _env_file=None,
        app_env="test",
        db_url=SecretStr(f"sqlite:///{db}"),
        storage_local_path=tmp_path / "storage",
        ocr_provider="mock",
        pdf_ingest_enabled=True,
    )
    with authenticated_client(mock_settings) as client:
        refused = client.post(
            "/api/v1/uploads",
            json={
                "detection_date": "2026-12-25",
                "pages": [
                    {"file_name": "scan_real.pdf", "data_base64": b64encode(pdf_bytes).decode()}
                ],
            },
        )
        assert refused.status_code == 415
        assert refused.json()["code"] == "SYNTHETIC_FIXTURE_REQUIRED"
