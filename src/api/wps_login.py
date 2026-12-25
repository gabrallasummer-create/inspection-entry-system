"""Optional offline login routes; not a production network entry point.

Callback query strings contain codes: real deployment must suppress raw query
logging at every proxy/server layer before enabling real OAuth.
"""

from collections.abc import Callable
from functools import partial

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from src.adapters.wps.user_oauth import UserIdentity
from src.application.wps_login import LoginAuditUnavailable, LoginFailure, LoginService

BINDING_COOKIE = "__Host-wps-login"
SESSION_COOKIE = "__Host-wps-session"


def _cookie(response: Response, name: str, value: str, age: int) -> None:
    response.set_cookie(
        name, value, max_age=age, secure=True, httponly=True, samesite="lax", path="/"
    )


def _clear(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


def _safe(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def create_wps_login_router(
    service: LoginService,
    *,
    audit_identity: Callable[[Request, UserIdentity, str], None] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/auth/wps")

    @router.get("/start")
    def start(request: Request) -> Response:
        params = request.query_params
        try:
            if (
                any(key != "return_batch" for key in params)
                or len(params.getlist("return_batch")) > 1
            ):
                raise LoginFailure()
            value = service.start(return_batch=params.get("return_batch"))
            response: Response = RedirectResponse(value.url, status_code=302)
            _cookie(response, BINDING_COOKIE, value.binding, 600)
        except LoginFailure:
            response = JSONResponse({"error": "LOGIN_REJECTED"}, status_code=400)
            _clear(response, BINDING_COOKIE)
        return _safe(response)

    @router.get("/callback")
    def callback(request: Request) -> Response:
        params = request.query_params
        try:
            # Fixed allowlist and cardinalities prevent parameter pollution.
            if any(k not in {"code", "state", "error", "error_description"} for k in params):
                raise LoginFailure()
            if any(len(params.getlist(k)) != 1 for k in params):
                raise LoginFailure()
            if "state" not in params:
                raise LoginFailure()
            denied = "error" in params
            malformed = denied and "code" in params or "error_description" in params and not denied
            result = service.finish(
                state=params["state"],
                binding=request.cookies.get(BINDING_COOKIE, ""),
                code=params.get("code"),
                denied=denied or malformed,
                old_session=request.cookies.get(SESSION_COOKIE),
                record_identity=partial(audit_identity, request) if audit_identity else None,
            )
            target = f"/#batch={result.return_batch}" if result.return_batch is not None else "/"
            response: Response = RedirectResponse(target, status_code=303)
            _cookie(response, SESSION_COOKIE, result.session_id, 1800)
        except LoginFailure:
            response = JSONResponse({"error": "LOGIN_REJECTED"}, status_code=400)
        except LoginAuditUnavailable:
            response = JSONResponse({"error": "LOGIN_AUDIT_UNAVAILABLE"}, status_code=503)
            _clear(response, SESSION_COOKIE)
        _clear(response, BINDING_COOKIE)
        return _safe(response)

    @router.get("/me")
    def me(request: Request) -> Response:
        try:
            view = service.me(request.cookies.get(SESSION_COOKIE, ""))
            response: Response = JSONResponse(
                {
                    "id": view.identity.user_id,
                    "company_id": view.identity.company_id,
                    "csrf_token": view.csrf_token,
                }
            )
        except LoginFailure:
            response = JSONResponse({"error": "SESSION_REQUIRED"}, status_code=401)
            _clear(response, SESSION_COOKIE)
        return _safe(response)

    @router.post("/logout")
    def logout(request: Request) -> Response:
        try:
            origins = request.headers.getlist("origin")
            tokens = request.headers.getlist("x-csrf-token")
            if len(origins) != 1 or len(tokens) != 1:
                raise LoginFailure()
            service.logout(
                request.cookies.get(SESSION_COOKIE, ""),
                tokens[0],
                origins[0],
                record_identity=partial(audit_identity, request) if audit_identity else None,
            )
            response: Response = Response(status_code=204)
            _clear(response, SESSION_COOKIE)
        except LoginFailure:
            response = JSONResponse({"error": "LOGOUT_REJECTED"}, status_code=403)
        except LoginAuditUnavailable:
            response = JSONResponse({"error": "LOGIN_AUDIT_UNAVAILABLE"}, status_code=503)
            _clear(response, SESSION_COOKIE)
        return _safe(response)

    return router
