"""Real create_app wiring, exact public exceptions and per-method auth refusals."""

from contextlib import contextmanager

import pytest
from conftest import (
    TEST_BROWSER_ORIGIN,
    TEST_LOGIN_ORIGIN,
    authenticated_client,
    login_test_client,
    make_test_login_service,
)
from fastapi.testclient import TestClient

from src.api.main import create_app
from src.api.wps_login import SESSION_COOKIE

ROUTES = [
    ("POST", "/api/v1/uploads"),
    ("POST", "/api/v1/manual-scans"),
    ("GET", "/api/v1/manual-scans/missing"),
    ("GET", "/api/v1/manual-scans/missing/image"),
    ("GET", "/api/v1/manual-scans/missing/fields"),
    ("POST", "/api/v1/manual-scans/missing/review-candidate"),
    ("POST", "/api/v1/manual-scans/missing/review-confirmations"),
    ("GET", "/api/v1/manual-scans/missing/review-confirmations/missing"),
    ("GET", "/api/v1/manual-scans/missing/review-catalog"),
    ("POST", "/api/v1/manual-scans/missing/fields"),
    ("PUT", "/api/v1/manual-scans/missing/fields/missing"),
    ("GET", "/api/v1/batches/missing"),
    ("GET", "/api/v1/batches/missing/documents"),
    ("GET", "/api/v1/batches/missing/pages"),
    ("GET", "/api/v1/batches/missing/pages/1/fields"),
    ("GET", "/api/v1/batches/missing/pages/1/orig"),
    ("GET", "/api/v1/batches/missing/pages/1/derived"),
    ("POST", "/api/v1/batches/missing/judgments"),
    ("GET", "/api/v1/batches/missing/judgments"),
    ("GET", "/api/v1/batches/missing/judgments/runs"),
    ("GET", "/api/v1/batches/missing/judgments/runs/missing"),
]
EXCEPTIONS = [
    "/api/v1/synthetic-pages",
    "/api/v1/synthetic-pages/SYNTHETIC-PAGE-1/bytes",
    "/api/v1/synthetic-pages/SYNTHETIC-PAGE-2/bytes",
]
DOCS = ["/docs", "/openapi.json", "/redoc", "/docs/", "/DOCS"]


@contextmanager
def client_for(settings, service):
    with TestClient(
        create_app(settings, login_service=service),
        base_url=TEST_LOGIN_ORIGIN,
        client=("127.0.0.1", 50000),
    ) as c:
        yield c


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize(
    "state,status,code",
    [
        ("unconfigured", 503, "AUTH_UNCONFIGURED"),
        ("anonymous", 401, "SESSION_REQUIRED"),
        ("bad", 401, "SESSION_REQUIRED"),
        ("expired", 401, "SESSION_REQUIRED"),
    ],
)
def test_all_protected_business_routes_refuse_before_dispatch(
    app_settings, method, path, state, status, code
):
    now = [1000.0]
    service = None if state == "unconfigured" else make_test_login_service(clock=lambda: now[0])
    with client_for(app_settings, service) as c:
        if state == "bad":
            c.cookies.set(SESSION_COOKIE, "bad-session")
        elif state == "expired":
            login_test_client(c)
            now[0] += 1801
        response = c.request(method, path)
        assert response.status_code == status, response.text
        assert response.json()["code"] == code


@pytest.mark.parametrize("path", EXCEPTIONS)
@pytest.mark.parametrize("configured", [False, True])
def test_only_approved_synthetic_gets_remain_anonymous(app_settings, path, configured):
    with client_for(app_settings, make_test_login_service() if configured else None) as c:
        response = c.get(path)
        assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "path",
    DOCS
    + [
        "/no-route",
        "/api/uploads",
        "/api/v1/synthetic-pages/new/bytes",
        "/api/v1/synthetic-pagesX",
    ],
)
@pytest.mark.parametrize("configured", [False, True])
def test_docs_unknown_paths_and_unknown_synthetic_keys_do_not_bypass(
    app_settings, path, configured
):
    with client_for(app_settings, make_test_login_service() if configured else None) as c:
        response = c.get(path, follow_redirects=False)
        assert response.status_code == (401 if configured else 503)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/uploads",
        "/api/v1/batches/missing/judgments",
        "/api/v1/manual-scans",
        "/api/v1/manual-scans/missing/review-candidate",
        "/api/v1/manual-scans/missing/review-confirmations",
    ],
)
@pytest.mark.parametrize(
    "case,code",
    [
        ("no-origin", "ORIGIN_NOT_ALLOWED"),
        ("two-origins", "ORIGIN_NOT_ALLOWED"),
        ("wrong-origin", "ORIGIN_NOT_ALLOWED"),
        ("no-csrf", "CSRF_REJECTED"),
        ("wrong-csrf", "CSRF_REJECTED"),
        ("duplicate-csrf", "CSRF_REJECTED"),
        ("non-ascii", "CSRF_REJECTED"),
    ],
)
def test_both_post_routes_enforce_origin_and_csrf(app_settings, path, case, code):
    with authenticated_client(app_settings) as c:
        token = c.headers["X-CSRF-Token"]
        c.headers.pop("Origin")
        c.headers.pop("X-CSRF-Token")
        headers = [("Origin", TEST_BROWSER_ORIGIN), ("X-CSRF-Token", token)]
        if case == "no-origin":
            headers = headers[1:]
        elif case == "two-origins":
            headers.append(("Origin", TEST_BROWSER_ORIGIN))
        elif case == "wrong-origin":
            headers[0] = ("Origin", "http://evil.example")
        elif case == "no-csrf":
            headers = headers[:1]
        elif case == "wrong-csrf":
            headers[1] = ("X-CSRF-Token", "wrong")
        elif case == "duplicate-csrf":
            headers.append(("X-CSRF-Token", token))
        elif case == "non-ascii":
            headers[1] = (b"X-CSRF-Token", b"t\xf6k\xe9n")
        response = c.post(path, headers=headers)
        assert response.status_code == 403, response.text
        assert response.json()["code"] == code


def test_authenticated_missing_resources_and_schema_keep_business_semantics(app_settings):
    with authenticated_client(app_settings) as c:
        for path in ["/docs", "/redoc", "/openapi.json"]:
            response = c.get(path)
            assert response.status_code == 200, response.text
        schema = c.get("/openapi.json").json()
        assert "/api/v1/uploads" in schema["paths"]
        assert c.get("/api/v1/batches/missing").status_code == 404
        assert c.get("/api/v1/synthetic-pages/new/bytes").status_code == 404
        assert c.post("/api/uploads").status_code == 404
        empty = c.post("/api/v1/uploads")
        assert empty.status_code == 400
        assert empty.json()["code"] == "UPLOAD_EMPTY"
        # Successful auth reaches the original handler's validation/resource lookup.
        assert c.post("/api/v1/batches/missing/judgments", json={}).status_code in (404, 422)


def test_resolved_identity_is_server_derived_and_varies_between_users(app_settings):
    # Ownership is intentionally U3; this tests identity, not cross-user authorization.
    from fastapi import Request

    for user_id in ("user-a", "user-b"):
        app = create_app(app_settings, login_service=make_test_login_service(user_id))

        @app.get("/identity-test")
        def identity(request: Request):
            return {"user": request.state.principal.user_id}

        with TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 50000)) as c:
            login_test_client(c)
            assert c.get("/identity-test", headers={"X-User-Id": "attacker"}).json() == {
                "user": user_id
            }
