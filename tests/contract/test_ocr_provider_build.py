from __future__ import annotations

import hashlib

import pytest

from src.api.deps import build_ocr_provider
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider


def _settings(**overrides):
    from config.settings import Settings

    base = {"ocr_provider": "mock"}
    base.update(overrides)
    return Settings(**base)


def test_default_mock_returns_synthetic() -> None:
    """默认 mock（未显式配置 vision）仍回落 Synthetic，行为不变。"""
    provider = build_ocr_provider(_settings(ocr_provider="mock"))
    assert isinstance(provider, SyntheticOcrProvider)


def test_vision_missing_binary_raises() -> None:
    """ocr_provider=vision 但 binary 不存在 -> 显式失败，不静默回落。"""
    with pytest.raises(RuntimeError):
        build_ocr_provider(
            _settings(
                ocr_provider="vision",
                vision_probe_binary="/nonexistent/binary",
                vision_probe_binary_sha256="deadbeef",
            )
        )


def test_vision_empty_binary_raises() -> None:
    """ocr_provider=vision 但 binary/sha 为空 -> 显式失败。"""
    with pytest.raises(RuntimeError):
        build_ocr_provider(
            _settings(ocr_provider="vision", vision_probe_binary="", vision_probe_binary_sha256="")
        )


def test_vision_sha_mismatch_raises(tmp_path) -> None:
    """ocr_provider=vision 但 sha256 不匹配 -> 显式失败。"""
    binary = tmp_path / "probe"
    binary.write_bytes(b"fake-macho")
    with pytest.raises(RuntimeError):
        build_ocr_provider(
            _settings(
                ocr_provider="vision",
                vision_probe_binary=str(binary),
                vision_probe_binary_sha256="wrong-sha",
            )
        )


def test_vision_valid_builds_real_provider(tmp_path) -> None:
    """ocr_provider=vision 且 binary/sha 匹配 -> 构建真实链路（不 launch）。"""
    binary = tmp_path / "probe"
    payload = b"fake-macho"
    binary.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    provider = build_ocr_provider(
        _settings(
            ocr_provider="vision",
            vision_probe_binary=str(binary),
            vision_probe_binary_sha256=sha,
        )
    )
    # 真实链路对象，不是 Synthetic 回落
    assert not isinstance(provider, SyntheticOcrProvider)
