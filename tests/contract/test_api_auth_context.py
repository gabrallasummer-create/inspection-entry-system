"""U1 auth-context contract: session resolution, single-Origin and exact-CSRF refusal.

Pins only what U1 ships. Business routes are not wired here, so nothing in this file
claims that a request to a business route is protected yet.
"""

from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request

from src.adapters.wps.user_oauth import UserIdentity, build_authorization_url
from src.api.auth_context import (
    AUTH_UNCONFIGURED,
    CSRF_REJECTED,
    ORIGIN_NOT_ALLOWED,
    PUBLIC_EXACT,
    SESSION_REQUIRED,
    Principal,
    check_state_changing,
    is_public,
    principal_from_request,
    require_principal,
    resolve_principal,
)
from src.api.errors import ApiError
from src.api.wps_login import SESSION_COOKIE
from src.application.wps_login import APP_ID, COMPANY_ID, LoginConfig, LoginService

ORIGIN = "https://inspection.example.test"
OTHER_ORIGIN = "https://other.example.test"
USER_ID = "user-a"
Live = tuple[LoginService, str, str]


class FakeIdentity:
    """Offline identity double, same shape as tests/contract/test_wps_login.py."""

    def __init__(self, redirect_uri: str) -> None:
        self.redirect_uri = redirect_uri
        self.client_id = APP_ID

    def authorization_url(self, state: str) -> str:
        return build_authorization_url(self.client_id, self.redirect_uri, state)

    def authenticate(self, code: str) -> UserIdentity:
        return UserIdentity(COMPANY_ID, USER_ID)


def open_session(origin: str) -> Live:
    redirect_uri = origin + "/auth/wps/callback"
    service = LoginService(
        LoginConfig(redirect_uri, origin),
        FakeIdentity(redirect_uri),
        clock=lambda: 1000.0,
    )
    start = service.start()
    state = parse_qs(urlsplit(start.url).query)["state"][0]
    sid = service.finish(state=state, binding=start.binding, code="fixture-code").session_id
    return service, sid, service.me(sid).csrf_token


@pytest.fixture
def live() -> Live:
    return open_session(ORIGIN)


def request_of(
    method: str = "GET",
    *,
    cookies: dict[str, str] | None = None,
    headers: list[tuple[str, str]] | None = None,
) -> Request:
    pairs = list(headers or [])
    entries = [(name.lower().encode(), value.encode()) for name, value in pairs]
    if cookies:
        raw = "; ".join(f"{name}={value}" for name, value in cookies.items())
        entries.append((b"cookie", raw.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": entries,
        "client": ("127.0.0.1", 54321),
        "server": ("testserver", 443),
    }
    return Request(scope)


def refused(raises: pytest.ExceptionInfo[ApiError]) -> tuple[int, str]:
    return raises.value.status, raises.value.payload.code


def post_of(live: Live, headers: list[tuple[str, str]]) -> Request:
    _, sid, _ = live
    return request_of("POST", cookies={SESSION_COOKIE: sid}, headers=headers)


def test_public_allowlist_is_exactly_the_six_shipped_routes() -> None:
    assert set(PUBLIC_EXACT) == {
        ("GET", "/healthz"),
        ("GET", "/readyz"),
        ("GET", "/auth/wps/start"),
        ("GET", "/auth/wps/callback"),
        ("GET", "/auth/wps/me"),
        ("POST", "/auth/wps/logout"),
    }
    assert len(PUBLIC_EXACT) == 6


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/healthz"),
        ("GET", "/readyz"),
        ("GET", "/auth/wps/start"),
        ("GET", "/auth/wps/callback"),
        ("GET", "/auth/wps/me"),
        ("POST", "/auth/wps/logout"),
    ],
)
def test_is_public_accepts_exact_members(method: str, path: str) -> None:
    assert is_public(method, path) is True


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/redoc"),
        ("GET", "/healthz/ready"),
        ("GET", "/healthzz"),
        ("GET", "/readyz/deep"),
        ("GET", "/auth/wps/startup"),
        ("GET", "/auth/wps/callback/extra"),
        ("GET", "/auth/wps/me/"),
        ("POST", "/auth/wps/me"),
        ("POST", "/api/v1/uploads"),
        ("DELETE", "/api/v1/batches"),
        ("get", "/healthz"),
        ("GeT", "/readyz"),
        ("", ""),
    ],
)
def test_is_public_rejects_unlisted_or_prefixed_routes(method: str, path: str) -> None:
    assert is_public(method, path) is False


def test_unknown_service_refuses_503() -> None:
    with pytest.raises(ApiError) as raises:
        resolve_principal(None, "any-session")
    assert refused(raises) == AUTH_UNCONFIGURED


def test_unknown_service_refuses_503_through_a_request() -> None:
    with pytest.raises(ApiError) as raises:
        principal_from_request(request_of("GET"), None)
    assert refused(raises) == AUTH_UNCONFIGURED


def test_require_principal_refuses_503_when_accessor_is_empty() -> None:
    with pytest.raises(ApiError) as raises:
        require_principal(lambda request: None)(request_of("POST"))
    assert refused(raises) == AUTH_UNCONFIGURED


def test_unknown_session_refuses_401(live: Live) -> None:
    service, _, _ = live
    with pytest.raises(ApiError) as raises:
        resolve_principal(service, "not-an-open-session")
    assert refused(raises) == SESSION_REQUIRED


def test_missing_session_cookie_refuses_401(live: Live) -> None:
    service, _, _ = live
    with pytest.raises(ApiError) as raises:
        principal_from_request(request_of("GET"), service)
    assert refused(raises) == SESSION_REQUIRED


def test_session_cookie_name_is_the_shared_constant(live: Live) -> None:
    service, sid, csrf = live
    lookalike = request_of("GET", cookies={"wps-session": sid})
    with pytest.raises(ApiError) as raises:
        principal_from_request(lookalike, service)
    assert refused(raises) == SESSION_REQUIRED
    shared = request_of("GET", cookies={SESSION_COOKIE: sid})
    assert principal_from_request(shared, service) == Principal(USER_ID, COMPANY_ID, csrf)


def test_get_returns_principal_without_origin_or_csrf(live: Live) -> None:
    service, sid, csrf = live
    request = request_of("GET", cookies={SESSION_COOKIE: sid})
    assert principal_from_request(request, service) == Principal(USER_ID, COMPANY_ID, csrf)


def test_head_returns_principal_without_origin_or_csrf(live: Live) -> None:
    service, sid, csrf = live
    request = request_of("HEAD", cookies={SESSION_COOKIE: sid})
    assert principal_from_request(request, service) == Principal(USER_ID, COMPANY_ID, csrf)


def test_state_changing_requires_exactly_one_origin(live: Live) -> None:
    service, _, csrf = live
    doubled = post_of(live, [("origin", ORIGIN), ("origin", ORIGIN), ("x-csrf-token", csrf)])
    with pytest.raises(ApiError) as raises:
        principal_from_request(doubled, service)
    assert refused(raises) == ORIGIN_NOT_ALLOWED
    missing = post_of(live, [("x-csrf-token", csrf)])
    with pytest.raises(ApiError) as raises:
        principal_from_request(missing, service)
    assert refused(raises) == ORIGIN_NOT_ALLOWED


def test_state_changing_rejects_a_foreign_origin(live: Live) -> None:
    service, _, csrf = live
    request = post_of(live, [("origin", OTHER_ORIGIN), ("x-csrf-token", csrf)])
    with pytest.raises(ApiError) as raises:
        principal_from_request(request, service)
    assert refused(raises) == ORIGIN_NOT_ALLOWED


def test_expected_origin_follows_the_service_config(live: Live) -> None:
    other = open_session(OTHER_ORIGIN)
    _, other_sid, other_csrf = other
    wrong = post_of(other, [("origin", ORIGIN), ("x-csrf-token", other_csrf)])
    with pytest.raises(ApiError) as raises:
        principal_from_request(wrong, other[0])
    assert refused(raises) == ORIGIN_NOT_ALLOWED
    own = post_of(other, [("origin", OTHER_ORIGIN), ("x-csrf-token", other_csrf)])
    assert principal_from_request(own, other[0]).user_id == USER_ID


def test_state_changing_requires_exactly_one_token(live: Live) -> None:
    service, _, csrf = live
    with pytest.raises(ApiError) as raises:
        principal_from_request(post_of(live, [("origin", ORIGIN)]), service)
    assert refused(raises) == CSRF_REJECTED
    doubled = post_of(live, [("origin", ORIGIN), ("x-csrf-token", csrf), ("x-csrf-token", csrf)])
    with pytest.raises(ApiError) as raises:
        principal_from_request(doubled, service)
    assert refused(raises) == CSRF_REJECTED


def test_state_changing_rejects_a_wrong_token(live: Live) -> None:
    service, _, csrf = live
    request = post_of(live, [("origin", ORIGIN), ("x-csrf-token", "0" * len(csrf))])
    with pytest.raises(ApiError) as raises:
        principal_from_request(request, service)
    assert refused(raises) == CSRF_REJECTED


def test_state_changing_rejects_a_csrf_token_prefix(live: Live) -> None:
    service, _, csrf = live
    request = post_of(live, [("origin", ORIGIN), ("x-csrf-token", csrf[: len(csrf) // 2])])
    with pytest.raises(ApiError) as raises:
        principal_from_request(request, service)
    assert refused(raises) == CSRF_REJECTED


def test_state_changing_rejects_a_csrf_token_suffix(live: Live) -> None:
    service, _, csrf = live
    request = post_of(live, [("origin", ORIGIN), ("x-csrf-token", csrf[len(csrf) // 2 :])])
    with pytest.raises(ApiError) as raises:
        principal_from_request(request, service)
    assert refused(raises) == CSRF_REJECTED


def test_state_changing_rejects_a_non_ascii_token(live: Live) -> None:
    service, _, csrf = live
    with pytest.raises(ApiError) as raises:
        check_state_changing(
            method="POST",
            origins=[ORIGIN],
            tokens=["tökén"],
            expected_origin=ORIGIN,
            csrf=csrf,
        )
    assert refused(raises) == CSRF_REJECTED


def test_a_non_ascii_token_refuses_through_a_real_request(live: Live) -> None:
    service, _, csrf = live
    request = post_of(live, [("origin", ORIGIN), ("x-csrf-token", "tökén")])
    with pytest.raises(ApiError) as raises:
        principal_from_request(request, service)
    assert refused(raises) == CSRF_REJECTED


def test_valid_origin_and_full_token_passes(live: Live) -> None:
    service, sid, csrf = live
    check = check_state_changing(
        method="POST",
        origins=[ORIGIN],
        tokens=[csrf],
        expected_origin=service.config.origin,
        csrf=csrf,
    )
    assert check is None
    request = post_of(live, [("origin", ORIGIN), ("x-csrf-token", csrf)])
    assert principal_from_request(request, service) == Principal(USER_ID, COMPANY_ID, csrf)


def test_every_unsafe_method_is_state_changing(live: Live) -> None:
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
        with pytest.raises(ApiError) as raises:
            check_state_changing(
                method=method,
                origins=[],
                tokens=[],
                expected_origin=ORIGIN,
                csrf="any-csrf",
            )
        assert refused(raises) == ORIGIN_NOT_ALLOWED


def test_principal_repr_hides_the_csrf_token(live: Live) -> None:
    _, _, csrf = live
    assert csrf not in repr(Principal(USER_ID, COMPANY_ID, csrf))


def test_require_principal_uses_accessor_per_request(live: Live) -> None:
    service, sid, csrf = live
    seen: list[Request] = []

    def accessor(request: Request) -> LoginService | None:
        seen.append(request)
        return service

    request = post_of(live, [("origin", ORIGIN), ("x-csrf-token", csrf)])
    assert require_principal(accessor)(request) == Principal(USER_ID, COMPANY_ID, csrf)
    assert seen == [request]


def test_explicit_browser_origin_applies_to_direct_principal_dependency() -> None:
    browser = "http://127.0.0.1:5173"
    redirect = ORIGIN + "/auth/wps/callback"
    service = LoginService(
        LoginConfig(redirect, ORIGIN, browser_origin=browser),
        FakeIdentity(redirect),
        clock=lambda: 1000.0,
    )
    start = service.start()
    state = parse_qs(urlsplit(start.url).query)["state"][0]
    sid = service.finish(state=state, binding=start.binding, code="fixture").session_id
    csrf = service.me(sid).csrf_token
    good = request_of(
        "POST", cookies={SESSION_COOKIE: sid}, headers=[("origin", browser), ("x-csrf-token", csrf)]
    )
    assert principal_from_request(good, service).user_id == USER_ID
    for origin in (ORIGIN, "http://localhost:5173"):
        bad = request_of(
            "POST",
            cookies={SESSION_COOKIE: sid},
            headers=[("origin", origin), ("x-csrf-token", csrf)],
        )
        with pytest.raises(ApiError) as raises:
            principal_from_request(bad, service)
        assert refused(raises) == ORIGIN_NOT_ALLOWED
