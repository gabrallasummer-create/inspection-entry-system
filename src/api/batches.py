"""Read-only HTTP endpoints for batches: query plus original/current-derived bytes.

Scope: ``docs/reports/M3-a3-WorkBuddy实施范围.md`` §5.2–5.7 and §9.

Boundary rules enforced here:

* every read goes through :class:`EvidenceQueryService`; the endpoint layer never
  touches the ORM and never writes a business row;
* the original/derived byte endpoints accept **only** ``batch_id`` + ``page_no``. The
  relative path is looked up server-side (``scan_page.orig_path`` /
  ``scan_page.derived_path``) and handed to ``LocalStorage.read_file``; no path,
  directory or file name is ever taken from the client (§9.2);
* no response carries ``attempt_token``, ``storage_prefix`` or an absolute path. The
  only URLs exposed are opaque ``/api/v1/...`` relative URLs (§9.3);
* ``derived`` returns **only** the artifact the row currently records — history is
  neither enumerable nor addressable (§8.6).
"""

from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel

from src.api.deps import current_principal, get_query_service, get_storage, require_batch_access
from src.api.errors import ApiError
from src.application.evidence_query_service import (
    BatchView,
    DocumentView,
    EvidenceQueryService,
    FieldView,
    PageView,
    status_label,
)
from src.application.roles import Role
from src.infrastructure.ocr.page_bundle import mime_for_extension
from src.infrastructure.storage.local_storage import (
    PathEscapeError,
    StorageError,
)
from src.infrastructure.storage.s3_scan_storage import ScanStorage

router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_batch_access)])
list_router = APIRouter(prefix="/api/v1")

# Composition-root dependencies, resolved per request from ``app.state.resources``.
QueryServiceDep = Annotated[EvidenceQueryService, Depends(get_query_service)]
StorageDep = Annotated[ScanStorage, Depends(get_storage)]

# Opaque relative URL templates: the browser only ever sees these, never a path.
_ORIG_URL = "/api/v1/batches/{batch_id}/pages/{page_no}/orig"
_DERIVED_URL = "/api/v1/batches/{batch_id}/pages/{page_no}/derived"


# -- response models ----------------------------------------------------------------


class BatchDetailResponse(BaseModel):
    batch_id: str
    trace_id: str
    status: str
    status_label: str
    source: str
    uploaded_by: str
    file_name: str
    page_count: int
    byte_size: int
    detection_date: date | None
    detection_date_source: str | None
    attempt_count: int
    failed_stage: str | None
    failure_reason: str | None
    digest_protocol: str
    file_digest: str
    created_at: datetime
    updated_at: datetime


class BatchListItemResponse(BaseModel):
    batch_id: str
    status: str
    status_label: str
    detection_date: date | None
    page_count: int
    created_at: datetime
    created_by: str


class BatchListResponse(BaseModel):
    items: tuple[BatchListItemResponse, ...]


@list_router.get("/batches", response_model=BatchListResponse)
def list_batches(
    request: Request,
    response: Response,
    query: QueryServiceDep,
    limit: int = Query(default=20, ge=1, le=100),
) -> BatchListResponse:
    response.headers["Cache-Control"] = "no-store"
    # This workbench grants tenant-wide read scope to reviewer/admin/viewer roles;
    # operators remain owner-scoped. batch_owner_filter(None) excludes legacy NULLs.
    principal = current_principal(request)
    owner_user_id = principal.user_id if principal.role is Role.OPERATOR else None
    return BatchListResponse(
        items=tuple(
            BatchListItemResponse(
                batch_id=item.batch_id,
                status=item.status,
                status_label=item.status_label,
                detection_date=item.detection_date,
                page_count=item.page_count,
                created_at=item.created_at,
                created_by=item.created_by,
            )
            for item in query.list_batches(owner_user_id=owner_user_id, limit=limit)
        )
    )


class DocumentResponse(BaseModel):
    document_id: str
    slot_no: int
    file_name: str
    mime: str
    extension: str
    byte_size: int
    page_count: int
    digest: str


class BBoxResponse(BaseModel):
    """ORIG-space pixel box (§8.3); only drawn when the field is locatable."""

    x: float
    y: float
    width: float
    height: float
    clipped: bool


class ProviderBBoxResponse(BaseModel):
    """The provider's own box, for traceability only — never used for drawing."""

    x: float
    y: float
    width: float
    height: float


class PageResponse(BaseModel):
    page_id: str
    page_no: int
    width: int
    height: int
    dpi: int | None
    layout_type: str
    transform_ref: str
    page_digest: str
    byte_size: int
    has_orig: bool
    orig_url: str
    has_derived: bool
    derived_url: str | None
    field_count: int
    review_field_count: int


class FieldResponse(BaseModel):
    field_id: str
    page_no: int
    field_name: str | None
    raw_text: str
    # Decimal text: rendered as a string, never parsed into a float (§8.2).
    normalized_value: str | None
    unit: str | None
    value_qualifier: str
    value_uncertainty: str | None
    uncertainty_invalid: bool
    confidence: float
    source: str
    provider: str
    provider_version: str
    locatable: bool
    bbox: BBoxResponse | None
    bbox_space: str
    provider_bbox_raw: ProviderBBoxResponse | None
    provider_bbox_space: str
    transform_ref: str | None
    group_key: str | None
    record_no: int | None
    row_no: int | None
    col_no: int | None
    needs_review: bool
    review_reasons: tuple[str, ...]
    anomalies: tuple[str, ...]
    suggestions: tuple[str, ...]
    model_bound_id: str | None
    model_state: str | None
    model_binding_basis: str | None
    model_template_applied: bool
    model_evidence: str | None
    model_guard: str | None


# -- view -> response ---------------------------------------------------------------


def _batch_response(view: BatchView) -> BatchDetailResponse:
    return BatchDetailResponse(
        batch_id=view.batch_id,
        trace_id=view.trace_id,
        status=view.status,
        status_label=status_label(view.status),
        source=view.source,
        uploaded_by=view.uploaded_by,
        file_name=view.file_name,
        page_count=view.page_count,
        byte_size=view.byte_size,
        detection_date=view.detection_date,
        detection_date_source=view.detection_date_source,
        attempt_count=view.attempt_count,
        failed_stage=view.failed_stage,
        failure_reason=view.failure_reason,
        digest_protocol=view.digest_protocol,
        file_digest=view.file_digest,
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


def _document_response(view: DocumentView) -> DocumentResponse:
    return DocumentResponse(
        document_id=view.document_id,
        slot_no=view.slot_no,
        file_name=view.file_name,
        mime=view.mime,
        extension=view.extension,
        byte_size=view.byte_size,
        page_count=view.page_count,
        digest=view.digest,
    )


def _page_response(view: PageView, batch_id: str) -> PageResponse:
    return PageResponse(
        page_id=view.page_id,
        page_no=view.page_no,
        width=view.width,
        height=view.height,
        dpi=view.dpi,
        layout_type=view.layout_type,
        transform_ref=view.transform_ref,
        page_digest=view.page_digest,
        byte_size=view.byte_size,
        has_orig=view.has_orig,
        orig_url=_ORIG_URL.format(batch_id=batch_id, page_no=view.page_no),
        has_derived=view.has_derived,
        derived_url=(
            _DERIVED_URL.format(batch_id=batch_id, page_no=view.page_no)
            if view.has_derived
            else None
        ),
        field_count=view.field_count,
        review_field_count=view.review_field_count,
    )


def _field_response(view: FieldView) -> FieldResponse:
    return FieldResponse(
        field_id=view.field_id,
        page_no=view.page_no,
        field_name=view.field_name,
        raw_text=view.raw_text,
        normalized_value=view.normalized_value,
        unit=view.unit,
        value_qualifier=view.value_qualifier,
        value_uncertainty=view.value_uncertainty,
        uncertainty_invalid=view.uncertainty_invalid,
        confidence=view.confidence,
        source=view.source,
        provider=view.provider,
        provider_version=view.provider_version,
        locatable=view.locatable,
        bbox=None if view.bbox is None else BBoxResponse.model_validate(view.bbox),
        bbox_space=view.bbox_space,
        provider_bbox_raw=(
            None
            if view.provider_bbox_raw is None
            else ProviderBBoxResponse.model_validate(view.provider_bbox_raw)
        ),
        provider_bbox_space=view.provider_bbox_space,
        transform_ref=view.transform_ref,
        group_key=view.group_key,
        record_no=view.record_no,
        row_no=view.row_no,
        col_no=view.col_no,
        needs_review=view.needs_review,
        review_reasons=view.review_reasons,
        anomalies=view.anomalies,
        suggestions=view.suggestions,
        model_bound_id=view.model_bound_id,
        model_state=view.model_state,
        model_binding_basis=view.model_binding_basis,
        model_template_applied=view.model_template_applied,
        model_evidence=view.model_evidence,
        model_guard=view.model_guard,
    )


# -- shared guards ------------------------------------------------------------------


def _require_batch(service: EvidenceQueryService, batch_id: str) -> BatchView:
    view = service.get_batch(batch_id)
    if view is None:
        raise ApiError(404, "BATCH_NOT_FOUND", "找不到该批次", hint="请返回列表重新选择")
    return view


def _extension_of(rel_path: str) -> str:
    """Extension of a *server-recorded* relative path, used only to pick a MIME type."""
    return PurePosixPath(rel_path).suffix.lstrip(".")


def _read_stored(storage: ScanStorage, rel_path: str, code: str, message: str) -> bytes:
    """Read a recorded relative path; a missing file is fail-closed, never repaired.

    The error text never carries the path, the storage root or a raw exception
    string (§9.3).
    """
    try:
        return storage.read_file(rel_path)
    except FileNotFoundError:
        raise ApiError(404, code, message, hint="该产物已不可读，请重新上传该批次") from None
    except PathEscapeError:
        raise ApiError(400, "STORAGE_PATH_REFUSED", "存储路径非法，已拒绝访问") from None
    except (OSError, StorageError):
        raise ApiError(500, "STORAGE_IO_ERROR", "读取存储文件失败") from None


# -- endpoints ----------------------------------------------------------------------


@router.get("/batches/{batch_id}", response_model=BatchDetailResponse)
def get_batch(batch_id: str, service: QueryServiceDep) -> BatchDetailResponse:
    return _batch_response(_require_batch(service, batch_id))


@router.get("/batches/{batch_id}/documents", response_model=list[DocumentResponse])
def list_documents(batch_id: str, service: QueryServiceDep) -> list[DocumentResponse]:
    _require_batch(service, batch_id)
    return [_document_response(view) for view in service.list_documents(batch_id)]


@router.get("/batches/{batch_id}/pages", response_model=list[PageResponse])
def list_pages(batch_id: str, service: QueryServiceDep) -> list[PageResponse]:
    _require_batch(service, batch_id)
    return [_page_response(view, batch_id) for view in service.list_pages(batch_id)]


@router.get("/batches/{batch_id}/pages/{page_no}/fields", response_model=list[FieldResponse])
def list_fields(batch_id: str, page_no: int, service: QueryServiceDep) -> list[FieldResponse]:
    _require_batch(service, batch_id)
    if not any(page.page_no == page_no for page in service.list_pages(batch_id)):
        raise ApiError(404, "PAGE_NOT_FOUND", "找不到该页", hint="请确认页号后重试")
    return [_field_response(view) for view in service.list_fields(batch_id, page_no)]


@router.get("/batches/{batch_id}/pages/{page_no}/orig")
def get_orig(
    batch_id: str, page_no: int, service: QueryServiceDep, storage: StorageDep
) -> Response:
    """Original page bytes. The path comes from the recorded ``scan_page.orig_path``."""
    _require_batch(service, batch_id)
    rel_path = service.get_orig_rel_path(batch_id, page_no)
    if rel_path is None:
        raise ApiError(404, "PAGE_NOT_FOUND", "找不到该页", hint="请确认页号后重试")
    data = _read_stored(storage, rel_path, "ORIG_UNAVAILABLE", "原图文件缺失")
    return Response(content=data, media_type=mime_for_extension(_extension_of(rel_path)))


@router.get("/batches/{batch_id}/pages/{page_no}/derived")
def get_derived(
    batch_id: str, page_no: int, service: QueryServiceDep, storage: StorageDep
) -> Response:
    """Derived page bytes: only the artifact this row currently records (§8.6)."""
    _require_batch(service, batch_id)
    rel_path = service.get_derived_rel_path(batch_id, page_no)
    if rel_path is None:
        raise ApiError(
            404,
            "DERIVED_UNAVAILABLE",
            "该页当前没有派生产物记录",
            hint="该页尚未产出可用的派生物，请查看原图",
        )
    data = _read_stored(storage, rel_path, "DERIVED_UNAVAILABLE", "派生产物文件缺失")
    return Response(content=data, media_type=mime_for_extension(_extension_of(rel_path)))
