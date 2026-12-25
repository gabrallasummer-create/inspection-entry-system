"""Authenticated, isolated, single-image manual draft endpoints."""

from fastapi import APIRouter, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.deps import current_principal, get_resources
from src.api.errors import ApiError
from src.application.manual_review_candidate import ManualReviewCandidateService
from src.application.manual_scan_service import ManualScanError, ManualScanService
from src.infrastructure.ocr.manual_png import MAX_BYTES

router = APIRouter(prefix="/api/v1/manual-scans")


class ManualScanNoStore:
    """Apply no-store to all draft responses, including guard and error refusals."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (
            path == "/api/v1/manual-scans" or path.startswith("/api/v1/manual-scans/")
        ):
            await self.app(scope, receive, send)
            return

        async def no_store_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, no_store_send)


def _service(request: Request) -> ManualScanService:
    resources = get_resources(request)
    return ManualScanService(resources.engine, resources.session_factory)


def _error(exc: ManualScanError) -> ApiError:
    return ApiError(exc.status, exc.code, "人工扫描草稿请求未生效，请检查输入及本机私有存储")


@router.post("")
async def create_manual_scan(request: Request, response: Response) -> dict[str, object]:
    actor = current_principal(request).user_id
    if request.headers.get("content-type", "").lower() != "image/png":
        raise ApiError(415, "MANUAL_IMAGE_TYPE", "仅接受单张 PNG 图片")
    keys = request.headers.getlist("idempotency-key")
    if len(keys) != 1:
        raise ApiError(400, "MANUAL_KEY_INVALID", "需要唯一的幂等键")
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > MAX_BYTES:
            raise ApiError(413, "MANUAL_IMAGE_TOO_LARGE", "图片超过大小上限")
        data.extend(part)
    try:
        response.headers["Cache-Control"] = "no-store"
        return await run_in_threadpool(
            _service(request).create,
            actor=actor,
            trace_id=getattr(request.state, "trace_id", ""),
            key=keys[0],
            data=bytes(data),
        )
    except ManualScanError as exc:
        raise _error(exc) from None


@router.get("/{draft_id}")
def read_manual_scan(draft_id: str, request: Request, response: Response) -> dict[str, object]:
    try:
        view, _ = _service(request).read(
            draft_id=draft_id, actor=current_principal(request).user_id
        )
        return view
    except ManualScanError as exc:
        raise _error(exc) from None


@router.get("/{draft_id}/image")
def read_manual_scan_image(draft_id: str, request: Request) -> Response:
    try:
        _, data = _service(request).read(
            draft_id=draft_id, actor=current_principal(request).user_id
        )
    except ManualScanError as exc:
        raise _error(exc) from None
    return Response(
        data,
        media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/{draft_id}/fields")
def list_manual_scan_fields(draft_id: str, request: Request) -> dict[str, object]:
    try:
        return _service(request).fields(draft_id=draft_id, actor=current_principal(request).user_id)
    except ManualScanError as exc:
        raise _error(exc) from None


def _unique_json(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> object:
    raise ValueError("invalid numeric constant")


async def _write_manual_field(
    draft_id: str, request: Request, field_id: str | None
) -> dict[str, object]:
    import json

    if request.headers.get("content-type", "").lower() != "application/json":
        raise ApiError(415, "MANUAL_FIELD_TYPE", "人工字段需要 JSON")
    keys = request.headers.getlist("idempotency-key")
    if len(keys) != 1:
        raise ApiError(400, "MANUAL_KEY_INVALID", "需要唯一的幂等键")
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > 4096:
            raise ApiError(413, "MANUAL_FIELD_TOO_LARGE", "人工字段数据过大")
        data.extend(part)
    try:
        body = json.loads(data, object_pairs_hook=_unique_json, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ApiError(400, "MANUAL_FIELD_INVALID", "人工字段数据无效") from None
    if type(body) is not dict or set(body) != {
        "expected_revision",
        "name",
        "value",
        "unit",
        "bbox",
    }:
        raise ApiError(400, "MANUAL_FIELD_INVALID", "人工字段数据无效")
    try:
        return await run_in_threadpool(
            _service(request).write_field,
            draft_id=draft_id,
            actor=current_principal(request).user_id,
            trace_id=getattr(request.state, "trace_id", ""),
            key=keys[0],
            expected_revision=body["expected_revision"],
            field_id=field_id,
            payload={k: body[k] for k in ("name", "value", "unit", "bbox")},
        )
    except ManualScanError as exc:
        raise _error(exc) from None


@router.post("/{draft_id}/fields")
async def create_manual_scan_field(draft_id: str, request: Request) -> dict[str, object]:
    return await _write_manual_field(draft_id, request, None)


@router.put("/{draft_id}/fields/{field_id}")
async def edit_manual_scan_field(
    draft_id: str, field_id: str, request: Request
) -> dict[str, object]:
    return await _write_manual_field(draft_id, request, field_id)


@router.post("/{draft_id}/review-candidate")
async def manual_review_candidate(draft_id: str, request: Request) -> dict[str, object]:
    """Read-only candidate; the caller explicitly supplies every identity and mapping."""
    import json

    if request.headers.get("content-type", "").lower() != "application/json":
        raise ApiError(415, "MANUAL_CANDIDATE_TYPE", "复核候选需要 JSON")
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > 16384:
            raise ApiError(413, "MANUAL_CANDIDATE_TOO_LARGE", "复核候选数据过大")
        data.extend(part)
    try:
        body = json.loads(data, object_pairs_hook=_unique_json, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ApiError(400, "MANUAL_CANDIDATE_INVALID", "复核候选数据无效") from None
    required = {
        "expected_revision",
        "model_id",
        "target_sheet",
        "detection_date",
        "production_date",
        "batch_no",
        "package_no",
        "single_package_confirmed",
        "field_columns",
    }
    if type(body) is not dict or set(body) != required:
        raise ApiError(400, "MANUAL_CANDIDATE_INVALID", "复核候选数据无效")
    try:
        return await run_in_threadpool(
            ManualReviewCandidateService(_service(request)).preview,
            draft_id=draft_id,
            actor=current_principal(request).user_id,
            expected_revision=body["expected_revision"],
            model_id=body["model_id"],
            target_sheet=body["target_sheet"],
            detection_date=body["detection_date"],
            production_date=body["production_date"],
            batch_no=body["batch_no"],
            package_no=body["package_no"],
            single_package_confirmed=body["single_package_confirmed"],
            field_columns=body["field_columns"],
        )
    except ManualScanError as exc:
        raise _error(exc) from None


@router.get("/{draft_id}/review-catalog")
def manual_review_catalog(draft_id: str, request: Request) -> dict[str, object]:
    """Choices belong to the authenticated owner's verified draft revision."""
    try:
        return ManualReviewCandidateService(_service(request)).catalog(
            draft_id=draft_id, actor=current_principal(request).user_id
        )
    except ManualScanError as exc:
        raise _error(exc) from None


@router.post("/{draft_id}/review-confirmations")
async def confirm_manual_review(draft_id: str, request: Request) -> dict[str, object]:
    """Record a person's explicit acknowledgement of the exact current candidate."""
    import json

    from src.application.manual_review_confirmation import ManualReviewConfirmationService

    if request.headers.get("content-type", "").lower() != "application/json":
        raise ApiError(415, "MANUAL_CONFIRMATION_TYPE", "人工确认需要 JSON")
    keys = request.headers.getlist("idempotency-key")
    if len(keys) != 1:
        raise ApiError(400, "MANUAL_KEY_INVALID", "需要唯一的幂等键")
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > 16384:
            raise ApiError(413, "MANUAL_CONFIRMATION_TOO_LARGE", "人工确认数据过大")
        data.extend(part)
    try:
        body = json.loads(data, object_pairs_hook=_unique_json, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ApiError(400, "MANUAL_CONFIRMATION_INVALID", "人工确认数据无效") from None
    fields = {
        "expected_revision",
        "model_id",
        "target_sheet",
        "detection_date",
        "production_date",
        "batch_no",
        "package_no",
        "single_package_confirmed",
        "field_columns",
    }
    if (
        type(body) is not dict
        or set(body) != {"candidate", "candidate_digest", "confirmed"}
        or type(body["candidate"]) is not dict
        or set(body["candidate"]) != fields
    ):
        raise ApiError(400, "MANUAL_CONFIRMATION_INVALID", "人工确认数据无效")
    try:
        return await run_in_threadpool(
            ManualReviewConfirmationService(_service(request)).confirm,
            draft_id=draft_id,
            actor=current_principal(request).user_id,
            trace_id=getattr(request.state, "trace_id", ""),
            key=keys[0],
            expected_digest=body["candidate_digest"],
            confirmed=body["confirmed"],
            candidate_request=body["candidate"],
        )
    except ManualScanError as exc:
        raise _error(exc) from None


@router.get("/{draft_id}/review-confirmations/{confirmation_id}")
def read_manual_review_confirmation(
    draft_id: str, confirmation_id: str, request: Request
) -> dict[str, object]:
    from src.application.manual_review_confirmation import ManualReviewConfirmationService

    try:
        return ManualReviewConfirmationService(_service(request)).read(
            draft_id=draft_id,
            confirmation_id=confirmation_id,
            actor=current_principal(request).user_id,
        )
    except ManualScanError as exc:
        raise _error(exc) from None


@router.get("/{draft_id}/review-confirmations/{confirmation_id}/wps-preview")
def read_manual_wps_preview(
    draft_id: str, confirmation_id: str, request: Request
) -> dict[str, object]:
    """Show an owned, current confirmation as a read-only WPS row preview."""
    from src.application.manual_wps_preview import ManualWpsPreviewService

    try:
        return ManualWpsPreviewService(_service(request)).preview(
            draft_id=draft_id,
            confirmation_id=confirmation_id,
            actor=current_principal(request).user_id,
        )
    except ManualScanError as exc:
        raise _error(exc) from None
