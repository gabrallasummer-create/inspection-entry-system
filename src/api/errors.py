"""Unified, desensitised error envelope for the M3-a3 HTTP layer (scope §5.0 / §5.8).

Two rules drive this module:

* **one shape for every failure** — HTTP validation errors, 404s, refusals and 500s all
  answer with :class:`ErrorResponse`, so the frontend can render one code path;
* **nothing leaks** — raw exception text, disk paths, SQL fragments and the ownership
  token never reach a client. Handlers below build the message from a stable code, not
  from ``str(exc)``.
"""

from datetime import date

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.application.ingestion_service import IngestionControlError
from src.infrastructure.observability import logger, trace_id_context
from src.infrastructure.storage.local_storage import (
    ManifestConflictError,
    ManifestTruncatedError,
    PathConflictError,
    PathEscapeError,
)


class ErrorResponse(BaseModel):
    """The single failure shape. Optional fields are omitted when unset."""

    code: str
    message: str
    hint: str = ""
    detail: str | None = None
    conflict_reason: str | None = None
    existing_batch_id: str | None = None
    existing_detection_date: date | None = None
    requested_detection_date: date | None = None
    request_trace_id: str = ""
    batch_trace_id: str | None = None


class ApiError(Exception):
    """A refusal with an explicit status + stable code (never a raw exception string)."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        hint: str = "",
        detail: str | None = None,
        conflict_reason: str | None = None,
        existing_batch_id: str | None = None,
        existing_detection_date: date | None = None,
        requested_detection_date: date | None = None,
        batch_trace_id: str | None = None,
    ) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.payload = ErrorResponse(
            code=code,
            message=message,
            hint=hint,
            detail=detail,
            conflict_reason=conflict_reason,
            existing_batch_id=existing_batch_id,
            existing_detection_date=existing_detection_date,
            requested_detection_date=requested_detection_date,
            request_trace_id=trace_id_context.get(),
            batch_trace_id=batch_trace_id,
        )


def error_response(status: int, payload: ErrorResponse) -> JSONResponse:
    return JSONResponse(status_code=status, content=payload.model_dump(mode="json"))


def _envelope(
    code: str,
    message: str,
    *,
    hint: str = "",
    detail: str | None = None,
    batch_trace_id: str | None = None,
) -> ErrorResponse:
    return ErrorResponse(
        code=code,
        message=message,
        hint=hint,
        detail=detail,
        request_trace_id=trace_id_context.get(),
        batch_trace_id=batch_trace_id,
    )


# The stable codes for the two statuses Starlette raises on its own (unknown route, wrong
# method). Everything else in this module is raised explicitly with its own code.
_STATUS_CODES: dict[int, str] = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
_STATUS_MESSAGES: dict[int, str] = {
    404: "找不到请求的资源",
    405: "该路径不支持这个请求方法",
}


class UnhandledExceptionMiddleware:
    """Fold every exception that escaped the routes into the unified envelope.

    It must be installed **innermost**, directly above Starlette's ``ExceptionMiddleware``.
    The tracing middleware sits further out and answers an unhandled exception with its own
    ad-hoc ``{"detail": ..., "trace_id": ...}`` body, which would break the single-failure-
    shape rule of scope §5.0 as well as the frontend's one-error-code-path rendering. The
    log line the tracing middleware would have emitted is reproduced here so nothing is
    lost by handling the error earlier.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def tracked_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception as error:
            if started:
                # The response is already on the wire; a second one would corrupt it.
                raise
            logger.error("request.failed", extra={"error_type": type(error).__name__})
            response = error_response(
                500,
                _envelope("INTERNAL_ERROR", "服务内部错误", hint="请稍后重试或联系管理员"),
            )
            await response(scope, receive, send)


def install_exception_handlers(app: FastAPI) -> None:
    """Map exception types onto fixed status + code pairs (scope §5.8).

    The storage family is split by meaning: a path escape is a refusal, a content
    conflict is a conflict, a truncated manifest is corruption and a plain ``OSError``
    is an IO failure. They are deliberately **not** collapsed into one 400.
    """

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, ApiError)
        return error_response(exc.status, exc.payload)

    @app.exception_handler(PathEscapeError)
    async def _path_escape(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            400,
            _envelope(
                "STORAGE_PATH_REFUSED",
                "服务端拒绝了该文件路径",
                hint="请改用系统提供的只读入口，不要重试非法路径",
            ),
        )

    @app.exception_handler(PathConflictError)
    async def _path_conflict(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            409,
            _envelope(
                "STORAGE_CONTENT_CONFLICT",
                "同一存储路径已存在不同内容",
                hint="该批次内容已变化，请作为新批次重新上传",
            ),
        )

    @app.exception_handler(ManifestConflictError)
    async def _manifest_conflict(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            409,
            _envelope(
                "STORAGE_MANIFEST_CONFLICT",
                "存储清单已登记了不同的内容摘要",
                hint="该批次存储记录不一致，请作为新批次重新上传",
            ),
        )

    @app.exception_handler(ManifestTruncatedError)
    async def _manifest_truncated(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            500,
            _envelope(
                "STORAGE_MANIFEST_CORRUPT",
                "存储清单不完整，无法继续写入",
                hint="该批次存储记录需要恢复，本单元不提供自动恢复",
            ),
        )

    @app.exception_handler(IngestionControlError)
    async def _control_write_failed(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            500,
            _envelope(
                "CONTROL_WRITE_FAILED",
                "批次控制状态写入失败",
                hint="该批次终态未确认、需要恢复，请勿重复上传",
            ),
        )

    @app.exception_handler(OSError)
    async def _storage_io(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            500,
            _envelope(
                "STORAGE_IO_ERROR",
                "存储读写失败",
                hint="请检查演示存储目录是否可用，然后重试",
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_status(request: Request, exc: Exception) -> JSONResponse:
        status = int(getattr(exc, "status_code", 500))
        return error_response(
            status,
            _envelope(
                _STATUS_CODES.get(status, "HTTP_ERROR"),
                _STATUS_MESSAGES.get(status, "请求无法完成"),
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: Exception) -> JSONResponse:
        # The offending values are deliberately not echoed back: a validation error can
        # carry whatever the caller sent, including things we refuse to log or return.
        return error_response(
            400,
            _envelope("INVALID_PAYLOAD", "请求参数不合法", hint="请检查请求格式后重试"),
        )

    @app.exception_handler(Exception)
    async def _internal(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            500,
            _envelope("INTERNAL_ERROR", "服务内部错误", hint="请稍后重试或联系管理员"),
        )
