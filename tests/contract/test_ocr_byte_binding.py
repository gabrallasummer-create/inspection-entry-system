"""Input binding contracts: no OCR process, external files, or production services."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from config.settings import Settings
from src.application.ingestion_service import (
    IngestionRequest,
    IngestionService,
    PageInput,
    StageError,
    _StageContext,
)
from src.domain.extraction.ports import OcrInputError, PageBytesOcrProvider
from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.bound_bytes_provider import MAX_INPUT_BYTES, BoundBytesOcrProvider
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider
from src.infrastructure.ocr.page_bundle import BundlePage, PageBundle
from src.infrastructure.storage.local_storage import LocalStorage


def _page(ref="SYNTHETIC-PAGE-1"):
    return OcrPageInput(page_no=1, image_ref=ref, width=300, height=260)


@pytest.mark.parametrize("ref", ["SYNTHETIC-PAGE-1", "PDF-KEY-PAGE-1", "/outside/a", "../a"])
def test_binding_preserves_bytes_and_never_opens_identity(ref):
    calls = []
    result = Mock()

    def factory(data):
        adapter = Mock()
        adapter.extract.side_effect = lambda page: calls.append((data, page)) or result
        return adapter

    provider = BoundBytesOcrProvider(factory)
    data = b"immutable-upload-page"
    with patch("builtins.open", side_effect=AssertionError("identity must not be opened")):
        assert provider.extract_bytes(_page(ref), data) is result
    assert calls == [(data, _page(ref))]
    assert calls[0][0] is data
    assert isinstance(provider, PageBytesOcrProvider)


@pytest.mark.parametrize("data", [None, b"", bytearray(b"mutable"), b"x" * (MAX_INPUT_BYTES + 1)])
def test_invalid_input_cannot_construct_or_launch_runner(data):
    factory = Mock()
    provider = BoundBytesOcrProvider(factory)
    with pytest.raises(OcrInputError, match="^ocr_input_bytes_invalid$"):
        provider.extract_bytes(_page(), data)
    factory.assert_not_called()


def test_missing_binding_fails_without_path_disclosure():
    factory = Mock()
    with pytest.raises(OcrInputError, match="^ocr_input_bytes_required$"):
        BoundBytesOcrProvider(factory).extract(_page("/private/synthetic"))
    factory.assert_not_called()


def test_parallel_bindings_cannot_exchange_input():
    def factory(data):
        adapter = Mock()
        adapter.extract.side_effect = lambda page: data
        return adapter

    provider = BoundBytesOcrProvider(factory)
    payloads = [f"synthetic-page-{n}".encode() for n in range(30)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda data: provider.extract_bytes(_page(), data), payloads))
    assert results == payloads


def _context(ref):
    request = IngestionRequest(
        pages=(PageInput(1, b"request-is-not-authority", "png", ref, 300, 260),),
        file_name="synthetic.png",
        uploaded_by="contract",
    )
    return _StageContext(
        request=request,
        bundle=PageBundle(0, "synthetic.png", (BundlePage(1, b"validated-bundle", "png"),)),
        file_digest="synthetic",
        batch_id="synthetic",
        slot_no=0,
    )


@pytest.mark.parametrize("ref", ["SYNTHETIC-PAGE-1", "PDF-KEY-PAGE-1"])
def test_ingestion_binds_validated_bundle_not_identity_or_request_data(tmp_path, ref):
    captured = []
    result = Mock()

    def factory(data):
        adapter = Mock()
        adapter.extract.side_effect = lambda page: captured.append((data, page.image_ref)) or result
        return adapter

    service = IngestionService(
        settings=Settings(),
        session_factory=sessionmaker(),
        storage=LocalStorage(tmp_path),
        provider=BoundBytesOcrProvider(factory),
    )
    context = service._stage_extract(_context(ref))
    assert captured == [(b"validated-bundle", ref)]
    assert context.tokens == (result,)


def test_legacy_mock_retains_identity_semantics(tmp_path):
    provider = SyntheticOcrProvider()
    service = IngestionService(
        settings=Settings(),
        session_factory=sessionmaker(),
        storage=LocalStorage(tmp_path),
        provider=provider,
    )
    context = service._stage_extract(_context("SYNTHETIC-PAGE-1"))
    assert context.tokens == (provider.extract(_page()),)
    assert not isinstance(provider, PageBytesOcrProvider)


def test_binding_rejection_becomes_nonretryable_extract_failure(tmp_path):
    provider = BoundBytesOcrProvider(Mock())
    service = IngestionService(
        settings=Settings(),
        session_factory=sessionmaker(),
        storage=LocalStorage(tmp_path),
        provider=provider,
    )
    context = _context("/private/synthetic")
    from dataclasses import replace

    context = replace(context, bundle=PageBundle(0, "s.png", (BundlePage(1, b"", "png"),)))
    with pytest.raises(StageError, match="^extract: ocr_input_invalid$") as error:
        service._stage_extract(context)
    assert error.value.retryable is False


def test_composition_callback_uses_bound_bytes_not_image_ref(tmp_path, monkeypatch):
    import hashlib

    from src.api import deps

    binary = tmp_path / "synthetic-probe"
    binary.write_bytes(b"not-executed")
    callbacks = []

    def runner(**kwargs):
        assert kwargs["require_page_binding"] is True
        callbacks.append(kwargs["input_source"])
        return Mock()

    class Adapter:
        name = "test"
        version = "test"

        def __init__(self, transport):
            pass

        def extract(self, page):
            return callbacks[-1](Mock(page=page), tmp_path / "runner-root")

    monkeypatch.setattr(deps, "VisionProbeRunner", runner)
    monkeypatch.setattr(deps, "VisionResponseAdapter", Adapter)
    provider = deps.build_ocr_provider(
        Settings(
            ocr_provider="vision",
            vision_probe_binary=str(binary),
            vision_probe_binary_sha256=hashlib.sha256(b"not-executed").hexdigest(),
        )
    )
    with patch("builtins.open", side_effect=AssertionError("no input path IO")):
        assert provider.extract_bytes(_page("../outside"), b"one") == (b"one", "recognize")
        assert provider.extract_bytes(_page("/outside"), b"two") == (b"two", "recognize")
        assert callbacks[0](Mock(), tmp_path) == (b"one", "recognize")
    assert len(callbacks) == 2
