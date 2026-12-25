"""Server-side session identity, role resolution and Origin/CSRF policy."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from fastapi import Request

from src.api.errors import ApiError
from src.api.wps_login import SESSION_COOKIE
from src.application.roles import Role, RoleMapping, RoleMappingUnavailable
from src.application.wps_login import LoginFailure, LoginService

PUBLIC_EXACT: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/healthz"),
        ("GET", "/readyz"),
        ("GET", "/auth/wps/start"),
        ("GET", "/auth/wps/callback"),
        ("GET", "/auth/wps/me"),
        ("POST", "/auth/wps/logout"),
    }
)

SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})

AUTH_UNCONFIGURED = (503, "AUTH_UNCONFIGURED")
SESSION_REQUIRED = (401, "SESSION_REQUIRED")
ORIGIN_NOT_ALLOWED = (403, "ORIGIN_NOT_ALLOWED")
CSRF_REJECTED = (403, "CSRF_REJECTED")
ROLE_FORBIDDEN = (403, "ROLE_FORBIDDEN")


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str
    company_id: str
    csrf_token: str = field(repr=False)
    role: Role = Role.OPERATOR

    @property
    def read_owner_user_id(self) -> str | None:
        """Tenant-wide scope applies only where a read endpoint opts in."""
        return None if self.role is Role.ADMIN else self.user_id


def _refuse(refusal: tuple[int, str], message: str) -> ApiError:
    status, code = refusal
    return ApiError(status, code, message)


def is_public(method: str, path: str) -> bool:
    return (method, path) in PUBLIC_EXACT


def resolve_principal(
    service: LoginService | None, sid: str, role_mapping: RoleMapping | None = None
) -> Principal:
    if service is None:
        raise _refuse(AUTH_UNCONFIGURED, "login service is not configured")
    try:
        view = service.me(sid)
    except LoginFailure as failure:
        raise _refuse(SESSION_REQUIRED, "a valid login session is required") from failure
    user_id, company_id = view.identity.user_id, view.identity.company_id
    role = Role.OPERATOR
    if role_mapping is not None:
        try:
            assigned = role_mapping.lookup(company_id=company_id, user_id=user_id)
            if not isinstance(assigned, str):
                raise ValueError("invalid role")
            role = Role(assigned)
        except (ValueError, RoleMappingUnavailable):
            raise _refuse(ROLE_FORBIDDEN, "no valid role is assigned to this identity") from None
    return Principal(user_id, company_id, view.csrf_token, role)


def check_state_changing(
    *,
    method: str,
    origins: Sequence[str],
    tokens: Sequence[str],
    expected_origin: str,
    csrf: str,
) -> None:
    if method in SAFE_METHODS:
        return
    if len(origins) != 1 or origins[0] != expected_origin:
        raise _refuse(ORIGIN_NOT_ALLOWED, "exactly one matching Origin header is required")
    # compare_digest raises TypeError on non-ASCII str, so a header value must be screened
    # before it reaches the comparison; the guard precedes the comparison for that reason.
    if len(tokens) != 1 or not tokens[0].isascii() or not hmac.compare_digest(tokens[0], csrf):
        raise _refuse(CSRF_REJECTED, "exactly one matching CSRF token is required")


def check_role_access(principal: Principal, method: str) -> None:
    if method not in SAFE_METHODS and not principal.role.can_write:
        raise _refuse(ROLE_FORBIDDEN, "this role has read-only business access")


def principal_from_request(
    request: Request, service: LoginService | None, role_mapping: RoleMapping | None = None
) -> Principal:
    if service is None:
        raise _refuse(AUTH_UNCONFIGURED, "login service is not configured")
    principal = resolve_principal(service, request.cookies.get(SESSION_COOKIE, ""), role_mapping)
    check_state_changing(
        method=request.method,
        origins=request.headers.getlist("origin"),
        tokens=request.headers.getlist("x-csrf-token"),
        expected_origin=service.config.browser_origin or service.config.origin,
        csrf=principal.csrf_token,
    )
    check_role_access(principal, request.method)
    return principal


def require_principal(
    service_accessor: Callable[[Request], LoginService | None],
    role_mapping: RoleMapping | None = None,
) -> Callable[[Request], Principal]:
    def dependency(request: Request) -> Principal:
        return principal_from_request(request, service_accessor(request), role_mapping)

    return dependency
