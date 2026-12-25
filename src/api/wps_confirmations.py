"""Bounded explicit human actions; global AuthGuard and batch ownership remain active."""

import json
from datetime import datetime
from typing import TypedDict

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from src.api.deps import current_principal, get_session_factory, require_owned_batch
from src.api.errors import ApiError
from src.api.wps_login import SESSION_COOKIE
from src.application.wps_confirmation_http import (
    ConfirmationHttpError,
    ConfirmationHttpRuntime,
    ConfirmationHttpService,
    validate_proposal,
)


class _ActionArguments(TypedDict):
    user_id: str
    company_id: str
    session_id: str
    batch_id: str
    run_id: str
    proposal: object
    now: datetime
    trace_id: str


_LIMIT = 1048576


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    raise ValueError("nonfinite")


async def _proposal(request: Request) -> dict[str, object]:
    data = bytearray()
    try:
        async for chunk in request.stream():
            if len(data) + len(chunk) > _LIMIT:
                raise ApiError(413, "CONFIRMATION_BODY_TOO_LARGE", "confirmation request too large")
            data.extend(chunk)
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_nonfinite)
        return validate_proposal(raw)
    except (
        ValueError,
        TypeError,
        UnicodeError,
        RecursionError,
        ClientDisconnect,
        ConfirmationHttpError,
    ):
        raise ApiError(
            422, "CONFIRMATION_REQUEST_INVALID", "invalid confirmation request"
        ) from None


def create_confirmation_router() -> APIRouter:
    router = APIRouter(
        prefix="/api/v1/batches/{batch_id}/judgment-runs/{run_id}",
        dependencies=[Depends(require_owned_batch)],
    )

    async def action(
        request: Request, batch_id: str, run_id: str, confirmation_id: str | None = None
    ) -> JSONResponse:
        principal = current_principal(request)
        runtime = getattr(request.app.state, "confirmation_runtime", None)
        if not isinstance(runtime, ConfirmationHttpRuntime):
            raise ApiError(503, "CONFIRMATION_UNCONFIGURED", "confirmation is not configured")
        proposal = await _proposal(request)

        def execute() -> dict[str, str]:
            service = ConfirmationHttpService(
                get_session_factory(request), request.app.state.login_service, runtime
            )
            args = _ActionArguments(
                user_id=principal.user_id,
                company_id=principal.company_id,
                session_id=request.cookies.get(SESSION_COOKIE, ""),
                batch_id=batch_id,
                run_id=run_id,
                proposal=proposal,
                now=runtime.clock(),
                trace_id=getattr(request.state, "trace_id", ""),
            )
            if confirmation_id is None:
                return service.record(**args)
            return service.revoke(**args, confirmation_id=confirmation_id)

        try:
            result = await run_in_threadpool(execute)
        except ConfirmationHttpError as exc:
            raise ApiError(exc.status, exc.code, "confirmation action refused") from None
        return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})

    @router.post("/confirmations")
    async def record(request: Request, batch_id: str, run_id: str) -> JSONResponse:
        return await action(request, batch_id, run_id)

    @router.post("/confirmations/{confirmation_id}/revocations")
    async def revoke(
        request: Request, batch_id: str, run_id: str, confirmation_id: str
    ) -> JSONResponse:
        return await action(request, batch_id, run_id, confirmation_id)

    return router
