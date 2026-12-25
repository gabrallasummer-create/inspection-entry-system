"""Protected, paginated audit evidence scoped to the principal."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.auth_context import Principal
from src.api.deps import current_principal, get_session_factory
from src.api.errors import ApiError
from src.application.audit_service import AuditEvent, AuditService
from src.infrastructure.db.audit_tables import AuditSummary

AUDIT_PATH = "/api/v1/audit-logs"
router = APIRouter()


class AuditLogNoStore:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") not in {AUDIT_PATH, f"{AUDIT_PATH}/"}:
            await self.app(scope, receive, send)
            return

        async def no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, no_store)


class AuditFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_type: AuditEvent | None = None
    resource_id: str | None = Field(default=None, min_length=1, max_length=256)
    from_time: AwareDatetime | None = None
    to_time: AwareDatetime | None = None
    page: int = Field(default=1, ge=1, le=1_000_000)
    page_size: int = Field(default=50, ge=1, le=100)


class AuditEntry(BaseModel):
    id: str
    event_type: AuditEvent
    company_id: str
    actor: str
    resource_type: str
    resource_id: str
    before: AuditSummary
    after: AuditSummary
    trace_id: str
    created_at: datetime


class AuditPage(BaseModel):
    page: int
    page_size: int
    items: list[AuditEntry]


@router.get(AUDIT_PATH)
def list_audit_logs(
    filters: Annotated[AuditFilters, Query()],
    principal: Annotated[Principal, Depends(current_principal)],
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> AuditPage:
    try:
        rows = AuditService(factory).list_events(
            company_id=principal.company_id,
            owner_user_id=principal.read_owner_user_id,
            event=filters.event_type,
            resource_id=filters.resource_id,
            from_time=filters.from_time,
            to_time=filters.to_time,
            offset=(filters.page - 1) * filters.page_size,
            limit=filters.page_size,
        )
    except (ValueError, OverflowError):
        raise ApiError(422, "AUDIT_TIME_RANGE_INVALID", "审计查询时间范围不合法") from None
    return AuditPage(
        page=filters.page,
        page_size=filters.page_size,
        items=[
            AuditEntry(
                id=row.id,
                event_type=AuditEvent(row.event_type),
                company_id=row.company_id,
                actor=row.actor,
                resource_type=row.resource_type,
                resource_id=row.resource_id,
                before=row.before,
                after=row.after,
                trace_id=row.trace_id,
                created_at=row.created_at.replace(tzinfo=UTC),
            )
            for row in rows
        ],
    )
