"""Planning for the M3-b1 **single-PDF** upload mode (scope decision D7).

Everything in this module runs **before** ``IngestionService.ingest()`` is called, so any
refusal raised here leaves zero rows and zero files behind: no ``scan_batch`` row, nothing
under the storage root, nothing in a session. That is the whole reason this module exists
as a separate step rather than living inside the route.

It speaks **HTTP errors** (``ApiError``) because it is the HTTP/API composition layer: this
is the one place that knows both "these are the bytes the client uploaded" and "this is the
refusal the client must see". The pieces below it stay ignorant of HTTP:

* ``pdf_renderer`` raises its own taxonomy and never knows what a status code is;
* ``synthetic_pdfs`` owns the registry of what may enter at all;
* ``ingestion_service`` owns rows, files and transactions.

Ordering decisions worth writing down
-------------------------------------

* **The registry gate precedes rendering.** A syntactically tiny PDF can render into an
  enormous bitmap (that is exactly what an output-side budget defends against), so nothing
  that is not registered here is ever handed to PDFium. Budget enforcement is the second
  line, not the first.
* **Both identity digests are computed here, server-side**, and are re-checked before they
  are put into an ``IngestionRequest``. If an untrusted digest were allowed to reach the
  request constructor, its ``ValueError`` would escape as a bare ``500 INTERNAL_ERROR``
  carrying no information at all.
* **Rendering is all-or-nothing** (``pdf_renderer`` renders every page in memory before it
  returns), so there is no "partial set of pages" to fall back on — hence refusal rather
  than degradation for every render failure below.
"""

from __future__ import annotations

from dataclasses import dataclass

from config.settings import Settings
from src.api.errors import ApiError
from src.application.ingest_identity import is_trusted_digest
from src.application.ingestion_service import PageInput
from src.infrastructure.ocr.bound_bytes_provider import MAX_INPUT_BYTES as VISION_MAX_INPUT_BYTES
from src.infrastructure.ocr.page_preprocess import preprocess_page
from src.infrastructure.pdf.pdf_renderer import (
    PdfBudgetExceeded,
    PdfEncryptedError,
    PdfMalformedError,
    PdfPageLimitExceeded,
    PdfRenderError,
    PdfRenderTimeout,
    RenderBudgets,
    RenderedDocument,
    render_document,
)
from src.infrastructure.pdf.render_params import RenderParams
from src.infrastructure.pdf.synthetic_pdfs import digest_of, lookup_by_digest

# The extension the *uploaded source* is stored under, and the one every rendered page
# carries onward. They are different things and must never be conflated: the pipeline
# ingests PNG pages, while the stored source stays exactly what the client uploaded.
PDF_SOURCE_EXTENSION = "pdf"
PDF_PAGE_EXTENSION = "png"


@dataclass(frozen=True, slots=True)
class PdfUploadPlan:
    """Everything the PDF mode needs, decided before anything is persisted.

    ``source_bytes`` are the untouched upload (they go to ``write_source`` **after** the
    control row exists, because ``batch_id`` is minted inside ``prepare()``); ``pages`` are
    what the pipeline ingests; the two digests are the batch's provenance and identity.
    """

    file_name: str
    source_bytes: bytes
    source_digest: str
    render_params_digest: str
    pages: tuple[PageInput, ...]
    synthetic: bool = True


def _declared_extension(file_name: str) -> str:
    """Lower-cased suffix of an uploaded file name ("" when it carries none).

    Deliberately duplicated instead of imported from ``src.api.uploads``: that module
    imports this one, so importing a helper back would be a circular import, and promoting
    three lines into a shared module would be worse than repeating them.
    """
    if "." not in file_name:
        return ""
    return file_name.rsplit(".", 1)[-1].lower()


def _render(
    source_bytes: bytes, params: RenderParams, budgets: RenderBudgets, *, max_pages: int
) -> RenderedDocument:
    """Render under the configured budgets, mapping every renderer refusal onto HTTP.

    The ``except`` order below matters: each subclass is caught before the base class, and
    the base class clause is the last one.
    """
    try:
        return render_document(source_bytes, params, budgets)
    except PdfMalformedError as exc:
        # §5.4 all-or-nothing: there is no partial set to accept, so the unit refuses
        # instead of rendering "the pages that happened to parse".
        raise ApiError(
            415,
            "PDF_MALFORMED",
            "PDF 结构损坏，无法解析",
            hint="本单元不会渲染部分页：请修复该 PDF 后重新上传",
        ) from exc
    except PdfEncryptedError as exc:
        raise ApiError(
            415,
            "PDF_ENCRYPTED",
            "PDF 已加密或使用了不支持的安全方案",
            hint="本单元从不尝试解密任何 PDF，也无法接受密码",
        ) from exc
    except PdfPageLimitExceeded as exc:
        raise ApiError(
            413,
            "PAGE_COUNT_EXCEEDED",
            "PDF 页数超过上限",
            hint=f"单批最多 {max_pages} 页，请拆分后分批上传",
        ) from exc
    except PdfBudgetExceeded as exc:
        raise ApiError(
            413,
            "PDF_RENDER_BUDGET_EXCEEDED",
            "PDF 渲染输出超过预算",
            hint="渲染输出同时受单页像素上限与整文档位图字节上限约束；请降低分辨率或减少页数",
        ) from exc
    except PdfRenderTimeout as exc:
        # WORDING CONSTRAINT (hard, review note round 4): the two timeouts are an
        # *observed deadline*, not a cancellation — a render already running inside PDFium
        # cannot be interrupted from Python. So this answer must say "the render exceeded
        # the configured budget and the request was rejected" and must NOT claim that the
        # render was stopped, terminated or rolled back. Real isolation would need a
        # subprocess worker, which is out of scope for this unit.
        raise ApiError(
            413,
            "PDF_RENDER_TIMEOUT",
            "PDF 渲染超过配置的时间预算，该请求已被拒绝",
            hint=(
                "渲染耗时超过配置的时间预算后，本次上传被拒绝；"
                "本单元不能叫停 PDFium 内部已经在进行的渲染，只能拒绝该请求。"
                "请改用页数更少或结构更简单的 PDF"
            ),
        ) from exc
    except PdfRenderError as exc:
        # Unreachable by construction today: every concrete subclass is handled above and
        # ``pdf_renderer`` raises nothing else from its own taxonomy. Kept so that adding a
        # new subclass cannot turn into an unhandled-exception 500 with no code attached.
        raise ApiError(
            500,
            "PDF_RENDER_FAILED",
            "PDF 渲染失败",
            hint="渲染器报告了一个未分类的失败，请查看服务端日志",
        ) from exc


def plan_pdf_upload(
    decoded: list[tuple[str, bytes]],
    settings: Settings,
    *,
    allow_real_pdf: bool = False,
    provider_label: str = "pdf",
    pad_for_vision: bool = False,
) -> PdfUploadPlan:
    """Turn one uploaded PDF into the pages the pipeline will ingest.

    ``source_digest`` is **always** computed here from the uploaded bytes; there is no code
    path in which a client-declared digest is read (review note N2). A refusal raised here
    happens before any transaction opens, so it leaves zero rows and zero files.
    """
    # 1. Exactly one item. This single rule covers two cases at once — several PDFs, and a
    #    PDF mixed with image pages — because the mode is chosen from the *bytes* and one
    #    bundle must therefore be one thing or the other.
    if len(decoded) != 1:
        raise ApiError(
            415,
            "UNSUPPORTED_INPUT",
            "PDF 模式只接受单个 PDF 文件",
            detail="pdf_single_item_only",
            hint="一次请求只能上传一份 PDF，且不能与图片页混传",
        )
    file_name, source_bytes = decoded[0]

    # 2. The declared extension must agree with the mode. Purely declarative metadata — it
    #    is never trusted to describe content, only required not to contradict it.
    if _declared_extension(file_name) != PDF_SOURCE_EXTENSION:
        raise ApiError(
            415,
            "UNSUPPORTED_INPUT",
            f"PDF 模式只接受 .pdf 文件：{file_name}",
            hint=f"请把 file_name 的后缀声明为 .{PDF_SOURCE_EXTENSION} 后重新上传",
        )

    # 3. Server-computed identity of the source (never read from the payload).
    source_digest = digest_of(source_bytes)

    # 4. Registry gate — for mock mode an unregistered PDF is always refused before
    #    rendering. Real offline OCR providers (vision/paddle) may opt in with
    #    ``allow_real_pdf=True`` while keeping all PDFium render budgets active.
    registered = lookup_by_digest(source_digest)
    is_synthetic = registered is not None
    if registered is None and not allow_real_pdf:
        raise ApiError(
            415,
            "SYNTHETIC_FIXTURE_REQUIRED",
            f"本单元只接受已注册的合成 PDF：{file_name} 未登记",
            hint="请使用已注册的合成 PDF",
        )

    # 5. Settings -> renderer types. Both are deliberately not wired to ``Settings`` inside
    #    the renderer module, so this composition layer copies the approved values across.
    params = RenderParams(dpi=settings.pdf_render_dpi)
    budgets = RenderBudgets(
        max_pages=settings.ingestion_max_pages,
        max_page_pixels=settings.pdf_max_page_pixels,
        max_document_bitmap_bytes=settings.pdf_max_document_bitmap_bytes,
        page_timeout_seconds=settings.pdf_page_render_timeout_seconds,
        document_timeout_seconds=settings.pdf_document_render_timeout_seconds,
    )

    # 6. Render under those budgets, mapping every refusal onto HTTP.
    document = _render(source_bytes, params, budgets, max_pages=settings.ingestion_max_pages)

    # 7. Defensive identity check. Both digests are produced by the renderer, so they are
    #    server-shaped by construction — checking anyway is what closes the hole where a
    #    non-conforming digest would reach ``IngestionRequest.__post_init__`` and surface
    #    as a bare ``ValueError`` -> 500 ``INTERNAL_ERROR`` with no information attached.
    trusted = (
        is_trusted_digest(document.source_digest)
        and is_trusted_digest(document.render_params_digest)
        and document.source_digest == source_digest
    )
    if not trusted:
        raise ApiError(
            500,
            "PDF_IDENTITY_UNTRUSTED",
            "PDF 摄入身份不可信，无法继续",
            hint="身份摘要只能由服务端计算；出现此错误请查看服务端日志",
        )

    # 8. Rendered pages -> pipeline input. ``dpi`` is carried across rather than left at
    #    ``None``: it is what gets persisted to ``scan_page.dpi`` and what any downstream
    #    "may this page skip preprocess?" decision reads (``DEFAULT_SKIP_DPI`` is 300 and
    #    the default render DPI is 150, so a PDF batch is *not* pre-preprocessed). It does
    #    not change today's outcome — the route never puts ``preprocess`` into
    #    ``skip_request`` — but ``None`` would describe the page wrongly and would quietly
    #    disable that answer for whoever asks for it later.
    pages_list: list[PageInput] = []
    for page in document.pages:
        png_bytes = page.png_bytes
        width = page.width
        height = page.height
        if not is_synthetic and pad_for_vision:
            prep = preprocess_page(png_bytes, rotation_deg=0, pad_ratio=0.10)
            png_bytes = prep.png_bytes
            width = prep.proc_width
            height = prep.proc_height
        if not is_synthetic and len(png_bytes) > VISION_MAX_INPUT_BYTES:
            raise ApiError(
                413,
                "FILE_TOO_LARGE",
                f"PDF 第 {page.page_no} 页渲染后超过离线 OCR 上限：{file_name}",
                hint=f"单页不得超过 {VISION_MAX_INPUT_BYTES} 字节，请降低 PDF_RENDER_DPI",
            )
        image_ref = (
            f"{registered.key}-PAGE-{page.page_no}"
            if registered is not None
            else f"{provider_label}-pdf-{source_digest[:12]}-p{page.page_no}"
        )
        pages_list.append(
            PageInput(
                page_no=page.page_no,
                data=png_bytes,
                extension=PDF_PAGE_EXTENSION,
                image_ref=image_ref,
                width=width,
                height=height,
                dpi=page.dpi,
            )
        )
    return PdfUploadPlan(
        file_name=file_name,
        source_bytes=source_bytes,
        source_digest=document.source_digest,
        render_params_digest=document.render_params_digest,
        pages=tuple(pages_list),
        synthetic=is_synthetic,
    )
