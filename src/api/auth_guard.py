"""HTTP session guard; local origin policy and fixed synthetic-page exception.

No OAuth calls or ownership decisions happen here. Default app construction has
no login service and therefore refuses protected HTTP requests with 503.
"""

from collections.abc import Iterable

from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from src.api import auth_context
from src.api.errors import ApiError, error_response
from src.api.wps_login import SESSION_COOKIE
from src.application.roles import RoleMapping

EXTRA_PUBLIC: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/synthetic-pages"),
        ("GET", "/api/v1/synthetic-pages/SYNTHETIC-PAGE-1/bytes"),
        ("GET", "/api/v1/synthetic-pages/SYNTHETIC-PAGE-2/bytes"),
    }
)
PUBLIC_EFFECTIVE = auth_context.PUBLIC_EXACT | EXTRA_PUBLIC


def is_public_effective(method: str, path: str) -> bool:
    return (method, path) in PUBLIC_EFFECTIVE


def _is_static_dist_request(method: str, path: str) -> bool:
    if method != "GET":
        return False
    if path == "/":
        return True
    return path.startswith("/assets/") and ".." not in path and "\\" not in path


class AuthGuard:
    def __init__(
        self,
        app: ASGIApp,
        *,
        expected_origins: Iterable[str],
        role_mapping: RoleMapping | None = None,
        allow_static_dist: bool = False,
    ) -> None:
        self.app = app
        self.role_mapping = role_mapping
        self.expected_origins = frozenset(expected_origins)
        self.allow_static_dist = allow_static_dist

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if is_public_effective(scope["method"], scope["path"]):
            await self.app(scope, receive, send)
            return
        if self.allow_static_dist and _is_static_dist_request(scope["method"], scope["path"]):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        service = getattr(request.app.state, "login_service", None)
        try:
            # me() may synchronously read SQLite. Never block the ASGI event loop.
            principal = await run_in_threadpool(
                auth_context.resolve_principal,
                service,
                request.cookies.get(SESSION_COOKIE, ""),
                self.role_mapping,
            )
            if request.method not in auth_context.SAFE_METHODS:
                origins = request.headers.getlist("origin")
                if len(origins) != 1 or origins[0] not in self.expected_origins:
                    raise ApiError(403, "ORIGIN_NOT_ALLOWED", "one registered Origin is required")
                auth_context.check_state_changing(
                    method=request.method,
                    origins=origins,
                    tokens=request.headers.getlist("x-csrf-token"),
                    expected_origin=origins[0],
                    csrf=principal.csrf_token,
                )
            auth_context.check_role_access(principal, request.method)
        except ApiError as refusal:
            await error_response(refusal.status, refusal.payload)(scope, receive, send)
            return
        # Only the server-side resolved identity is published, never a header claim.
        scope.setdefault("state", {})["principal"] = principal
        await self.app(scope, receive, send)
