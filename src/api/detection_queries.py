"""Authenticated, read-only detection query endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session, sessionmaker

from src.api.auth_context import Principal
from src.api.deps import current_principal, get_session_factory
from src.api.errors import ApiError
from src.application.query_copilot import (
    DetectionCapability,
    DetectionQueryService,
    DetectionResults,
    DetectionSpc,
    FailureRanking,
    ModelDetectionSummary,
    OverLimitResults,
)

router = APIRouter(prefix="/api/v1")
ModelCode = Annotated[str | None, Query(min_length=1, max_length=128)]


@router.get("/detection-results")
def search_detection_results(
    response: Response,
    question: Annotated[str, Query(min_length=1, max_length=128)],
    principal: Annotated[Principal, Depends(current_principal)],
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
    model_code: ModelCode = None,
) -> DetectionResults:
    response.headers["Cache-Control"] = "no-store"
    service = DetectionQueryService(factory)
    try:
        return service.search(
            question=question,
            owner_user_id=principal.read_owner_user_id,
            page=page,
            model_code=model_code,
        )
    except ValueError as exc:
        raise ApiError(422, "DETECTION_QUERY_INVALID", str(exc)) from None


@router.get("/detection-results/failure-ranking")
def rank_detection_failures(
    response: Response,
    question: Annotated[str, Query(min_length=1, max_length=128)],
    principal: Annotated[Principal, Depends(current_principal)],
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    model_code: ModelCode = None,
) -> FailureRanking:
    response.headers["Cache-Control"] = "no-store"
    try:
        return DetectionQueryService(factory).rank_failures(
            question=question, owner_user_id=principal.read_owner_user_id, model_code=model_code
        )
    except ValueError as exc:
        raise ApiError(422, "DETECTION_QUERY_INVALID", str(exc)) from None


@router.get("/detection-results/models")
def summarize_detection_models(
    response: Response,
    question: Annotated[str, Query(min_length=1, max_length=128)],
    principal: Annotated[Principal, Depends(current_principal)],
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> list[ModelDetectionSummary]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return DetectionQueryService(factory).summarize_models(
            question=question, owner_user_id=principal.read_owner_user_id
        )
    except ValueError as exc:
        raise ApiError(422, "DETECTION_QUERY_INVALID", str(exc)) from None


@router.get("/detection-results/capability")
def summarize_detection_capability(
    response: Response,
    question: Annotated[str, Query(min_length=1, max_length=128)],
    principal: Annotated[Principal, Depends(current_principal)],
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    model_code: Annotated[str, Query(min_length=1, max_length=128)],
) -> DetectionCapability:
    response.headers["Cache-Control"] = "no-store"
    try:
        return DetectionQueryService(factory).summarize_capability(
            question=question, owner_user_id=principal.read_owner_user_id, model_code=model_code
        )
    except ValueError as exc:
        raise ApiError(422, "DETECTION_QUERY_INVALID", str(exc)) from None


@router.get("/detection-results/spc")
def summarize_detection_spc(
    response: Response,
    question: Annotated[str, Query(min_length=1, max_length=128)],
    principal: Annotated[Principal, Depends(current_principal)],
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
    model_code: Annotated[str, Query(min_length=1, max_length=128)],
    center_line: Annotated[str, Query()],
    sigma: Annotated[str, Query()],
    rules: Annotated[
        list[str] | None, Query(description="规则 1–8，支持重复参数或单个逗号分隔值")
    ] = None,
) -> DetectionSpc:
    response.headers["Cache-Control"] = "no-store"
    try:
        return DetectionQueryService(factory).summarize_spc(
            question=question,
            owner_user_id=principal.read_owner_user_id,
            model_code=model_code,
            center_line=center_line,
            sigma=sigma,
            rules=rules,
        )
    except ValueError as exc:
        raise ApiError(422, "DETECTION_QUERY_INVALID", str(exc)) from None


@router.get("/detection-results/over-limit")
def find_detection_over_limit(
    response: Response,
    question: Annotated[str, Query(min_length=1, max_length=280)],
    principal: Annotated[Principal, Depends(current_principal)],
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> OverLimitResults:
    response.headers["Cache-Control"] = "no-store"
    try:
        return DetectionQueryService(factory).find_over_limit(
            question=question, owner_user_id=principal.read_owner_user_id
        )
    except ValueError as exc:
        raise ApiError(422, "DETECTION_QUERY_INVALID", str(exc)) from None
