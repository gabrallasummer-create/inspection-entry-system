"""ASGI tracing and allowlisted JSON logs; never logs request bodies or credentials."""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from time import perf_counter
from uuid import UUID, uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

trace_id_context: ContextVar[str] = ContextVar("trace_id", default="-")
logger = logging.getLogger("inspection")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "event": record.getMessage(),
            "trace_id": getattr(record, "trace_id", trace_id_context.get()),
        }
        for key in ("method", "route", "status_code", "duration_ms", "error_type"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.handlers = [handler]
    logger.setLevel(level)
    logger.propagate = False


def request_trace_id(scope: Scope) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == b"x-trace-id":
            try:
                if len(value) <= 36:
                    return str(UUID(value.decode("ascii")))
            except (ValueError, UnicodeDecodeError):
                pass
            break
    return str(uuid4())


class TraceMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        trace_id = request_trace_id(scope)
        token = trace_id_context.set(trace_id)
        scope.setdefault("state", {})["trace_id"] = trace_id
        started = perf_counter()
        status = 500
        response_started = False

        async def traced_send(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                headers = [(k, v) for k, v in message.get("headers", []) if k != b"x-trace-id"]
                message["headers"] = [*headers, (b"x-trace-id", trace_id.encode("ascii"))]
            await send(message)

        try:
            await self.app(scope, receive, traced_send)
        except Exception as error:
            logger.error("request.failed", extra={"error_type": type(error).__name__})
            if response_started:
                raise
            body = json.dumps({"detail": "Internal server error", "trace_id": trace_id}).encode()
            await traced_send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await traced_send({"type": "http.response.body", "body": body})
        finally:
            route = getattr(scope.get("route"), "path", "unmatched")
            logger.info(
                "request.completed",
                extra={
                    "method": scope["method"],
                    "route": route,
                    "status_code": status,
                    "duration_ms": round((perf_counter() - started) * 1000, 3),
                },
            )
            trace_id_context.reset(token)
