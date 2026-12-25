"""Contract tests for WPS_MODE=live OAuth & HTTP transport wiring (offline MockTransport)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi.testclient import TestClient

from config.settings import Settings
from src.adapters.wps.errors import WpsTransportError, WpsUsageError
from src.adapters.wps.et_http_client import HttpxBindingClient
from src.adapters.wps.et_http_policy import SignatureState, TimeoutPolicy
from src.adapters.wps.et_http_transport import (
    EvidenceCode,
    InjectedTransportError,
    QueryLimits,
)
from src.adapters.wps.et_transport import EtRequest
from src.adapters.wps.http_factory import build_wps_http_factory
from src.adapters.wps.live_http_client import LiveHttpxBindingClient, build_wps_live_http_factory
from src.adapters.wps.live_user_oauth import LiveUserOAuth, build_live_login_service
from src.adapters.wps.user_oauth import MAX_BODY, TOKEN_URL, USER_URL, OAuthFailure, UserIdentity
from src.api.access_guard import ALLOWED_HOSTS, AccessGuard, check_access
from src.api.main import create_app
from src.application.wps_login import APP_ID, COMPANY_ID, LoginConfig, LoginService

LIVE_ORIGIN = "https://inspect.example.test"
LIVE_HOST = "inspect.example.test"
LIVE_REDIRECT = LIVE_ORIGIN + "/auth/wps/callback"
LIVE_SECRET = "super-secret-wps-key"
LIVE_API_BASE = "https://openapi.wps.cn"


def _make_oauth_transport(
    *,
    token_status: int = 200,
    token_body: object = None,
    user_status: int = 200,
    user_body: object = None,
    token_raw: bytes | None = None,
    token_headers: dict[str, str] | None = None,
) -> httpx2.MockTransport:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == TOKEN_URL:
            if token_raw is not None:
                return httpx2.Response(token_status, content=token_raw, headers=token_headers or {})
            payload = (
                {
                    "code": 0,
                    "access_token": "tok-abc-123",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
                if token_body is None
                else token_body
            )
            return httpx2.Response(token_status, json=payload, headers=token_headers or {})
        if str(request.url) == USER_URL:
            assert request.headers.get("authorization") == "Bearer tok-abc-123"
            payload = (
                {
                    "code": 0,
                    "data": {"company_id": COMPANY_ID, "id": "live-user-1"},
                }
                if user_body is None
                else user_body
            )
            return httpx2.Response(user_status, json=payload)
        return httpx2.Response(404)

    return httpx2.MockTransport(handler)


def _timeout() -> TimeoutPolicy:
    return TimeoutPolicy(connect=5.0, read=10.0, write=10.0, pool=5.0)


def _query_limits() -> QueryLimits:
    return QueryLimits(
        max_row_index=1000,
        max_col_index=100,
        max_rows_per_read=100,
        max_cols_per_read=26,
        max_cells_per_read=2600,
        max_worksheet_id=100,
        max_value_len=1000,
    )


def _live_settings(app_settings: Settings, **overrides: object) -> Settings:
    data = app_settings.model_dump()
    data.update(
        {
            "wps_mode": "live",
            "wps_app_id": APP_ID,
            "wps_app_secret": LIVE_SECRET,
            "wps_redirect_uri": LIVE_REDIRECT,
        }
    )
    data.update(overrides)
    return Settings(**data)


# --------------------------------------------------------------------------- LiveUserOAuth


def test_live_user_oauth_success_and_repr_redaction() -> None:
    transport = _make_oauth_transport()
    with httpx2.Client(transport=transport) as client:
        oauth = LiveUserOAuth(APP_ID, LIVE_SECRET, LIVE_REDIRECT, client=client)
        assert repr(oauth) == "LiveUserOAuth(<redacted>)"
        assert LIVE_SECRET not in repr(oauth)
        url = oauth.authorization_url("state-xyz")
        parsed = urlsplit(url)
        assert (parsed.scheme, parsed.netloc, parsed.path) == (
            "https",
            "openapi.wps.cn",
            "/oauth2/auth",
        )
        assert parse_qs(parsed.query)["scope"] == ["kso.user_base.read"]
        identity = oauth.authenticate("code-1")
        assert identity == UserIdentity(COMPANY_ID, "live-user-1")
        # Borrowed client must remain usable after oauth.close().
        oauth.close()
        assert oauth.authenticate("code-2") == UserIdentity(COMPANY_ID, "live-user-1")


def test_live_user_oauth_rejects_hooks_at_init_and_before_send() -> None:
    transport = _make_oauth_transport()

    def noop_hook(_req: httpx2.Request) -> None:
        return None

    with (
        httpx2.Client(transport=transport, event_hooks={"request": [noop_hook]}) as bad_client,
        pytest.raises(OAuthFailure),
    ):
        LiveUserOAuth(APP_ID, LIVE_SECRET, LIVE_REDIRECT, client=bad_client)

    with httpx2.Client(transport=transport) as client:
        oauth = LiveUserOAuth(APP_ID, LIVE_SECRET, LIVE_REDIRECT, client=client)
        client.event_hooks["request"].append(noop_hook)
        with pytest.raises(OAuthFailure):
            oauth.authenticate("code-1")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"token_status": 302, "token_headers": {"Location": "https://evil.example"}},
        {"token_status": 500, "token_body": {"error": "secret-upstream"}},
        {"token_raw": b"x" * (MAX_BODY + 1)},
        {"token_raw": b'{"access_token":"a","access_token":"b"}'},
        {
            "token_body": {
                "code": 0,
                "access_token": "tok-abc-123",
                "expires_in": True,
                "token_type": "Bearer",
            }
        },
        {
            "token_body": {
                "code": 0,
                "access_token": "tok-abc-123",
                "expires_in": 0,
                "token_type": "Bearer",
            }
        },
        {
            "token_body": {
                "code": 0,
                "access_token": "tok-abc-123",
                "expires_in": 3600,
                "token_type": "Basic",
            }
        },
        {
            "token_body": {
                "code": 1,
                "access_token": "tok-abc-123",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        },
        {"user_body": {"code": 1, "data": {"company_id": COMPANY_ID, "id": "u1"}}},
        {"user_body": {"code": 0, "data": {"company_id": COMPANY_ID}}},
    ],
)
def test_live_user_oauth_fail_closed(kwargs: dict[str, object]) -> None:
    transport = _make_oauth_transport(**kwargs)  # type: ignore[arg-type]
    with httpx2.Client(transport=transport) as client:
        oauth = LiveUserOAuth(APP_ID, LIVE_SECRET, LIVE_REDIRECT, client=client)
        with pytest.raises(OAuthFailure, match="^WPS_IDENTITY_UNAVAILABLE$"):
            oauth.authenticate("code-1")


def test_live_user_oauth_owned_client_closes_idempotently() -> None:
    oauth = LiveUserOAuth(APP_ID, LIVE_SECRET, LIVE_REDIRECT)
    assert oauth._owns_client is True
    assert oauth._client.is_closed is False
    oauth.close()
    assert oauth._client.is_closed is True
    oauth.close()  # idempotent


def test_build_live_login_service_closes_owned_client_on_app_id_mismatch(
    app_settings: Settings,
) -> None:
    settings = _live_settings(app_settings, wps_app_id="WRONG_APP_ID")
    with pytest.raises(ValueError, match="mismatch"):
        build_live_login_service(
            wps_mode=settings.wps_mode,
            app_id=settings.wps_app_id,
            app_secret=settings.wps_app_secret.get_secret_value(),
            redirect_uri=settings.wps_redirect_uri,
        )


def test_build_live_login_service_rejects_mock_mode(app_settings: Settings) -> None:
    with pytest.raises(ValueError, match="WPS_MODE must be 'live'"):
        build_live_login_service(
            wps_mode=app_settings.wps_mode,
            app_id=APP_ID,
            app_secret=LIVE_SECRET,
            redirect_uri=LIVE_REDIRECT,
        )


# ---------------------------------------------------------------- LiveHttpxBindingClient


def test_segment_a_offline_guards_remain_strict() -> None:
    with (
        httpx2.Client(trust_env=False) as real_client,
        pytest.raises(ValueError, match="MockTransport"),
    ):
        HttpxBindingClient(client=real_client, max_body_bytes=1024)
    with (
        httpx2.Client(transport=httpx2.MockTransport(lambda _r: httpx2.Response(200))) as mock_cli,
        pytest.raises(WpsUsageError),
    ):
        build_wps_http_factory(
            wps_mode="live",
            client=mock_cli,
            base_url=LIVE_API_BASE,
            host_whitelist=frozenset({"openapi.wps.cn"}),
            allowed_ports=frozenset({443}),
            timeout=_timeout(),
            query_limits=_query_limits(),
            max_body_bytes=4096,
            signature_state=SignatureState.OFF,
            has_signer_capability=False,
        )


def test_live_http_factory_enforces_mode_whitelist_hooks_and_body_cap() -> None:
    captured_requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured_requests.append(request)
        return httpx2.Response(200, json={"code": 0, "data": {"sheets": []}})

    transport = httpx2.MockTransport(handler)
    with httpx2.Client(transport=transport) as client:
        with pytest.raises(WpsUsageError):
            build_wps_live_http_factory(
                wps_mode="mock",
                base_url=LIVE_API_BASE,
                host_whitelist=frozenset({"openapi.wps.cn"}),
                allowed_ports=frozenset({443}),
                timeout=_timeout(),
                query_limits=_query_limits(),
                max_body_bytes=4096,
                signature_state=SignatureState.OFF,
                has_signer_capability=False,
                client=client,
            )
        http_transport, binding = build_wps_live_http_factory(
            wps_mode="live",
            base_url=LIVE_API_BASE,
            host_whitelist=frozenset({"openapi.wps.cn"}),
            allowed_ports=frozenset({443}),
            timeout=_timeout(),
            query_limits=_query_limits(),
            max_body_bytes=4096,
            signature_state=SignatureState.OFF,
            has_signer_capability=False,
            client=client,
        )
        resp = http_transport.send(EtRequest(method="GET", path="/v7/sheets/file1/worksheets"))
        assert resp.status_code == 200
        assert resp.json_body == {"code": 0, "data": {"sheets": []}}
        # httpcore requires extensions["timeout"] to be a dict (not httpx2.Timeout).
        assert len(captured_requests) == 1
        req_timeout = captured_requests[0].extensions["timeout"]
        assert isinstance(req_timeout, dict)
        assert req_timeout == {"connect": 5.0, "read": 10.0, "write": 10.0, "pool": 5.0}

        # Borrowed client stays open on binding.close()
        binding.close()
        assert client.is_closed is False

        # Mutated event hook rejected before send (possibly_delivered=False).
        def hook(_r: httpx2.Request) -> None:
            return None

        client.event_hooks["request"].append(hook)
        with pytest.raises(WpsTransportError) as hook_err:
            http_transport.send(EtRequest(method="GET", path="/v7/sheets/file1/worksheets"))
        assert hook_err.value.possibly_delivered is False

    # Streaming body cap triggers possibly_delivered=True
    oversized = httpx2.MockTransport(lambda _r: httpx2.Response(200, content=b"a" * 100))
    with httpx2.Client(transport=oversized) as client:
        binding = LiveHttpxBindingClient(client=client, max_body_bytes=50)
        with pytest.raises(InjectedTransportError) as err:
            binding.send(
                "GET",
                LIVE_API_BASE + "/v7/sheets/file1/worksheets",
                query=(),
                headers={},
                timeout=_timeout(),
                follow_redirects=False,
            )
        assert err.value.possibly_delivered is True
        assert err.value.evidence_code is EvidenceCode.TRANSPORT

    # Network error maps conservatively to possibly_delivered=True
    def boom(_r: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("secret-host-detail")

    with httpx2.Client(transport=httpx2.MockTransport(boom)) as client:
        binding = LiveHttpxBindingClient(client=client, max_body_bytes=1024)
        with pytest.raises(InjectedTransportError) as err:
            binding.send(
                "GET",
                LIVE_API_BASE + "/v7/sheets/file1/worksheets",
                query=(),
                headers={},
                timeout=_timeout(),
                follow_redirects=False,
            )
        assert err.value.possibly_delivered is True
        assert err.value.evidence_code is EvidenceCode.CONNECTION_REFUSED


# --------------------------------------------------------------- create_app live wiring


def test_create_app_live_validation_failures(app_settings: Settings) -> None:
    with (
        httpx2.Client(transport=_make_oauth_transport()) as client,
        pytest.raises(ValueError, match="only supported when WPS_MODE=live"),
    ):
        create_app(app_settings, wps_oauth_client=client)

    live_settings = _live_settings(app_settings)
    with httpx2.Client(transport=_make_oauth_transport()) as fake_client:
        fake_oauth = LiveUserOAuth(APP_ID, LIVE_SECRET, LIVE_REDIRECT, client=fake_client)
        fake_login = LoginService(LoginConfig(LIVE_REDIRECT, LIVE_ORIGIN), fake_oauth)
        with pytest.raises(ValueError, match="only one login service"):
            create_app(live_settings, login_service=fake_login)

    bad_redirect = _live_settings(app_settings, wps_redirect_uri="http://inspect.example.test/auth")
    with pytest.raises(ValueError, match="invalid fixed login origin/callback"):
        create_app(bad_redirect)

    bad_app_id = _live_settings(app_settings, wps_app_id="OTHER_APP_ID")
    with pytest.raises(ValueError, match="mismatch"):
        create_app(bad_app_id)


def test_create_app_live_oauth_full_flow_and_readyz(app_settings: Settings) -> None:
    live_settings = _live_settings(app_settings)
    with httpx2.Client(transport=_make_oauth_transport()) as oauth_client:
        app = create_app(live_settings, wps_oauth_client=oauth_client)
        with TestClient(
            app,
            base_url=LIVE_ORIGIN,
            client=("127.0.0.1", 55000),
            follow_redirects=False,
        ) as client:
            ready = client.get("/readyz")
            assert ready.status_code == 200
            body = ready.json()
            assert body["external_calls_enabled"] is True
            assert body["integrations"]["wps"] == "live_oauth_configured"

            start = client.get("/auth/wps/start")
            assert start.status_code == 302
            state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
            assert "__Host-wps-login" in client.cookies

            callback = client.get("/auth/wps/callback", params={"state": state, "code": "ok-code"})
            assert callback.status_code == 303
            assert callback.headers["location"] == "/"
            assert "__Host-wps-session" in client.cookies

            me = client.get("/auth/wps/me")
            assert me.status_code == 200
            me_body = me.json()
            assert me_body["id"] == "live-user-1"
            assert me_body["company_id"] == COMPANY_ID
            csrf = me_body["csrf_token"]

            assert client.get("/api/v1/batches").status_code == 200

            bad_origin = client.post(
                "/api/v1/manual-scans",
                headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf},
            )
            assert bad_origin.status_code == 403
            assert bad_origin.json()["code"] == "ORIGIN_NOT_ALLOWED"

            good_origin = client.post(
                "/api/v1/manual-scans",
                headers={"Origin": LIVE_ORIGIN, "X-CSRF-Token": csrf},
            )
            # Reaches route content-type validation after passing AccessGuard & AuthGuard.
            assert good_origin.status_code == 415

            logout = client.post(
                "/auth/wps/logout",
                headers={"Origin": LIVE_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert logout.status_code == 204
            assert client.get("/auth/wps/me").status_code == 401


def test_create_app_prod_live_allows_proxy_peer_and_blocks_bad_host_origin(
    app_settings: Settings,
) -> None:
    prod_live = _live_settings(
        app_settings,
        app_env="prod",
        db_url="postgresql+psycopg://user:pass@db.internal:5432/inspection",
        redis_url="redis://redis.internal:6379/0",
    )
    with httpx2.Client(transport=_make_oauth_transport()) as oauth_client:
        app = create_app(prod_live, wps_oauth_client=oauth_client)
        access_items = [m for m in app.user_middleware if m.cls is AccessGuard]
        assert len(access_items) == 1
        kwargs = access_items[0].kwargs
        assert kwargs["require_loopback_peer"] is False
        assert kwargs["allowed_hosts"] == ALLOWED_HOSTS | {LIVE_HOST}
        assert kwargs["allowed_origins"] == {LIVE_ORIGIN}

        # Confirm AccessGuard behavior directly against a non-loopback proxy peer.
        ok = check_access(
            {"headers": [(b"host", LIVE_HOST.encode())], "client": ("172.18.0.2", 44321)},
            allowed_hosts=kwargs["allowed_hosts"],
            allowed_origins=kwargs["allowed_origins"],
            require_loopback_peer=kwargs["require_loopback_peer"],
        )
        assert ok is None

        bad_host = check_access(
            {"headers": [(b"host", b"evil.example")], "client": ("172.18.0.2", 44321)},
            allowed_hosts=kwargs["allowed_hosts"],
            allowed_origins=kwargs["allowed_origins"],
            require_loopback_peer=kwargs["require_loopback_peer"],
        )
        assert bad_host is not None and bad_host[0] == 400 and bad_host[1] == "HOST_NOT_ALLOWED"

        bad_origin = check_access(
            {
                "headers": [
                    (b"host", LIVE_HOST.encode()),
                    (b"origin", b"https://evil.example"),
                ],
                "client": ("172.18.0.2", 44321),
            },
            allowed_hosts=kwargs["allowed_hosts"],
            allowed_origins=kwargs["allowed_origins"],
            require_loopback_peer=kwargs["require_loopback_peer"],
        )
        assert (
            bad_origin is not None
            and bad_origin[0] == 403
            and bad_origin[1] == "ORIGIN_NOT_ALLOWED"
        )
