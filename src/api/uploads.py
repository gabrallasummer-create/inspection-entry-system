"""Upload entry for the registered synthetic demo (scope §4 / §5.1 / §5.9 / §7).

Order of operations matters and is deliberate:

1. read the raw request stream **with a cumulative limit** (never trusting
   ``Content-Length``, never reading without bound);
2. decode base64 strictly and accumulate the **decoded** bytes under the bundle ceiling;
3. **choose the input mode from the bytes** — a bundle that carries PDF magic bytes is a
   single-PDF upload (if the capability is enabled) and anything else is an image bundle;
   then run that mode's **synthetic-fixture precheck** — an unregistered page/document is
   refused *before* ``IngestionService.ingest()`` is ever called, so no row and no file is
   written;
4. hand the frozen service the request and map its ``IngestionOutcome`` onto HTTP.

The service is the only writer; nothing here re-implements duplicate detection, the date
guard, transactions or ownership.
"""

import base64
import binascii
import json
import struct
from datetime import date
from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from src.api.deps import (
    current_principal,
    get_ingestion_service,
    get_query_service,
    get_resources,
    get_storage,
)
from src.api.errors import ApiError
from src.api.pdf_upload import PDF_SOURCE_EXTENSION, PdfUploadPlan, plan_pdf_upload
from src.application.evidence_query_service import EvidenceQueryService
from src.application.ingestion_service import (
    IngestionOutcome,
    IngestionRequest,
    IngestionService,
    PageInput,
)
from src.infrastructure.ocr.bound_bytes_provider import MAX_INPUT_BYTES as VISION_MAX_INPUT_BYTES
from src.infrastructure.ocr.page_bundle import ALLOWED_EXTENSIONS, PDF_MAGIC
from src.infrastructure.ocr.synthetic_pages import SyntheticPage, lookup_by_digest
from src.infrastructure.storage.local_storage import StorageError

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_VISION_ALLOWED_EXTENSIONS = frozenset({"png"})
_MAX_VISION_IMAGE_DIM = 20_000
_MAX_VISION_IMAGE_PIXELS = 20_000_000

router = APIRouter(prefix="/api/v1")

# Single numeric ceiling for the raw request stream (base64 overhead ≈ 4/3 plus slack).
RAW_BODY_LIMIT = 68_000_000
# Whole-bundle decoded byte ceiling (scope §4.2) — NOT a per-page limit.
DECODED_BUNDLE_LIMIT = 50_000_000
MAX_FILE_NAME_LENGTH = 255

DEMO_UPLOADED_BY = "local-demo"
DEMO_DATE_SOURCE = "manual"

_ALLOWED_TOP_KEYS = frozenset({"detection_date", "pages"})
_ALLOWED_PAGE_KEYS = frozenset({"file_name", "data_base64"})


class PageAccepted(BaseModel):
    page_no: int
    width: int
    height: int
    field_count: int = 0
    review_field_count: int = 0


class DifferenceOut(BaseModel):
    field_name: str
    retained: str
    requested: str


class UploadResponse(BaseModel):
    batch_id: str | None = None
    batch_trace_id: str | None = None
    request_trace_id: str = ""
    status: str | None = None
    reused: bool = False
    conflict: bool = False
    conflict_reason: str | None = None
    existing_batch_id: str | None = None
    existing_detection_date: date | None = None
    requested_detection_date: date | None = None
    failed_stage: str | None = None
    failure_reason: str | None = None
    differences: list[DifferenceOut] = []
    pages: list[PageAccepted] = []
    synthetic: bool = True


async def _read_limited_body(request: Request, limit: int) -> bytes:
    """Read the body chunk by chunk, refusing as soon as the running total exceeds limit."""
    total = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise ApiError(
                413,
                "REQUEST_BODY_TOO_LARGE",
                "请求体过大",
                hint=f"原始请求体不得超过 {limit} 字节，请减少页数或压缩后再上传",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _decode_pages(payload: object, max_pages: int) -> tuple[str, list[tuple[str, str]]]:
    """Validate the JSON payload and return ``(detection_date, [(file_name, base64)])``."""
    if not isinstance(payload, dict):
        raise ApiError(400, "INVALID_PAYLOAD", "请求体必须是 JSON 对象")
    if set(payload) - _ALLOWED_TOP_KEYS:
        # Client-supplied trusted fields (identity / layout / skips) are refused, never
        # silently adopted.
        raise ApiError(
            400,
            "UNKNOWN_TRUSTED_FIELD",
            "请求含不接受的可信字段",
            hint="只允许 detection_date 与 pages；身份与布局信息由服务端决定",
        )

    raw_date = payload.get("detection_date")
    if raw_date is None or (isinstance(raw_date, str) and not raw_date.strip()):
        raise ApiError(
            400,
            "DETECTION_DATE_REQUIRED",
            "必须显式提供检测日期",
            hint="检测日期不会用今天或上传时间代替，请填写 YYYY-MM-DD",
        )
    if not isinstance(raw_date, str):
        raise ApiError(400, "DETECTION_DATE_INVALID", "检测日期格式不合法")
    try:
        parsed = date.fromisoformat(raw_date.strip())
    except ValueError as exc:
        raise ApiError(
            400, "DETECTION_DATE_INVALID", "检测日期格式不合法", hint="请使用 YYYY-MM-DD"
        ) from exc

    raw_pages = payload.get("pages")
    if not isinstance(raw_pages, list) or not raw_pages:
        raise ApiError(400, "UPLOAD_EMPTY", "没有可上传的页面", hint="请至少提供一页")
    if len(raw_pages) > max_pages:
        raise ApiError(413, "PAGE_COUNT_EXCEEDED", "页数超过上限", hint=f"单批最多 {max_pages} 页")

    decoded: list[tuple[str, str]] = []
    for item in raw_pages:
        if not isinstance(item, dict):
            raise ApiError(400, "INVALID_PAYLOAD", "页对象格式不合法")
        if set(item) - _ALLOWED_PAGE_KEYS:
            raise ApiError(
                400,
                "UNKNOWN_TRUSTED_FIELD",
                "页对象含不接受的可信字段",
                hint="只允许 file_name 与 data_base64；尺寸与布局由服务端决定",
            )
        file_name = item.get("file_name")
        if not isinstance(file_name, str) or not file_name:
            raise ApiError(400, "INVALID_PAYLOAD", "页缺少 file_name")
        if len(file_name) > MAX_FILE_NAME_LENGTH:
            raise ApiError(
                400,
                "METADATA_TOO_LARGE",
                "文件名过长",
                hint=f"file_name 不得超过 {MAX_FILE_NAME_LENGTH} 个字符",
            )
        data_base64 = item.get("data_base64")
        if not isinstance(data_base64, str):
            raise ApiError(400, "INVALID_BASE64", "页数据必须是 base64 字符串")
        decoded.append((file_name, data_base64))
    return parsed.isoformat(), decoded


def _declared_extension(file_name: str) -> str:
    """Lower-cased suffix of the uploaded file name ("" when it carries none)."""
    if "." not in file_name:
        return ""
    return file_name.rsplit(".", 1)[-1].lower()


def _decode_entries(entries: list[tuple[str, str]]) -> list[tuple[str, bytes]]:
    """Strictly base64-decode every entry under one cumulative decoded ceiling (§4.2).

    The ceiling counts bytes **summed over the whole bundle**, so N pages that are each
    below the limit still trip together once their sum passes it. Decoding everything
    before any content check is what lets the route decide its mode from all the bytes it
    received rather than from the first page that happened to look interesting.

    Consequence worth stating plainly: for a **mixed malformed** bundle the decode failures
    now win over the content refusals, because every entry is decoded before any entry is
    prechecked. A bundle whose second page is not base64 used to be refused at the *first*
    page's content check (say ``pdf_pagination``); it is now refused ``INVALID_BASE64``.
    Both refusals are correct and neither writes anything; only which one is reported for
    a bundle that is broken in two independent ways changed.
    """
    total = 0
    decoded: list[tuple[str, bytes]] = []
    for file_name, data_base64 in entries:
        try:
            data = base64.b64decode(data_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ApiError(
                400, "INVALID_BASE64", "页数据不是合法 base64", hint="请重新选择文件后上传"
            ) from exc
        if not data:
            raise ApiError(
                400, "EMPTY_PAGE", f"页面为空：{file_name}", hint="空页不会被接受，请移除该页"
            )
        total += len(data)
        if total > DECODED_BUNDLE_LIMIT:
            raise ApiError(
                413,
                "FILE_TOO_LARGE",
                "整束解码后字节数超过上限",
                hint=f"整束不得超过 {DECODED_BUNDLE_LIMIT} 字节",
            )
        decoded.append((file_name, data))
    return decoded


def _image_pages(decoded: list[tuple[str, bytes]]) -> list[tuple[str, bytes, SyntheticPage]]:
    """Precheck every page of an *image* bundle against the fixture registry (§4.3).

    The order inside the loop is deliberate and unchanged by PDF mode: the two
    *content-shape* refusals (PDF magic, extension whitelist) come **before** the registry
    lookup, because they hold no matter whether the bytes happen to be registered — a real
    PDF is unsupported even if someone registered its digest. The registry lookup then runs
    **before** ``ingest()`` so the mock fallback output can never be produced.
    """
    pages: list[tuple[str, bytes, SyntheticPage]] = []
    for file_name, data in decoded:
        # DEFENCE IN DEPTH — unreachable through this entry point by construction:
        # ``upload()`` routes any bundle carrying PDF magic into the PDF planner (or
        # refuses it outright when the capability is off), so no PDF bytes can arrive here.
        # It is kept rather than deleted on purpose: this function is the single place that
        # decides "these bytes are an image page", and dropping the guard would make that
        # decision depend on every future caller having routed correctly.
        if data.startswith(PDF_MAGIC):
            raise ApiError(
                415,
                "UNSUPPORTED_INPUT",
                "暂不支持 PDF",
                detail="pdf_pagination",
                hint="PDF 分页未实现，请改用已注册的合成 PNG 页",
            )
        extension = _declared_extension(file_name)
        if extension not in ALLOWED_EXTENSIONS:
            allowed = "/".join(ALLOWED_EXTENSIONS)
            raise ApiError(
                415,
                "UNSUPPORTED_INPUT",
                f"不支持的文件类型：{file_name}",
                hint=f"只允许 {allowed}；当前只提供已注册的合成 PNG 演示页",
            )
        registered = lookup_by_digest(sha256(data).hexdigest())
        if registered is None:
            # Refuse BEFORE ingest: zero rows, zero files, and the mock fallback output
            # (a fixed "0.00 mm" with a fabricated box) can never be produced.
            raise ApiError(
                415,
                "SYNTHETIC_FIXTURE_REQUIRED",
                f"本单元只接受已注册的合成演示页：{file_name} 未登记",
                hint="请使用『加载合成演示页』按钮获取注册页",
            )
        if registered.extension != extension:
            raise ApiError(
                415,
                "UNSUPPORTED_INPUT",
                f"文件类型与已注册页不一致：{file_name}",
                hint=f"该页已登记为 {registered.extension}，请勿改用其他扩展名上传",
            )
        pages.append((file_name, data, registered))
    return pages


def _probe_image_dimensions(data: bytes, extension: str) -> tuple[int, int]:
    """Parse PNG pixel dimensions using stdlib only; reject malformed images."""
    if extension != "png":
        raise ApiError(415, "UNSUPPORTED_INPUT", f"Vision OCR 暂不支持该图片格式：{extension}")
    if len(data) < 24 or data[:8] != _PNG_SIGNATURE or data[12:16] != b"IHDR":
        raise ApiError(415, "UNSUPPORTED_INPUT", "PNG 文件头无效或与扩展名不符")
    width, height = struct.unpack_from(">II", data, 16)
    if (
        width <= 0
        or height <= 0
        or width > _MAX_VISION_IMAGE_DIM
        or height > _MAX_VISION_IMAGE_DIM
        or width * height > _MAX_VISION_IMAGE_PIXELS
    ):
        raise ApiError(415, "UNSUPPORTED_INPUT", "图像尺寸超出 Vision OCR 允许范围")
    return width, height


def _vision_image_pages(
    decoded: list[tuple[str, bytes]], *, provider_label: str = "vision"
) -> tuple[tuple[PageInput, ...], bool]:
    """Accept registered synthetic pages or bounded real PNG images for offline OCR."""
    page_inputs: list[PageInput] = []
    all_synthetic = True
    for index, (file_name, data) in enumerate(decoded):
        if data.startswith(PDF_MAGIC):
            raise ApiError(
                415,
                "UNSUPPORTED_INPUT",
                "暂不支持 PDF",
                detail="pdf_pagination",
                hint="PDF 摄入未启用，请上传 PNG 图片",
            )
        extension = _declared_extension(file_name)
        if extension not in _VISION_ALLOWED_EXTENSIONS:
            raise ApiError(
                415,
                "UNSUPPORTED_INPUT",
                f"离线 OCR 仅支持 png：{file_name}",
            )
        digest = sha256(data).hexdigest()
        registered = lookup_by_digest(digest)
        if registered is not None and registered.extension == extension:
            page_inputs.append(
                PageInput(
                    page_no=index + 1,
                    data=data,
                    extension=registered.extension,
                    image_ref=registered.key,
                    width=registered.width,
                    height=registered.height,
                )
            )
            continue
        if len(data) > VISION_MAX_INPUT_BYTES:
            raise ApiError(
                413,
                "FILE_TOO_LARGE",
                f"单页字节数超过离线 OCR 上限：{file_name}",
                hint=f"单页不得超过 {VISION_MAX_INPUT_BYTES} 字节",
            )
        width, height = _probe_image_dimensions(data, extension)
        all_synthetic = False
        page_inputs.append(
            PageInput(
                page_no=index + 1,
                data=data,
                extension=extension,
                image_ref=f"{provider_label}-{digest[:16]}",
                width=width,
                height=height,
            )
        )
    return tuple(page_inputs), all_synthetic


def _outcome_error(outcome: IngestionOutcome) -> ApiError:
    """Map an ``IngestionOutcome`` with no batch/status onto the input refusal codes."""
    reason = outcome.failure_reason or ""
    if reason in {"unsupported_input", "bad_extension"}:
        return ApiError(
            415, "UNSUPPORTED_INPUT", "输入类型不受支持", hint="请使用已注册的合成 PNG 演示页"
        )
    if reason == "file_too_large":
        return ApiError(413, "FILE_TOO_LARGE", "整束字节数超过上限")
    if reason == "page_count_exceeded":
        return ApiError(413, "PAGE_COUNT_EXCEEDED", "页数超过上限")
    if reason in {"duplicate_page_no", "page_no_not_contiguous", "bad_page_no"}:
        return ApiError(400, "INVALID_PAGE_NUMBERING", "页号不合法")
    if reason == "empty_bundle":
        return ApiError(400, "UPLOAD_EMPTY", "没有可上传的页面")
    if reason == "detection_date_required":
        return ApiError(400, "DETECTION_DATE_REQUIRED", "必须显式提供检测日期")
    return ApiError(400, "UPLOAD_REJECTED", "上传被拒绝", detail=reason or None)


def _page_summaries(
    query: EvidenceQueryService, batch_id: str, page_inputs: tuple[PageInput, ...]
) -> list[PageAccepted]:
    counts: dict[int, tuple[int, int]] = {}
    if batch_id:
        for view in query.list_pages(batch_id):
            counts[view.page_no] = (view.field_count, view.review_field_count)
    return [
        PageAccepted(
            page_no=item.page_no,
            width=item.width,
            height=item.height,
            field_count=counts.get(item.page_no, (0, 0))[0],
            review_field_count=counts.get(item.page_no, (0, 0))[1],
        )
        for item in page_inputs
    ]


@router.post("/uploads", response_model=UploadResponse, status_code=201)
async def upload(
    request: Request,
    response: Response,
    service: Annotated[IngestionService, Depends(get_ingestion_service)],
    query: Annotated[EvidenceQueryService, Depends(get_query_service)],
) -> UploadResponse:
    principal = current_principal(request)
    max_pages = int(get_resources(request).settings.ingestion_max_pages)
    raw = await _read_limited_body(request, RAW_BODY_LIMIT)
    if not raw.strip():
        raise ApiError(400, "UPLOAD_EMPTY", "没有可上传的页面")
    try:
        payload: object = json.loads(raw)
    except ValueError as exc:
        raise ApiError(400, "INVALID_PAYLOAD", "请求体不是合法 JSON") from exc

    detection_date_raw, entries = _decode_pages(payload, max_pages)
    settings = get_resources(request).settings
    decoded = _decode_entries(entries)

    # Mode decision (D7): read from the bytes, never from a client-declared flag. A bundle
    # in which ANY page carries PDF magic is a PDF upload, which — by construction — means
    # it must be exactly one item (see ``plan_pdf_upload`` step 1).
    plan: PdfUploadPlan | None = None
    is_synthetic = True
    if any(data.startswith(PDF_MAGIC) for _name, data in decoded):
        if not settings.pdf_ingest_enabled:
            # The capability is OFF until it is deliberately enabled; turning it on must
            # never bypass the registered-synthetic-fixture gate behind it.
            raise ApiError(
                415,
                "UNSUPPORTED_INPUT",
                "暂不支持 PDF",
                detail="pdf_pagination",
                hint="PDF 摄入未启用，请改用已注册的合成 PNG 演示页",
            )
        plan = plan_pdf_upload(
            decoded,
            settings,
            allow_real_pdf=settings.ocr_provider in {"vision", "paddle"},
            provider_label=settings.ocr_provider,
            pad_for_vision=settings.ocr_provider == "vision",
        )
        page_inputs = plan.pages
        is_synthetic = plan.synthetic
        # Both provenance digests have already passed ``is_trusted_digest`` inside the
        # planner, so ``IngestionRequest.__post_init__`` cannot raise here — without that
        # check a bad value would escape as a bare ValueError -> 500 INTERNAL_ERROR.
        # ``plan.file_name`` is the client's ORIGINAL PDF file name: the batch keeps the
        # name of the document that was uploaded, not the name of a rendered page.
        ingestion_request = IngestionRequest(
            pages=page_inputs,
            file_name=plan.file_name,
            uploaded_by=DEMO_UPLOADED_BY,
            owner_user_id=principal.user_id,
            detection_date=date.fromisoformat(detection_date_raw),
            detection_date_source=DEMO_DATE_SOURCE,
            slot_no=0,
            declared_layout=None,
            layout_hint=None,
            skip_request=(),
            source_digest=plan.source_digest,
            render_params_digest=plan.render_params_digest,
        )
    elif settings.ocr_provider in {"vision", "paddle"}:
        page_inputs, is_synthetic = _vision_image_pages(
            decoded, provider_label=settings.ocr_provider
        )
        ingestion_request = IngestionRequest(
            pages=page_inputs,
            file_name=decoded[0][0],
            uploaded_by=DEMO_UPLOADED_BY,
            owner_user_id=principal.user_id,
            detection_date=date.fromisoformat(detection_date_raw),
            detection_date_source=DEMO_DATE_SOURCE,
            slot_no=0,
            declared_layout=None,
            layout_hint=None,
            skip_request=(),
        )
    else:
        pages = _image_pages(decoded)
        page_inputs = tuple(
            PageInput(
                page_no=index + 1,
                data=data,
                extension=registered.extension,
                image_ref=registered.key,
                width=registered.width,
                height=registered.height,
            )
            for index, (_, data, registered) in enumerate(pages)
        )
        ingestion_request = IngestionRequest(
            pages=page_inputs,
            file_name=pages[0][0],
            uploaded_by=DEMO_UPLOADED_BY,
            owner_user_id=principal.user_id,
            detection_date=date.fromisoformat(detection_date_raw),
            detection_date_source=DEMO_DATE_SOURCE,
            slot_no=0,
            declared_layout=None,
            layout_hint=None,
            skip_request=(),
        )

    try:
        outcome = service.ingest(ingestion_request)
    except (StorageError, OSError) as exc:
        # Whatever escaped the pipeline (``_stage_preprocess`` has no try/except in the
        # frozen service) leaves the control row possibly still at "uploaded". Say so
        # instead of claiming the batch failed or that a retry would fix it.
        raise ApiError(
            500,
            "TERMINAL_STATE_UNCONFIRMED",
            "服务处理失败，该批次终态未确认、需要恢复",
            hint="请勿重复上传；本单元不提供自动恢复或重试接口",
        ) from exc

    trace_id = str(getattr(request.state, "trace_id", "") or "")

    if outcome.conflict:
        raise ApiError(
            409,
            "CONFLICT_DUPLICATE_CONTENT_CONTEXT",
            "相同内容已上传过，但检测日期不一致",
            conflict_reason=outcome.conflict_reason,
            existing_batch_id=outcome.existing_batch_id,
            existing_detection_date=outcome.existing_detection_date,
            requested_detection_date=outcome.requested_detection_date,
            hint="请确认检测日期；如需重传请改用一致的日期",
        )
    if outcome.batch_id is None and outcome.status is None:
        raise _outcome_error(outcome)
    if outcome.status is None or outcome.failure_reason == "ownership_lost":
        # Never fall through to a 201 success path.
        raise ApiError(
            500,
            "TERMINAL_STATE_UNCONFIRMED",
            "服务处理失败，该批次终态未确认、需要恢复",
            hint="请勿重复上传；本单元不提供自动恢复或重试接口",
        )

    batch_id = outcome.batch_id or ""
    if plan is not None and batch_id:
        # Ordering, stated honestly: ``write_source`` lands **after** the control row, not
        # before it — ``batch_id`` is minted inside ``prepare()``, so there is simply no
        # batch id to store under until ``ingest()`` returns. That is safe here rather than
        # merely convenient because the path is ``<batch_id>/source/<source_digest>.pdf``:
        # digest-keyed, so a second attempt necessarily names the same file, and
        # ``write_source`` treats identical bytes as a reuse instead of an error.
        #
        # It is also called **unconditionally, including on the reuse path** (no
        # ``not outcome.reused`` guard), because that guard made a failed source write
        # permanent and invisible: if ``write_source`` raises, the batch row is already
        # committed, so every later upload of the same PDF with the same params takes the
        # reuse branch and would skip the write forever — leaving a batch with no source
        # file that no invariant can detect (``verify_manifest`` reports complete and
        # lists zero issues: it only walks records already in the manifest, so a source
        # that was never written yields neither ``missing_file`` nor ``unregistered_file``).
        #
        # What the unconditional call actually costs on the reuse path, measured rather
        # than assumed: **three** SHA-256 passes over the source bytes (one in
        # ``write_source``, one in ``_write_once``, and one over the already-stored file
        # read back in the ``FileExistsError`` branch) plus one full read-back of the
        # stored source and one full manifest read + JSON parse. The cost therefore scales
        # with the size of the source PDF, up to ``DECODED_BUNDLE_LIMIT``.
        #
        # One consequence of removing the guard, stated because it is a real behaviour
        # change and not just a cost: the reuse path now *enters* the write path, so a
        # batch whose manifest has since been corrupted (for example a truncated final
        # line) turns a re-upload of the same PDF into 500 ``TERMINAL_STATE_UNCONFIRMED``
        # instead of a silent 200 — ``_append_manifest`` raises ``ManifestTruncatedError``,
        # a ``StorageError``, which is caught just below. That is fail-closed and honest:
        # the batch really is in an unrepaired state. Under the old guard the same
        # re-upload skipped the write entirely and returned 200.
        try:
            get_storage(request).write_source(batch_id, PDF_SOURCE_EXTENSION, plan.source_bytes)
        except (StorageError, OSError) as exc:
            # A terminal row whose source file never landed is an inconsistent state this
            # unit does not repair itself; say so instead of returning success.
            raise ApiError(
                500,
                "TERMINAL_STATE_UNCONFIRMED",
                "服务处理失败，该批次终态未确认、需要恢复",
                hint="请勿重复上传；本单元不提供自动恢复或重试接口",
            ) from exc

    batch = query.get_batch(batch_id)
    summaries = _page_summaries(query, batch_id, page_inputs)
    differences = [
        DifferenceOut(field_name=item.field_name, retained=item.retained, requested=item.requested)
        for item in outcome.differences
    ]
    # A reused batch and a failed batch are both reported as 200; only a fresh success
    # earns 201.
    if outcome.reused or outcome.status == "failed":
        response.status_code = 200

    return UploadResponse(
        batch_id=batch_id,
        batch_trace_id=None if batch is None else batch.trace_id,
        request_trace_id=trace_id,
        status=outcome.status,
        reused=outcome.reused,
        # On the reuse path the service returns the *existing* batch id as batch_id and
        # leaves existing_batch_id unset; surface it explicitly so the client can tell
        # which batch was reused without a second lookup.
        existing_batch_id=outcome.existing_batch_id or (batch_id if outcome.reused else None),
        failed_stage=outcome.failed_stage,
        failure_reason=outcome.failure_reason,
        differences=differences,
        pages=summaries,
        synthetic=is_synthetic,
    )
