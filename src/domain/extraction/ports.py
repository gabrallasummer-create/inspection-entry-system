"""The ``OcrProvider`` port — the seam every OCR engine is plugged into.

The port lives in the domain so that adapters (mock / paddle / tencent) depend
inward and swapping a provider never touches business code. It only talks in domain
value objects, therefore it performs no IO: an adapter receives an
:class:`OcrPageInput` with an opaque ``image_ref`` and returns an
:class:`OcrResult` whose boxes are tagged with the space they live in.

Pure logic: no IO, no configuration, no clock.
"""

from typing import Protocol, runtime_checkable

from src.domain.extraction.types import OcrPageInput, OcrResult


@runtime_checkable
class OcrProvider(Protocol):
    """Produce tokens + boxes for one page.

    Implementations must state which space their boxes are in (``bbox_space``) and,
    when they performed geometry themselves, prove it by supplying a ``transform_ref``.
    """

    @property
    def name(self) -> str:
        """Stable provider identifier stored on every extracted field."""

    @property
    def version(self) -> str:
        """Provider/response version, so a format change stays attributable."""

    def extract(self, page: OcrPageInput) -> OcrResult:
        """Recognise one page and return tokens in the provider's own box space."""


class OcrInputError(ValueError):
    """A provider requires immutable page bytes instead of a filesystem reference."""


@runtime_checkable
class PageBytesOcrProvider(OcrProvider, Protocol):
    """Optional capability for providers that consume validated in-memory pages."""

    def extract_bytes(self, page: OcrPageInput, data: bytes) -> OcrResult:
        """Read exactly this page's bytes; image_ref remains an opaque identity."""
