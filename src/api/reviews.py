"""Authenticated, owner-bound human edits; identity and audit actor are server-side."""

from datetime import date
from typing import Annotated, Any, Literal, TypedDict

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update

from src.api.deps import (
    current_principal,
    get_judgment_query_service,
    get_resources,
    get_review_judgment,
    get_review_mock_write,
    get_review_service,
    get_review_standards,
    get_session_factory,
    require_owned_batch,
)
from src.api.errors import ApiError
from src.api.judgments import JudgmentRunRequest, JudgmentRunResponse, run_judgments
from src.application.judgment_service import JudgmentService
from src.application.review_mock_write import ReviewMockWriteService
from src.application.review_model_candidates import review_model_candidates
from src.application.review_service import ReviewError, ReviewService
from src.application.review_standards import ReviewStandardsService
from src.application.review_wps_plan import ReviewWpsPlanService
from src.application.review_wps_preview import ReviewWpsPreviewService
from src.infrastructure.db.judgment_tables import JudgmentRun

router = APIRouter(
    prefix="/api/v1/batches/{batch_id}/review", dependencies=[Depends(require_owned_batch)]
)
Service = Annotated[ReviewService, Depends(get_review_service)]
Standards = Annotated[ReviewStandardsService, Depends(get_review_standards)]


class RevisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)


class FieldEditBody(RevisionBody):
    value: str = Field(max_length=512)
    unit: str | None = Field(max_length=32)


class IdentityBody(RevisionBody):
    model_id: str = Field(min_length=1, max_length=64)
    target_sheet: str = Field(min_length=1, max_length=64)
    # JSON date strings are parsed explicitly below, while revision remains strict.
    detection_date: str = Field(min_length=10, max_length=10)
    production_date: str | None = Field(default=None, min_length=10, max_length=10)
    batch_no: str = Field(min_length=1, max_length=64)
    package_no: str = Field(min_length=1, max_length=64)
    single_package_confirmed: bool = False


class ConfirmationBody(RevisionBody):
    expected_digest: str = Field(pattern="^[0-9a-f]{64}$")
    acknowledged: bool


class ReviewJudgmentBody(RevisionBody):
    expected_digest: str = Field(pattern="^[0-9a-f]{64}$")


class WpsPreviewBody(ReviewJudgmentBody):
    field_columns: dict[str, str] = Field(default_factory=dict, max_length=100)


class WpsPlanBody(WpsPreviewBody):
    expected_previous_plan_id: int | None = Field(gt=0)
    expected_plan_digest: str = Field(pattern="^[0-9a-f]{64}$")
    acknowledged: bool


class ModelRegistrationBody(RevisionBody):
    target_sheet: str = Field(min_length=1, max_length=64)
    effective_from: str = Field(min_length=10, max_length=10)


class StandardItemBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    field_code: str = Field(min_length=1, max_length=64)
    item_name: str = Field(min_length=1, max_length=128)
    standard_kind: Literal["customer", "internal"]
    semantic: Literal["measurement", "specific_surface_area", "moisture"]
    unit: str = Field(min_length=1, max_length=32)
    lower: str | None = Field(max_length=128)
    upper: str | None = Field(max_length=128)
    lower_closed: bool
    upper_closed: bool


class StandardDraftBody(RevisionBody):
    model_id: str = Field(min_length=1, max_length=64)
    version_name: str = Field(min_length=1, max_length=64)
    effective_from: str | None = Field(min_length=10, max_length=10)
    effective_to: str | None = Field(min_length=10, max_length=10)
    items: list[StandardItemBody] = Field(min_length=1, max_length=100)


class StandardEndBody(RevisionBody):
    effective_to: str = Field(min_length=10, max_length=10)
    expected_effective_to: str | None = Field(min_length=10, max_length=10)


def _optional_date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("date")
        return parsed
    except ValueError:
        raise ApiError(422, "INVALID_STANDARD_DATE", "标准日期必须明确或保持待定") from None


class AuditIdentity(TypedDict):
    actor: str
    trace_id: str


def _who(request: Request) -> AuditIdentity:
    return {
        "actor": current_principal(request).user_id,
        "trace_id": getattr(request.state, "trace_id", ""),
    }


def _error(exc: ReviewError) -> ApiError:
    messages = {
        "STANDARD_UNIT_UNSUPPORTED": "标准含有判定工作台无法识别的单位，请核对原始标准。",
        "STANDARD_UNIT_CONFLICT": "客户与内控标准的单位维度必须一致，比表面积请使用对应单位。",
    }
    return ApiError(
        exc.status,
        exc.code,
        messages.get(exc.code, "人工复核请求未生效，请重新读取当前版本并检查输入"),
    )


@router.get("")
def read_review(batch_id: str, request: Request, service: Service) -> dict[str, Any]:
    try:
        return service.read(batch_id=batch_id, actor=current_principal(request).user_id)
    except ReviewError as exc:
        raise _error(exc) from None


@router.get("/model-candidates")
def read_model_candidates(batch_id: str, request: Request) -> dict[str, Any]:
    resources = get_resources(request)
    try:
        return review_model_candidates(
            resources.session_factory,
            resources.settings,
            batch_id,
            current_principal(request).user_id,
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/fields/{field_id}")
def edit_field(
    batch_id: str, field_id: str, body: FieldEditBody, request: Request, service: Service
) -> dict[str, Any]:
    try:
        return service.edit_field(
            batch_id=batch_id, field_id=field_id, **body.model_dump(), **_who(request)
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.get("/models")
def list_models(batch_id: str, request: Request, service: Service) -> list[dict[str, Any]]:
    try:
        return service.models(batch_id=batch_id, actor=current_principal(request).user_id)
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/models")
def register_model(
    batch_id: str, body: ModelRegistrationBody, request: Request, service: Service
) -> dict[str, Any]:
    try:
        effective = date.fromisoformat(body.effective_from)
        if effective.isoformat() != body.effective_from:
            raise ValueError("date")
    except ValueError:
        raise ApiError(
            422, "INVALID_MODEL_EFFECTIVE_DATE", "请填写型号资料的实际生效日期"
        ) from None
    try:
        return service.register_model(
            batch_id=batch_id,
            expected_revision=body.expected_revision,
            target_sheet=body.target_sheet,
            effective_from=effective,
            **_who(request),
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/identity")
def confirm_identity(
    batch_id: str, body: IdentityBody, request: Request, service: Service
) -> dict[str, Any]:
    try:
        parsed = date.fromisoformat(body.detection_date)
        if parsed.isoformat() != body.detection_date:
            raise ValueError("date")
    except ValueError:
        raise ApiError(422, "INVALID_DETECTION_DATE", "请明确填写实际检测日期") from None
    production = None
    if body.production_date is not None:
        try:
            production = date.fromisoformat(body.production_date)
            if production.isoformat() != body.production_date:
                raise ValueError("date")
        except ValueError:
            raise ApiError(422, "INVALID_PRODUCTION_DATE", "请填写实际生产日期") from None
    proposal = body.model_dump(exclude_unset=True)
    proposal["detection_date"] = parsed
    if "production_date" in proposal:
        proposal["production_date"] = production
        proposal["clear_production_date"] = production is None
    try:
        return service.set_identity(batch_id=batch_id, **proposal, **_who(request))
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/confirmations")
def confirm_data(
    batch_id: str, body: ConfirmationBody, request: Request, service: Service
) -> dict[str, Any]:
    try:
        return service.confirm_data(batch_id=batch_id, **body.model_dump(), **_who(request))
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/wps-preview")
def preview_wps(
    batch_id: str, body: WpsPreviewBody, request: Request, service: Service
) -> dict[str, Any]:
    try:
        return ReviewWpsPreviewService(service).preview(
            batch_id=batch_id, actor=current_principal(request).user_id, **body.model_dump()
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/wps-plans")
def confirm_wps_plan(
    batch_id: str, body: WpsPlanBody, request: Request, service: Service
) -> dict[str, Any]:
    try:
        return ReviewWpsPlanService(get_session_factory(request), service).confirm(
            batch_id=batch_id, **_who(request), **body.model_dump()
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.get("/wps-plans/current")
def current_wps_plan(batch_id: str, request: Request, service: Service) -> dict[str, Any] | None:
    try:
        return ReviewWpsPlanService(get_session_factory(request), service).current(
            batch_id=batch_id, actor=current_principal(request).user_id
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/judgments", response_model=JudgmentRunResponse)
def review_judgments(
    batch_id: str,
    body: ReviewJudgmentBody,
    request: Request,
    service: Service,
    judgment: Annotated[JudgmentService, Depends(get_review_judgment)],
) -> JudgmentRunResponse:
    actor = current_principal(request).user_id
    try:
        before = service.read(batch_id=batch_id, actor=actor)
    except ReviewError as exc:
        raise _error(exc) from None
    if before["revision"] != body.expected_revision or before["digest"] != body.expected_digest:
        raise ApiError(409, "REVIEW_DIGEST_CHANGED", "复核版本已变更，请重新读取")
    if not before["identity"].get("model_id") or any(
        not field["field_name"] for field in before["fields"]
    ):
        raise ApiError(409, "REVIEW_IDENTITY_INCOMPLETE", "请先确认型号及字段归属")
    result = run_judgments(
        batch_id=batch_id,
        request=JudgmentRunRequest(
            field_item_map={field["field_name"]: field["field_name"] for field in before["fields"]}
        ),
        query=get_judgment_query_service(request),
        service=judgment,
        http_request=request,
    )
    if service.read(batch_id=batch_id, actor=actor)["digest"] != before["digest"]:
        with get_session_factory(request).begin() as session:
            session.execute(
                update(JudgmentRun).where(JudgmentRun.id == result.run_id).values(is_current=False)
            )
        raise ApiError(409, "REVIEW_CHANGED_DURING_JUDGMENT", "判定期间数据已变更，本次仅保留历史")
    return result


@router.get("/standards")
def list_standards(batch_id: str, request: Request, service: Standards) -> list[dict[str, Any]]:
    try:
        return service.list_drafts(batch_id=batch_id, actor=current_principal(request).user_id)
    except ReviewError as exc:
        raise _error(exc) from None


@router.get("/standards/catalog")
def standard_catalog(batch_id: str, request: Request, service: Standards) -> list[dict[str, Any]]:
    try:
        return service.catalog(batch_id=batch_id, actor=current_principal(request).user_id)
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/standards/versions/{spec_version}/end")
def end_standard_version(
    batch_id: str, spec_version: str, body: StandardEndBody, request: Request, service: Standards
) -> dict[str, Any]:
    end = _optional_date(body.effective_to)
    assert end is not None
    try:
        return service.end_version(
            batch_id=batch_id,
            spec_version=spec_version,
            expected_revision=body.expected_revision,
            effective_to=end,
            expected_effective_to=_optional_date(body.expected_effective_to),
            **_who(request),
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/standards")
def save_standard(
    batch_id: str, body: StandardDraftBody, request: Request, service: Standards
) -> dict[str, Any]:
    try:
        return service.save(
            batch_id=batch_id,
            expected_revision=body.expected_revision,
            model_id=body.model_id,
            version_name=body.version_name,
            effective_from=_optional_date(body.effective_from),
            effective_to=_optional_date(body.effective_to),
            items=[item.model_dump() for item in body.items],
            **_who(request),
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/standards/{draft_id}/publish")
def publish_standard(
    batch_id: str, draft_id: str, body: RevisionBody, request: Request, service: Standards
) -> dict[str, Any]:
    try:
        return service.publish(
            batch_id=batch_id,
            draft_id=draft_id,
            expected_revision=body.expected_revision,
            **_who(request),
        )
    except ReviewError as exc:
        raise _error(exc) from None


_PUBLIC_MOCK_WRITE_DIAGNOSTICS = frozenset(
    {
        "RUN_POINTER_CHANGED",
        "RUN_POINTER_CHECK_FAILED_AFTER_SEND",
        "CONFIRMATION_CHANGED_AFTER_SEND",
        "CONFIRMATION_CHECK_FAILED_AFTER_SEND",
    }
)


@router.post("/mock-writes")
def write_review_mock(
    batch_id: str,
    body: ReviewJudgmentBody,
    request: Request,
    writer: Annotated[ReviewMockWriteService, Depends(get_review_mock_write)],
) -> dict[str, Any]:
    try:
        report = writer.write(
            batch_id=batch_id, actor=current_principal(request).user_id, **body.model_dump()
        )
    except ReviewError as exc:
        raise _error(exc) from None
    return {
        "mode": "mock",
        "quality_release": False,
        "status": report.status.value,
        "operation_key": report.operation_key,
        "error_code": report.error_code,
        "db_state_unconfirmed": report.db_state_unconfirmed,
        "write_calls": report.write_calls,
        "target_rows": report.target_rows,
        "review_run_id": report.judgment_run_id,
        "readback_verified": report.status.value == "CONFIRMED_WRITTEN",
        "diagnostics": [
            code for code in report.diagnostics if code in _PUBLIC_MOCK_WRITE_DIAGNOSTICS
        ],
    }


class MockDecisionBody(ReviewJudgmentBody):
    comparison_digest: str = Field(pattern="^[0-9a-f]{64}$")
    decision: Literal["keep_existing", "cancel_write"]


@router.post("/mock-comparisons")
def compare_review_mock(
    batch_id: str,
    body: ReviewJudgmentBody,
    request: Request,
    writer: Annotated[ReviewMockWriteService, Depends(get_review_mock_write)],
) -> dict[str, Any]:
    try:
        return writer.comparison(
            batch_id=batch_id, actor=current_principal(request).user_id, **body.model_dump()
        )
    except ReviewError as exc:
        raise _error(exc) from None


@router.post("/mock-decisions")
def decide_review_mock(
    batch_id: str,
    body: MockDecisionBody,
    request: Request,
    writer: Annotated[ReviewMockWriteService, Depends(get_review_mock_write)],
) -> dict[str, Any]:
    try:
        return writer.decide(batch_id=batch_id, **body.model_dump(), **_who(request))
    except ReviewError as exc:
        raise _error(exc) from None
