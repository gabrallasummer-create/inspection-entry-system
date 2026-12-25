"""U2 guard behavior, exception framing, ordering, and event-loop availability."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from conftest import TEST_BROWSER_ORIGIN, make_test_login_service
from fastapi.testclient import TestClient

from src.api import auth_context
from src.api.access_guard import ALLOWED_ORIGINS
from src.api.auth_guard import EXTRA_PUBLIC, PUBLIC_EFFECTIVE, AuthGuard, is_public_effective
from src.api.main import create_app
from src.api.wps_login import SESSION_COOKIE
from src.infrastructure.ocr.synthetic_pages import all_pages

TRACE = "423d6856-52d5-4b63-9c65-2b196e5ed34a"


def session_of(service):
    from urllib.parse import parse_qs, urlsplit

    start = service.start()
    state = parse_qs(urlsplit(start.url).query)["state"][0]
    sid = service.finish(state=state, binding=start.binding, code="fixture").session_id
    return sid, service.me(sid).csrf_token


def scope_of(service, path="/private", *, method="GET", headers=()):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": list(headers),
        "app": SimpleNamespace(state=SimpleNamespace(login_service=service)),
        "state": {},
        "query_string": b"",
        "scheme": "https",
        "server": ("127.0.0.1", 8000),
        "client": ("127.0.0.1", 50000),
    }


def test_exact_public_surface_is_fixed_and_not_a_prefix():
    assert (
        frozenset(
            {
                ("GET", "/api/v1/synthetic-pages"),
                ("GET", "/api/v1/synthetic-pages/SYNTHETIC-PAGE-1/bytes"),
                ("GET", "/api/v1/synthetic-pages/SYNTHETIC-PAGE-2/bytes"),
            }
        )
        == EXTRA_PUBLIC
    )
    assert len(PUBLIC_EFFECTIVE) == 9
    assert PUBLIC_EFFECTIVE - auth_context.PUBLIC_EXACT == EXTRA_PUBLIC
    assert {("GET", f"/api/v1/synthetic-pages/{p.key}/bytes") for p in all_pages()} == (
        EXTRA_PUBLIC - {("GET", "/api/v1/synthetic-pages")}
    )
    for method, path in [
        ("POST", "/api/v1/synthetic-pages"),
        ("GET", "/api/v1/synthetic-pagesX"),
        ("GET", "/api/v1/synthetic-pages/new/bytes"),
        ("GET", "/api/v1/synthetic-pages/SYNTHETIC-PAGE-1/bytes/extra"),
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/redoc"),
    ]:
        assert not is_public_effective(method, path)


def test_non_http_is_transparent_and_does_not_resolve_a_session():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope)

    async def unused():
        raise AssertionError("unexpected receive")

    guard = AuthGuard(inner, expected_origins=ALLOWED_ORIGINS)
    for kind in ("lifespan", "websocket"):
        scope = {"type": kind}
        asyncio.run(guard(scope, unused, unused))
        assert seen[-1] is scope


def test_refusal_never_calls_handler_or_reads_body_and_valid_control_does():
    service = make_test_login_service()
    sid, csrf = session_of(service)
    counts = {"receive": 0, "handler": 0}
    messages = []

    async def receive():
        counts["receive"] += 1
        return {"type": "http.request", "body": b"body", "more_body": False}

    async def send(message):
        messages.append(message)

    async def inner(scope, receive, send):
        counts["handler"] += 1
        assert scope["state"]["principal"].user_id == "fixture-user"
        await receive()

    guard = AuthGuard(inner, expected_origins=ALLOWED_ORIGINS)
    for service_arg, headers, expected in [
        (None, [], 503),
        (service, [], 401),
        (service, [(b"cookie", f"{SESSION_COOKIE}={sid}".encode())], 403),
    ]:
        asyncio.run(guard(scope_of(service_arg, method="POST", headers=headers), receive, send))
        assert messages[-2]["status"] == expected
        assert counts == {"receive": 0, "handler": 0}
    headers = [
        (b"cookie", f"{SESSION_COOKIE}={sid}".encode()),
        (b"origin", TEST_BROWSER_ORIGIN.encode()),
        (b"x-csrf-token", csrf.encode()),
    ]
    asyncio.run(guard(scope_of(service, method="POST", headers=headers), receive, send))
    assert counts == {"receive": 1, "handler": 1}


def test_guard_copies_origin_policy_and_main_injects_the_single_source(app_settings):
    origins = set(ALLOWED_ORIGINS)
    guard = AuthGuard(None, expected_origins=origins)
    origins.clear()
    assert guard.expected_origins == ALLOWED_ORIGINS
    app = create_app(app_settings)
    item = next(m for m in app.user_middleware if m.cls is AuthGuard)
    assert item.kwargs["expected_origins"] == ALLOWED_ORIGINS


@pytest.mark.parametrize(
    "configured,status,code",
    [
        (False, 503, "AUTH_UNCONFIGURED"),
        (True, 401, "SESSION_REQUIRED"),
    ],
)
def test_auth_refusals_preserve_trace_and_host_priority(app_settings, configured, status, code):
    app = create_app(app_settings, login_service=make_test_login_service() if configured else None)
    with TestClient(app, base_url="https://127.0.0.1:8000", client=("127.0.0.1", 50000)) as c:
        result = c.get("/private", headers={"X-Trace-Id": TRACE})
        assert result.status_code == status
        assert result.json()["code"] == code
        assert result.json()["request_trace_id"] == TRACE
        assert result.headers["x-trace-id"] == TRACE
        bad = c.get("/private", headers={"host": "evil.example", "X-Trace-Id": TRACE})
        assert bad.status_code == 400
        assert bad.json()["code"] == "HOST_NOT_ALLOWED"


def test_missing_service_attribute_is_503_and_does_not_call_inner():
    async def inner(scope, receive, send):
        raise AssertionError("must not dispatch")

    async def receive():
        raise AssertionError("must not receive")

    messages = []

    async def send(message):
        messages.append(message)

    scope = scope_of(None)
    del scope["app"].state.login_service
    asyncio.run(AuthGuard(inner, expected_origins=ALLOWED_ORIGINS)(scope, receive, send))
    assert messages[0]["status"] == 503


def test_unexpected_auth_failure_is_a_desensitised_500(app_settings, monkeypatch):
    service = make_test_login_service()

    def fail(sid):
        raise RuntimeError("secret-injected-disk-path")

    monkeypatch.setattr(service, "me", fail)
    app = create_app(app_settings, login_service=service)
    with TestClient(app, base_url="https://127.0.0.1:8000", client=("127.0.0.1", 50000)) as c:
        response = c.get("/private", headers={"X-Trace-Id": TRACE})
        assert response.status_code == 500
        assert "code" in response.json()
        assert response.json()["request_trace_id"] == TRACE
        assert "secret-injected-disk-path" not in response.text


def test_sync_identity_lookup_does_not_block_the_asgi_event_loop(monkeypatch):
    service = make_test_login_service()
    sid, _ = session_of(service)
    entered, release = threading.Event(), threading.Event()
    real_me = service.me

    def blocking(sid):
        entered.set()
        assert release.wait(5), "test cleanup must release identity worker"
        return real_me(sid)

    monkeypatch.setattr(service, "me", blocking)

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        pass

    async def run():
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["path"])

        guard = AuthGuard(inner, expected_origins=ALLOWED_ORIGINS)
        protected = asyncio.create_task(
            guard(
                scope_of(service, headers=[(b"cookie", f"{SESSION_COOKIE}={sid}".encode())]),
                receive,
                send,
            )
        )
        try:
            ready = await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3)
            assert ready
            # Health completes before the identity worker is released. No latency threshold.
            await asyncio.wait_for(guard(scope_of(service, "/healthz"), receive, send), 2)
            assert seen == ["/healthz"]
            assert not protected.done()
        finally:
            release.set()
            await protected
        assert seen == ["/healthz", "/private"]

    asyncio.run(run())
