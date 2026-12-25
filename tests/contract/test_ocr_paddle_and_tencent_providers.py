import struct
import zlib
from base64 import b64encode
from pathlib import Path

import pytest
from conftest import authenticated_client
from pydantic import SecretStr

from config.settings import Settings
from src.api.deps import build_ocr_provider
from src.domain.extraction.ports import OcrInputError, OcrProvider, PageBytesOcrProvider
from src.domain.extraction.types import BBoxSpace, OcrPageInput
from src.infrastructure.ocr.paddle_provider import (
    PaddleOcrProvider,
    _normalize_paddle_output,
)
from src.infrastructure.ocr.tencent_provider import TencentOcrProvider
from tests.contract.test_resource_ownership_migration import ok

PAGE = OcrPageInput(page_no=3, image_ref="opaque", width=400, height=300)


class Engine:
    def __call__(self, data: bytes):
        assert data == b"image"
        return [
            {"text": "poly", "confidence": 0.8, "bbox": [[3, 4], [9, 4], [9, 12], [3, 12]]},
            {"text": "rect", "confidence": 1.0, "bbox": [10, 20, 6, 7]},
        ]


def test_paddle_implements_contract_and_normalizes_bbox():
    provider = PaddleOcrProvider(engine=Engine())
    assert isinstance(provider, OcrProvider)
    assert isinstance(provider, PageBytesOcrProvider)
    result = provider.extract_bytes(PAGE, b"image")
    assert result.provider == "paddle"
    assert result.provider_version == "paddle-local-v1"
    assert result.bbox_space is BBoxSpace.ORIG
    first, second = result.tokens
    assert (first.bbox.x, first.bbox.y, first.bbox.width, first.bbox.height) == (3, 4, 6, 8)
    assert (second.bbox.x, second.bbox.y, second.bbox.width, second.bbox.height) == (
        10,
        20,
        6,
        7,
    )


def test_paddle_rejects_invalid_confidence_and_bbox():
    for detection in (
        {"text": "x", "confidence": 1.1, "bbox": [1, 2, 3, 4]},
        {"text": "x", "confidence": 0.5, "bbox": [1, 2, 0, 4]},
    ):
        provider = PaddleOcrProvider(engine=lambda data, d=detection: [d])
        with pytest.raises(OcrInputError):
            provider.extract_bytes(PAGE, b"image")


def test_paddle_requires_validated_page_bytes():
    provider = PaddleOcrProvider(engine=Engine())
    with pytest.raises(OcrInputError, match="validated in-memory page bytes"):
        provider.extract(PAGE)
    with pytest.raises(OcrInputError):
        provider.extract_bytes(PAGE, b"")


def test_tencent_is_explicit_stub():
    with pytest.raises(ValueError, match="explicit enable_cloud_ocr=True"):
        TencentOcrProvider(enable_cloud_ocr=False)
    with pytest.raises(NotImplementedError, match="unimplemented"):
        TencentOcrProvider(enable_cloud_ocr=True).extract(PAGE)


def test_provider_build_routing(monkeypatch):
    mock = build_ocr_provider(Settings(ocr_provider="mock"))
    assert mock.name == "synthetic-mock-a"
    monkeypatch.setattr("src.api.deps.load_default_paddle_engine", lambda: Engine())
    assert isinstance(build_ocr_provider(Settings(ocr_provider="paddle")), PaddleOcrProvider)
    assert isinstance(
        build_ocr_provider(Settings(ocr_provider="tencent", enable_cloud_ocr=True)),
        TencentOcrProvider,
    )
    with pytest.raises(ValueError):
        Settings(ocr_provider="tencent", enable_cloud_ocr=False)


def test_paddle_missing_optional_dependency_is_explicit(monkeypatch):
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr("src.infrastructure.ocr.paddle_provider.import_module", missing)
    with pytest.raises(RuntimeError, match="paddleocr optional dependency is not installed"):
        build_ocr_provider(Settings(ocr_provider="paddle"))


def test_vision_route_stays_unchanged(tmp_path):
    binary = tmp_path / "probe"
    binary.write_bytes(b"fake")
    import hashlib

    provider = build_ocr_provider(
        Settings(
            ocr_provider="vision",
            vision_probe_binary=str(binary),
            vision_probe_binary_sha256=hashlib.sha256(b"fake").hexdigest(),
        )
    )
    assert provider.name != "synthetic-mock-a"


def test_normalize_paddle_output_supports_v2_and_v3_and_filters_invalid():
    v2_raw = [
        [
            [[[1, 2], [21, 2], [21, 12], [1, 12]], ("10.5", 0.96)],
            [[[1, 2], [1, 2], [1, 12], [1, 12]], ("degenerate", 0.9)],
            [[[1, 2], [10, 2], [10, 12], [1, 12]], ("   ", 0.9)],
            [[[1, 2], [10, 2], [10, 12], [1, 12]], ("bad-score", 1.5)],
        ]
    ]
    v2_norm = _normalize_paddle_output(v2_raw)
    assert v2_norm == [
        {
            "text": "10.5",
            "confidence": 0.96,
            "bbox": [[1.0, 2.0], [21.0, 2.0], [21.0, 12.0], [1.0, 12.0]],
        }
    ]

    v3_raw = [
        {
            "rec_texts": ["BATCH-01", ""],
            "rec_scores": [0.91, 0.99],
            "rec_polys": [
                [[5, 6], [45, 6], [45, 20], [5, 20]],
                [[5, 6], [45, 6], [45, 20], [5, 20]],
            ],
        }
    ]
    v3_norm = _normalize_paddle_output(v3_raw)
    assert v3_norm == [
        {
            "text": "BATCH-01",
            "confidence": 0.91,
            "bbox": [[5.0, 6.0], [45.0, 6.0], [45.0, 20.0], [5.0, 20.0]],
        }
    ]


def _minimal_png(width: int = 32, height: int = 24) -> bytes:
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
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def test_paddle_mode_accepts_real_png_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "paddle.db"
    ok(db, "upgrade", "head")

    class _PngEngine:
        def __call__(self, data: bytes):
            assert data.startswith(b"\x89PNG\r\n\x1a\n")
            return [
                {"text": "poly", "confidence": 0.8, "bbox": [[3, 4], [9, 4], [9, 12], [3, 12]]},
                {"text": "rect", "confidence": 1.0, "bbox": [10, 20, 6, 7]},
            ]

    monkeypatch.setattr("src.api.deps.load_default_paddle_engine", lambda: _PngEngine())

    settings = Settings(
        _env_file=None,
        app_env="test",
        db_url=SecretStr(f"sqlite:///{db}"),
        storage_local_path=tmp_path / "storage",
        ocr_provider="paddle",
    )
    png_bytes = _minimal_png()
    with authenticated_client(settings) as client:
        rz = client.get("/readyz")
        assert rz.status_code == 200
        assert rz.json()["integrations"]["ocr"] == "paddle@paddle-local-v1"

        up = client.post(
            "/api/v1/uploads",
            json={
                "detection_date": "2026-12-25",
                "pages": [
                    {
                        "file_name": "scan_real.png",
                        "data_base64": b64encode(png_bytes).decode(),
                    }
                ],
            },
        )
        assert up.status_code == 201, up.text
        body = up.json()
        assert body["synthetic"] is False
        assert body["pages"][0]["field_count"] == 2
