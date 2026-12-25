"""Explicitly disabled Tencent cloud OCR boundary; performs no network access."""

from src.domain.extraction.types import OcrPageInput, OcrResult


class TencentOcrProvider:
    name = "tencent"
    version = "tencent-stub-v1"

    def __init__(self, *, enable_cloud_ocr: bool = False) -> None:
        if not enable_cloud_ocr:
            raise ValueError("Tencent OCR requires explicit enable_cloud_ocr=True")

    def extract(self, page: OcrPageInput) -> OcrResult:
        raise NotImplementedError(
            "Tencent OCR cloud integration is unimplemented; keep local OCR enabled"
        )
