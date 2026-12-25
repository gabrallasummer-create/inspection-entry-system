"""Per-call immutable byte binding; no path lookup and no mutable shared input."""

from collections.abc import Callable

from src.domain.extraction.ports import OcrInputError, OcrProvider
from src.domain.extraction.types import OcrPageInput, OcrResult
from src.infrastructure.ocr.vision_response_adapter import PROVIDER_NAME, PROVIDER_VERSION

MAX_INPUT_BYTES = 8_000_000


class BoundBytesOcrProvider:
    """Build a fresh Vision chain for each validated page, preserving fixture identity."""

    name = PROVIDER_NAME
    version = PROVIDER_VERSION

    def __init__(self, factory: Callable[[bytes], OcrProvider]) -> None:
        self._factory = factory

    def extract(self, page: OcrPageInput) -> OcrResult:
        raise OcrInputError("ocr_input_bytes_required")

    def extract_bytes(self, page: OcrPageInput, data: bytes) -> OcrResult:
        if type(data) is not bytes or not data or len(data) > MAX_INPUT_BYTES:
            raise OcrInputError("ocr_input_bytes_invalid")
        return self._factory(data).extract(page)
