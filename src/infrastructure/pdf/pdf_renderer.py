"""PDF bytes -> ordered canonical pages, with output-side budgets enforced.

Everything here is measured behaviour of PDFium in this repository, not assumed:

* **``/Rotate`` is applied by PDFium itself.** Rendering a page that carries
  ``/Rotate 90`` with ``rotation=0`` already yields rotated pixels (proved by rendering
  the same asymmetric ink block with and without ``/Rotate`` and comparing the ink
  bounding box). We therefore never pass an extra rotation and only *record* what PDFium
  applied — passing ``rotation=`` would rotate twice.
* **Pixel sizes round up, not to nearest.** A 595 x 842 pt page at 150 DPI renders to
  1240 x 1755 px (1239.58 -> 1240, 1754.17 -> 1755).
* **8-bit greyscale surfaces have no row padding** (``stride == width``), but this module
  still strips stride generally so a different surface format could not silently leak
  padding into the digest.
* **A missing password surfaces as ``FPDF_ERR_PASSWORD``/``FPDF_ERR_SECURITY``**, a broken
  file as ``FPDF_ERR_FORMAT``. Neither is ever worked around: no password is accepted.
* **The PDFium flag set is fixed, and it includes annotations.** ``page.render`` is called
  with ``rotation=0``, ``may_draw_forms=False`` and nothing else, so pypdfium2's defaults
  apply: ``draw_annots=True`` -> ``FPDF_ANNOT``, and *not* ``FPDF_LCD_TEXT``,
  ``FPDF_PRINTING``, ``FPDF_GRAYSCALE`` or any of the ``NO_SMOOTH*`` flags. Annotation
  appearance streams are therefore part of the rendered pixels and so part of every
  ``page_digest``: turning ``draw_annots`` off would silently change the canonical bytes
  of every already-ingested page while leaving every source PDF untouched. That is a
  **breaking change to the bundle identity**, not a rendering tweak — it has to be a
  deliberate version bump (``CANONICAL_VERSION``), never a flag flip.

All-or-nothing (§5.4): every page is rendered and budget-checked **in memory** before the
caller receives anything, and any failure closes the document and bitmaps. The caller can
therefore treat "no exception" as "a complete set of pages" and "exception" as "nothing
was written".
"""

from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from src.infrastructure.pdf.canonical_png import encode_gray8_png
from src.infrastructure.pdf.render_params import RenderParams

# -- failure taxonomy -----------------------------------------------------------------


class PdfRenderError(Exception):
    """Base class for every refusal raised here."""


class PdfMalformedError(PdfRenderError):
    """The bytes cannot be read as a PDF at all."""


class PdfEncryptedError(PdfRenderError):
    """The document is password-protected or uses an unsupported security scheme."""


class PdfPageLimitExceeded(PdfRenderError):
    """The document has more pages than the structural ceiling allows."""


class PdfBudgetExceeded(PdfRenderError):
    """A rendering budget (per-page pixels or whole-document bitmap bytes) was exceeded."""


class PdfRenderTimeout(PdfRenderError):
    """Rendering exceeded a configured time budget."""


# -- budgets ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderBudgets:
    """Output-side limits. All of them are in force simultaneously (§5.9).

    They are deliberately *not* wired to ``Settings`` here: this module stays free of the
    configuration layer, and the composition layer copies the approved values across. The
    defaults below mirror them, and a test asserts the two cannot drift apart.

    The two timeouts are an **observed deadline, not a hard cancellation** (review note,
    round 4): a render already running inside PDFium cannot be interrupted from Python, so
    a slow page still runs to completion before it is refused. Whatever maps
    ``PdfRenderTimeout`` to an HTTP error must therefore say "the render exceeded the
    configured budget and the request was rejected" — **not** "rendering was stopped after
    N seconds". Real isolation would need a subprocess worker, which is out of scope here.
    """

    max_pages: int = 200
    max_page_pixels: int = 20_000_000
    max_document_bitmap_bytes: int = 128 * 1024 * 1024
    page_timeout_seconds: float = 5.0
    document_timeout_seconds: float = 60.0


# -- results ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderedPage:
    """One rendered page, ready to become a ``PageInput``."""

    page_no: int
    width: int
    height: int
    dpi: int
    rotation_applied: int
    png_bytes: bytes
    page_digest: str
    raw_bytes: int


@dataclass(frozen=True, slots=True)
class RenderedDocument:
    """A complete, self-consistent set of rendered pages."""

    source_digest: str
    render_params_digest: str
    render_params: RenderParams
    pages: tuple[RenderedPage, ...]
    total_raw_bytes: int

    @property
    def page_count(self) -> int:
        return len(self.pages)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- rendering -------------------------------------------------------------------------


def _open(data: bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        code = getattr(exc, "err_code", None)
        if code in (pdfium_c.FPDF_ERR_PASSWORD, pdfium_c.FPDF_ERR_SECURITY):
            raise PdfEncryptedError("encrypted or unsupported security scheme") from None
        raise PdfMalformedError(f"cannot read these bytes as a PDF (code={code})") from None


def _gray_maker(width: int, height: int, **_kwargs: object) -> pdfium.PdfBitmap:
    # D11: PDFium emits a native 8-bit greyscale surface, so no BGR -> grey conversion
    # (and therefore no colour-conversion uncertainty) is involved at all.
    return pdfium.PdfBitmap.new_native(width, height, format=pdfium_c.FPDFBitmap_Gray)


def _strip_padding(buffer: bytes, width: int, height: int, stride: int) -> bytes:
    """Drop any row padding so the renderer's memory layout never reaches the digest."""
    if stride == width:
        return buffer
    return b"".join(buffer[row * stride : row * stride + width] for row in range(height))


def render_document(
    data: bytes,
    params: RenderParams | None = None,
    budgets: RenderBudgets | None = None,
    *,
    clock: object | None = None,
) -> RenderedDocument:
    """Render every page of ``data`` into canonical PNG bytes, or refuse with nothing done.

    ``source_digest`` is computed here, from the bytes actually uploaded: the caller never
    gets to declare it (N2). Returns only when *all* pages are rendered and every budget
    holds, so a failure can never leave a partial set behind.
    """
    params = params or RenderParams()
    budgets = budgets or RenderBudgets()
    monotonic = getattr(clock, "monotonic", time.monotonic)
    source_digest = sha256_hex(data)

    if not data:
        # Refuse before touching the library: an empty payload is not a PDF, and letting it
        # fall through would make the reason depend on a third-party error message.
        raise PdfMalformedError("empty payload")

    doc = _open(data)
    pages: list[RenderedPage] = []
    total_raw = 0
    started = monotonic()
    try:
        page_count = len(doc)
        # Accepted as an unreachable defensive branch (review D5, closed without a
        # dedicated test): ``build_pdf`` refuses zero pages and PDFium does not hand out a
        # document without one. Manufacturing a malformed fixture purely for coverage would
        # pin behaviour nobody can reach. Kept because "no pages" must never silently
        # become "zero pages rendered successfully".
        if page_count < 1:
            raise PdfMalformedError("document has no pages")
        if page_count > budgets.max_pages:
            raise PdfPageLimitExceeded(
                f"{page_count} pages exceeds the {budgets.max_pages}-page ceiling"
            )

        for index in range(page_count):
            elapsed = monotonic() - started
            if elapsed > budgets.document_timeout_seconds:
                raise PdfRenderTimeout(
                    f"document render budget {budgets.document_timeout_seconds}s exhausted "
                    f"before page {index + 1}"
                )

            page_started = monotonic()
            page = doc[index]
            bitmap = None
            try:
                rotation_applied = int(page.get_rotation())
                width_pt, height_pt = page.get_size()
                # Pre-flight estimate: refuse an absurd page before allocating it. The
                # authoritative check below uses the bitmap actually produced.
                estimate = math.ceil(width_pt * params.scale) * math.ceil(height_pt * params.scale)
                if estimate > budgets.max_page_pixels:
                    raise PdfBudgetExceeded(
                        f"page {index + 1} needs about {estimate} px, over the "
                        f"{budgets.max_page_pixels} px per-page ceiling"
                    )
                # D6: the flag set is deliberately left at pypdfium2's defaults apart
                # from the two arguments below, which is what makes ``FPDF_ANNOT`` apply.
                # Annotation appearance streams are therefore *in* the canonical bytes:
                # flipping ``draw_annots`` would re-identify every stored page. See the
                # module docstring; do not "optimise" this call without a version bump.
                bitmap = page.render(
                    scale=params.scale,
                    rotation=0,  # PDFium already applies /Rotate; see module docstring
                    bitmap_maker=_gray_maker,
                    may_draw_forms=False,
                )
                # Capture the geometry *before* the ``finally`` closes the bitmap.
                width, height = bitmap.width, bitmap.height
                samples = _strip_padding(bytes(bitmap.buffer), width, height, bitmap.stride)
                raw_bytes = width * height
                if raw_bytes > budgets.max_page_pixels:
                    raise PdfBudgetExceeded(
                        f"page {index + 1} is {raw_bytes} px, over the "
                        f"{budgets.max_page_pixels} px per-page ceiling"
                    )
                if total_raw + raw_bytes > budgets.max_document_bitmap_bytes:
                    raise PdfBudgetExceeded(
                        f"cumulative bitmap bytes would reach {total_raw + raw_bytes}, over "
                        f"the {budgets.max_document_bitmap_bytes} byte document budget"
                    )
            finally:
                if bitmap is not None:
                    bitmap.close()
                page.close()

            # Best effort, and honest about being so: a render already running inside
            # PDFium cannot be interrupted from Python. The check bounds the *observed*
            # time, which is what a decompression bomb actually costs us.
            if monotonic() - page_started > budgets.page_timeout_seconds:
                raise PdfRenderTimeout(
                    f"page {index + 1} took longer than {budgets.page_timeout_seconds}s"
                )

            png_bytes = encode_gray8_png(
                samples,
                width,
                height,
                filter_type=params.png_filter,
                compress_level=params.png_compress_level,
            )
            total_raw += raw_bytes
            pages.append(
                RenderedPage(
                    page_no=index + 1,
                    width=width,
                    height=height,
                    dpi=params.dpi,
                    rotation_applied=rotation_applied,
                    png_bytes=png_bytes,
                    page_digest=sha256_hex(png_bytes),
                    raw_bytes=raw_bytes,
                )
            )
    except pdfium.PdfiumError as exc:  # a page failed while rendering
        raise PdfMalformedError(f"rendering failed (PDFium: {exc})") from None
    finally:
        doc.close()

    if monotonic() - started > budgets.document_timeout_seconds:
        raise PdfRenderTimeout(
            f"document render took longer than {budgets.document_timeout_seconds}s"
        )

    return RenderedDocument(
        source_digest=source_digest,
        render_params_digest=params.digest(),
        render_params=params,
        pages=tuple(pages),
        total_raw_bytes=total_raw,
    )
