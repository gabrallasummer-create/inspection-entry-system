"""Session and complete HTTPS route contracts with synthetic identities only."""

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.adapters.wps.user_oauth import MockUserOAuth, UserIdentity, build_authorization_url
from src.api.main import create_app
from src.api.wps_login import BINDING_COOKIE, SESSION_COOKIE, create_wps_login_router
from src.application.wps_login import (
    APP_ID,
    COMPANY_ID,
    SESSION_TTL,
    STATE_TTL,
    LoginConfig,
    LoginFailure,
    LoginService,
)

ORIGIN = "https://inspection.example.test"
REDIRECT = ORIGIN + "/auth/wps/callback"


class FakeIdentity:
    redirect_uri = REDIRECT
    client_id = APP_ID

    def __init__(self):
        self.calls = []
        self.identity = UserIdentity(COMPANY_ID, "user-a")
        self.fail = False

    def authorization_url(self, state):
        return build_authorization_url(self.client_id, self.redirect_uri, state)

    def authenticate(self, code):
        self.calls.append(code)
        if self.fail:
            raise RuntimeError("SECRET-CODE")
        return self.identity


@pytest.fixture
def flow():
    time = [1000.0]
    fake = FakeIdentity()
    service = LoginService(LoginConfig(REDIRECT, ORIGIN), fake, clock=lambda: time[0])
    return service, fake, time


def state_of(start):
    return parse_qs(urlsplit(start.url).query)["state"][0]


def finish(service, code="fixture-code", old=None):
    start = service.start()
    return service.finish(state=state_of(start), binding=start.binding, code=code, old_session=old)


def test_exact_authorization_url(flow):
    service, _, _ = flow
    start = service.start()
    url = urlsplit(start.url)
    assert (url.scheme, url.netloc, url.path) == ("https", "openapi.wps.cn", "/oauth2/auth")
    assert parse_qs(url.query) == {
        "client_id": [APP_ID],
        "redirect_uri": [REDIRECT],
        "response_type": ["code"],
        "scope": ["kso.user_base.read"],
        "state": [state_of(start)],
    }
    assert start.binding != state_of(start)
    assert start.binding not in repr(start)


def test_state_replay_rejected_after_success(flow):
    service, fake, _ = flow
    a = service.start()
    args = dict(state=state_of(a), binding=a.binding, code="one-code")
    service.finish(**args)
    with pytest.raises(LoginFailure):
        service.finish(**{**args, "code": "different-code"})
    assert fake.calls == ["one-code"]


def test_parallel_state_consumption_only_one_adapter_call(flow):
    service, fake, _ = flow
    a = service.start()

    def run(_):
        try:
            service.finish(state=state_of(a), binding=a.binding, code="one-code")
            return True
        except LoginFailure:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(run, range(8))) == 1
    assert fake.calls == ["one-code"]


def test_code_reuse_across_distinct_states_refused(flow):
    service, fake, _ = flow
    finish(service)
    with pytest.raises(LoginFailure):
        finish(service)
    assert len(fake.calls) == 1


def test_browser_binding_mismatch_has_zero_adapter_calls(flow):
    service, fake, _ = flow
    a, b = service.start(), service.start()
    with pytest.raises(LoginFailure):
        service.finish(state=state_of(a), binding=b.binding, code="one")
    assert fake.calls == []
    service.finish(state=state_of(a), binding=a.binding, code="one")


@pytest.mark.parametrize(
    "offset,valid", [(STATE_TTL - 0.001, True), (STATE_TTL, False), (STATE_TTL + 1, False)]
)
def test_state_expiry_boundary(flow, offset, valid):
    service, fake, time = flow
    a = service.start()
    time[0] += offset
    if valid:
        service.finish(state=state_of(a), binding=a.binding, code="one")
    else:
        with pytest.raises(LoginFailure):
            service.finish(state=state_of(a), binding=a.binding, code="one")
    assert len(fake.calls) == int(valid)


@pytest.mark.parametrize("denied,code", [(True, None), (True, "bad"), (False, None)])
def test_denial_and_missing_code_consume_state(flow, denied, code):
    service, fake, _ = flow
    a = service.start()
    with pytest.raises(LoginFailure):
        service.finish(state=state_of(a), binding=a.binding, code=code, denied=denied)
    with pytest.raises(LoginFailure):
        service.finish(state=state_of(a), binding=a.binding, code="valid")
    assert fake.calls == []


def test_adapter_failure_is_safe_and_state_remains_consumed(flow):
    service, fake, _ = flow
    fake.fail = True
    a = service.start()
    with pytest.raises(LoginFailure) as e:
        service.finish(state=state_of(a), binding=a.binding, code="one")
    assert "SECRET" not in str(e.value) and e.value.__context__ is None
    fake.fail = False
    with pytest.raises(LoginFailure):
        service.finish(state=state_of(a), binding=a.binding, code="two")
    assert fake.calls == ["one"]


def test_wrong_tenant_cannot_create_session(flow, monkeypatch):
    service, fake, _ = flow
    calls = []
    monkeypatch.setattr(service._store, "rotate_session", lambda **kw: calls.append(kw))
    fake.identity = UserIdentity("other-company", "user-a")
    with pytest.raises(LoginFailure):
        finish(service)
    assert not service._store._state.sessions
    assert calls == []


def test_session_rotation_deletes_old_server_record(flow):
    service, _, _ = flow
    first = finish(service, "first").session_id
    second = finish(service, "second", first).session_id
    assert first != second
    with pytest.raises(LoginFailure):
        service.me(first)
    assert service.me(second).identity.user_id == "user-a"
    assert len(service._store._state.sessions) == 1


def test_cross_user_session_and_csrf_isolation(flow):
    service, fake, _ = flow
    a = finish(service, "a").session_id
    fake.identity = UserIdentity(COMPANY_ID, "user-b")
    b = finish(service, "b").session_id
    assert service.me(a).identity.user_id == "user-a"
    assert service.me(b).identity.user_id == "user-b"
    with pytest.raises(LoginFailure):
        service.logout(a, service.me(b).csrf_token, ORIGIN)
    assert service.me(a).identity.user_id == "user-a"


@pytest.mark.parametrize("csrf", ["", "wrong", "非ASCII"])
def test_bad_csrf_refused_without_logout(flow, csrf):
    service, _, _ = flow
    sid = finish(service).session_id
    with pytest.raises(LoginFailure):
        service.logout(sid, csrf, ORIGIN)
    assert service.me(sid)


def test_logout_removes_session_and_wrong_origin_refused(flow):
    service, _, _ = flow
    sid = finish(service).session_id
    csrf = service.me(sid).csrf_token
    with pytest.raises(LoginFailure):
        service.logout(sid, csrf, "https://evil.example")
    service.logout(sid, csrf, ORIGIN)
    with pytest.raises(LoginFailure):
        service.me(sid)


@pytest.mark.parametrize(
    "offset,valid", [(SESSION_TTL - 0.001, True), (SESSION_TTL, False), (SESSION_TTL + 1, False)]
)
def test_session_expiry_boundary(flow, offset, valid):
    service, _, time = flow
    sid = finish(service).session_id
    time[0] += offset
    if valid:
        assert service.me(sid)
    else:
        with pytest.raises(LoginFailure):
            service.me(sid)


def test_capacity_is_bounded_and_expired_entries_reclaimed():
    fake = FakeIdentity()
    clock = [1.0]
    s = LoginService(LoginConfig(REDIRECT, ORIGIN, capacity=1), fake, clock=lambda: clock[0])
    s.start()
    with pytest.raises(LoginFailure, match="LOGIN_CAPACITY"):
        s.start()
    clock[0] += STATE_TTL
    assert s.start()


@pytest.mark.parametrize(
    "uri,origin",
    [
        ("http://inspection.example.test/auth/wps/callback", ORIGIN),
        (ORIGIN + "/wrong", ORIGIN),
        (REDIRECT + "?x=1", ORIGIN),
        (REDIRECT, "https://evil.example"),
        (REDIRECT, ORIGIN + "/"),
    ],
)
def test_bad_fixed_config_rejected(uri, origin):
    with pytest.raises(ValueError):
        LoginConfig(uri, origin)


def route_client(service):
    app = FastAPI()
    app.include_router(create_wps_login_router(service))
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


def route_begin(client):
    result = client.get("/auth/wps/start")
    assert result.status_code == 302
    state = parse_qs(urlsplit(result.headers["location"]).query)["state"][0]
    assert BINDING_COOKIE in client.cookies
    return state


def test_full_route_chain_uses_real_adapter_with_explicit_mock():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx2.Response(
            200,
            json=(
                {"access_token": "fixture-token", "token_type": "Bearer", "expires_in": 7200}
                if req.method == "POST"
                else {"code": 0, "data": {"company_id": COMPANY_ID, "id": "route-user"}}
            ),
        )

    with httpx2.Client(transport=httpx2.MockTransport(handler), trust_env=False) as http:
        service = LoginService(
            LoginConfig(REDIRECT, ORIGIN), MockUserOAuth(http, APP_ID, "fixture-key", REDIRECT)
        )
        with route_client(service) as client:
            state = route_begin(client)
            response = client.get(
                "/auth/wps/callback", params={"state": state, "code": "fixture-code"}
            )
            assert response.status_code == 303 and response.headers["location"] == "/"
            assert BINDING_COOKIE not in client.cookies and SESSION_COOKIE in client.cookies
            me = client.get("/auth/wps/me")
            assert me.status_code == 200 and me.json()["id"] == "route-user"
            assert me.json()["company_id"] == COMPANY_ID
            assert set(me.json()) == {"id", "company_id", "csrf_token"}
            assert len(seen) == 2
            assert client.get("/auth/wps/logout").status_code == 405
            result = client.post(
                "/auth/wps/logout",
                headers={"Origin": ORIGIN, "X-CSRF-Token": me.json()["csrf_token"]},
            )
            assert result.status_code == 204 and SESSION_COOKIE not in client.cookies
            assert client.get("/auth/wps/me").status_code == 401
            for item in (response, me, result):
                assert item.headers["cache-control"] == "no-store"
                assert item.headers["referrer-policy"] == "no-referrer"
                assert "fixture-key" not in item.text and "fixture-token" not in item.text
            assert not http.is_closed


def test_cookie_flags_and_no_domain(flow):
    service, _, _ = flow
    with route_client(service) as client:
        start = client.get("/auth/wps/start")
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        done = client.get("/auth/wps/callback", params={"state": state, "code": "one"})
        for raw in start.headers.get_list("set-cookie") + done.headers.get_list("set-cookie"):
            assert (
                "Secure" in raw and "HttpOnly" in raw and "SameSite=lax" in raw and "Path=/" in raw
            )
            assert "Domain=" not in raw
        assert "Max-Age=600" in start.headers["set-cookie"]
        assert any("Max-Age=1800" in h for h in done.headers.get_list("set-cookie"))
        assert any(
            "Max-Age=0" in h and BINDING_COOKIE in h for h in done.headers.get_list("set-cookie")
        )


@pytest.mark.parametrize(
    "suffix",
    [
        "&code=a&code=b",
        "&code=a&state=x",
        "&code=a&next=https://evil.example",
        "&error=denied&code=a",
        "&error=denied",
        "&error_description=x",
        "",
    ],
)
def test_malformed_callback_never_calls_adapter(flow, suffix):
    service, fake, _ = flow
    with route_client(service) as client:
        state = route_begin(client)
        r = client.get("/auth/wps/callback?state=" + state + suffix)
        assert r.status_code == 400 and fake.calls == []
        assert BINDING_COOKIE not in client.cookies
        assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "headers", [{}, {"Origin": ORIGIN}, {"Origin": ORIGIN, "X-CSRF-Token": "bad"}]
)
def test_route_logout_rejects_missing_and_wrong_headers(flow, headers):
    service, _, _ = flow
    with route_client(service) as c:
        state = route_begin(c)
        c.get("/auth/wps/callback", params={"state": state, "code": "one"})
        assert c.post("/auth/wps/logout", headers=headers).status_code == 403
        assert c.get("/auth/wps/me").status_code == 200


def test_default_main_has_no_login_routes_and_injection_keeps_guard(app_settings, flow):
    default = create_app(app_settings)
    assert not any(getattr(r, "path", "").startswith("/auth/wps") for r in default.routes)
    injected = create_app(app_settings, login_service=flow[0])
    with TestClient(
        injected,
        base_url="https://127.0.0.1:8000",
        client=("127.0.0.1", 55000),
        follow_redirects=False,
    ) as c:
        assert c.get("/auth/wps/start").status_code == 302
    with TestClient(
        injected, base_url=ORIGIN, client=("203.0.113.1", 55000), follow_redirects=False
    ) as c:
        assert c.get("/auth/wps/start").status_code == 400


def test_explicit_local_browser_origin_logout_through_full_app(app_settings):
    """OAuth callback stays HTTPS; only the explicitly configured dev origin can log out."""
    from conftest import TEST_BROWSER_ORIGIN, TEST_LOGIN_ORIGIN

    redirect = TEST_LOGIN_ORIGIN + "/auth/wps/callback"

    class Identity:
        client_id = APP_ID
        redirect_uri = redirect

        def authorization_url(self, state):
            return build_authorization_url(APP_ID, redirect, state)

        def authenticate(self, code):
            return UserIdentity(COMPANY_ID, "fixture-user")

    service = LoginService(
        LoginConfig(redirect, TEST_LOGIN_ORIGIN, browser_origin=TEST_BROWSER_ORIGIN), Identity()
    )
    app = create_app(app_settings, login_service=service)
    with TestClient(
        app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 12345), follow_redirects=False
    ) as client:
        state = route_begin(client)
        result = client.get("/auth/wps/callback", params={"state": state, "code": "fixture"})
        assert result.status_code == 303
        csrf = client.get("/auth/wps/me").json()["csrf_token"]
        # Business writes obey the same explicit origin as logout, even with valid CSRF.
        denied_write = client.post(
            "/api/v1/manual-scans",
            headers={"Origin": "http://localhost:5173", "X-CSRF-Token": csrf},
        )
        assert denied_write.status_code == 403
        allowed_write = client.post(
            "/api/v1/manual-scans",
            headers={"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": csrf},
        )
        assert allowed_write.status_code == 415  # reached route's content-type check
        duplicate = client.post(
            "/api/v1/manual-scans",
            headers=[
                ("Origin", TEST_BROWSER_ORIGIN),
                ("Origin", TEST_BROWSER_ORIGIN),
                ("X-CSRF-Token", csrf),
            ],
        )
        assert duplicate.status_code == 403
        # Other loopback alias passes AccessGuard but is not the configured origin.
        denied = client.post(
            "/auth/wps/logout", headers={"Origin": "http://localhost:5173", "X-CSRF-Token": csrf}
        )
        assert denied.status_code == 403 and client.get("/auth/wps/me").status_code == 200
        wrong = client.post(
            "/auth/wps/logout", headers={"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": "wrong"}
        )
        assert wrong.status_code == 403 and client.get("/auth/wps/me").status_code == 200
        done = client.post(
            "/auth/wps/logout", headers={"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": csrf}
        )
        assert done.status_code == 204 and client.get("/auth/wps/me").status_code == 401
        assert "Secure" in done.headers["set-cookie"]


@pytest.mark.parametrize(
    "browser_origin",
    [
        "http://evil.example",
        "http://127.0.0.1:9999",
        "http://localhost:5173/",
        "https://u:p@example.test",
        "https://example.test/path",
        "https://example.test?x=1",
        "",
        42,
    ],
)
def test_invalid_browser_origin_rejected(browser_origin):
    with pytest.raises(ValueError):
        LoginConfig(REDIRECT, ORIGIN, browser_origin=browser_origin)


def test_main_rejects_browser_origin_outside_local_guard(app_settings):
    service = LoginService(
        LoginConfig(REDIRECT, ORIGIN, browser_origin="https://other.test"), FakeIdentity()
    )
    with pytest.raises(ValueError, match="browser origin"):
        create_app(app_settings, login_service=service)


def test_login_resumes_only_the_batch_bound_at_start(flow):
    service, _, _ = flow
    with route_client(service) as client:
        start = client.get("/auth/wps/start", params={"return_batch": "fixture-batch_1"})
        assert start.status_code == 302
        assert "fixture-batch_1" not in start.headers["location"]
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        binding = client.cookies.get(BINDING_COOKIE)
        assert binding is not None

        tampered = client.get(
            "/auth/wps/callback",
            params={"state": state, "code": "tampered-fixture"},
            headers={"Cookie": f"{BINDING_COOKIE}={binding.rsplit('.', 1)[0]}.other-batch"},
        )
        assert tampered.status_code == 400
        assert "location" not in tampered.headers
        assert SESSION_COOKIE not in client.cookies

        done = client.get(
            "/auth/wps/callback",
            params={"state": state, "code": "fixture-code"},
            headers={"Cookie": f"{BINDING_COOKIE}={binding}"},
        )
        assert done.status_code == 303
        assert done.headers["location"] == "/#batch=fixture-batch_1"
        assert done.headers["cache-control"] == "no-store"
        assert client.get("/auth/wps/me").status_code == 200
        replay = client.get(
            "/auth/wps/callback",
            params={"state": state, "code": "fixture-code"},
            headers={"Cookie": f"{BINDING_COOKIE}={binding}"},
        )
        assert replay.status_code == 400 and "location" not in replay.headers


@pytest.mark.parametrize(
    "params",
    [
        {"return_batch": "//external.invalid"},
        {"return_batch": "batch#other"},
        {"return_batch": "batch\r\nLocation: /other"},
        {"return_batch": "x" * 65},
        {"return_batch": ""},
        {"return_to": "https://external.invalid"},
        [("return_batch", "one"), ("return_batch", "two")],
    ],
)
def test_login_rejects_invalid_batch_return_target(flow, params):
    service, _, _ = flow
    with route_client(service) as client:
        response = client.get("/auth/wps/start", params=params)
        assert response.status_code == 400
        assert "location" not in response.headers
        assert BINDING_COOKIE not in client.cookies
