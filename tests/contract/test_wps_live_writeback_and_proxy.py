"""Contract tests for PR #12: WPS v7 tenant alias, reverse proxy templates, and live ET writes."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config.settings import Settings
from src.adapters.wps.errors import (
    TransportCode,
    WpsCapabilityUnverified,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.live_et_write_adapter import (
    LiveEtWriteTarget,
    build_live_et_write_adapter,
)
from src.adapters.wps.live_user_oauth import WPS_V7_COMPANY_ID, LiveUserOAuth
from src.adapters.wps.ports import VIA_RANGE_WRITE, Cell, SyncStatus, Worksheet
from src.adapters.wps.ratelimit import TokenBucket
from src.adapters.wps.sync_log import create_wps_sync_tables
from src.adapters.wps.user_oauth import TOKEN_URL, USER_URL
from src.api.main import create_app
from src.application.wps_confirmation_gate import DeniedConfirmationGate, GateQuery
from src.application.wps_confirmation_record import VerificationResult
from src.application.wps_live_write_assembly import build_wps_live_write_service
from src.application.wps_login import APP_ID, COMPANY_ID
from src.application.wps_sync_service import CandidateSpec, RunPointer, SyncRequest

ROOT = Path(__file__).resolve().parents[2]
LIVE_ORIGIN = "https://inspect.example.test"
LIVE_REDIRECT = LIVE_ORIGIN + "/auth/wps/callback"
LIVE_SECRET = "fixture-live-secret"
BEARER_TOKEN = "wps-live-bearer-sentinel"
FILE_ID = "file_test_123"
SHEET_ID = "1"


def _make_limiter() -> TokenBucket:
    clock_val = [0.0]
    waits: list[float] = []

    def sleeper(dt: float) -> None:
        waits.append(dt)
        clock_val[0] += dt

    return TokenBucket(rate=100.0, capacity=100.0, clock=lambda: clock_val[0], sleeper=sleeper)


def _live_settings(app_settings: Settings) -> Settings:
    data = app_settings.model_dump()
    data.update(
        {
            "wps_mode": "live",
            "wps_app_id": APP_ID,
            "wps_app_secret": LIVE_SECRET,
            "wps_redirect_uri": LIVE_REDIRECT,
        }
    )
    return Settings(**data)


def _oauth_transport(company_id: str) -> httpx2.MockTransport:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == TOKEN_URL:
            return httpx2.Response(
                200,
                json={
                    "access_token": BEARER_TOKEN,
                    "expires_in": 7200,
                    "token_type": "bearer",
                },
            )
        if str(request.url) == USER_URL:
            return httpx2.Response(
                200,
                json={
                    "code": 0,
                    "msg": "操作成功",
                    "data": {
                        "company_id": company_id,
                        "id": "v7-user-01",
                        "user_name": "测试员",
                        "avatar": "",
                        "ex_user_id": "",
                    },
                },
            )
        return httpx2.Response(404)

    return httpx2.MockTransport(handler)


# --------------------------------------------------------------- v7 company_id alias


@pytest.mark.parametrize("raw_company_id", [WPS_V7_COMPANY_ID, COMPANY_ID])
def test_live_oauth_normalizes_verified_v7_company_id_and_audits_login(
    app_settings: Settings, raw_company_id: str
) -> None:
    live_settings = _live_settings(app_settings)
    with httpx2.Client(transport=_oauth_transport(raw_company_id)) as oauth_client:
        app = create_app(live_settings, wps_oauth_client=oauth_client)
        with TestClient(
            app,
            base_url=LIVE_ORIGIN,
            client=("127.0.0.1", 55001),
            follow_redirects=False,
        ) as client:
            start = client.get("/auth/wps/start")
            assert start.status_code == 302
            state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
            cb = client.get("/auth/wps/callback", params={"state": state, "code": "code-ok"})
            assert cb.status_code == 303
            me = client.get("/auth/wps/me")
            assert me.status_code == 200
            assert me.json()["company_id"] == COMPANY_ID
            assert me.json()["id"] == "v7-user-01"
            assert client.get("/api/v1/batches").status_code == 200
            logs = client.get("/api/v1/audit-logs")
            assert logs.status_code == 200
            assert any(
                item["event_type"] == "login" and item["after"] == {"action": "signed_in"}
                for item in logs.json()["items"]
            )


@pytest.mark.parametrize("bad_company_id", ["OTHER_CORP", ""])
def test_live_oauth_still_rejects_unregistered_company_id(
    app_settings: Settings, bad_company_id: str
) -> None:
    live_settings = _live_settings(app_settings)
    with httpx2.Client(transport=_oauth_transport(bad_company_id)) as oauth_client:
        app = create_app(live_settings, wps_oauth_client=oauth_client)
        with TestClient(
            app,
            base_url=LIVE_ORIGIN,
            client=("127.0.0.1", 55002),
            follow_redirects=False,
        ) as client:
            start = client.get("/auth/wps/start")
            state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
            cb = client.get("/auth/wps/callback", params={"state": state, "code": "code-bad"})
            assert cb.status_code == 400
            assert cb.json() == {"error": "LOGIN_REJECTED"}


def test_live_user_oauth_raw_company_id_preserved_without_alias() -> None:
    with httpx2.Client(transport=_oauth_transport(WPS_V7_COMPANY_ID)) as client:
        oauth = LiveUserOAuth(APP_ID, LIVE_SECRET, LIVE_REDIRECT, client=client)
        identity = oauth.authenticate("code-raw")
        assert identity.company_id == WPS_V7_COMPANY_ID


# --------------------------------------------------------------- LiveEtWriteAdapter


def test_live_et_write_adapter_enforces_mode_allowlist_and_capabilities() -> None:
    target = LiveEtWriteTarget(file_id=FILE_ID, sheet_id=SHEET_ID, column_indices=(3, 4, 13))
    with httpx2.Client(transport=httpx2.MockTransport(lambda _r: httpx2.Response(200))) as client:
        with pytest.raises(WpsUsageError):
            build_live_et_write_adapter(
                wps_mode="mock",
                targets=[target],
                token_provider=lambda: BEARER_TOKEN,
                limiter=_make_limiter(),
                client=client,
            )
        with pytest.raises(ValueError):
            build_live_et_write_adapter(
                wps_mode="live",
                targets=[target],
                token_provider=lambda: BEARER_TOKEN,
                limiter=_make_limiter(),
                base_url="http://openapi.wps.cn",
                client=client,
            )
        adapter = build_live_et_write_adapter(
            wps_mode="live",
            targets=[target],
            token_provider=lambda: BEARER_TOKEN,
            limiter=_make_limiter(),
            client=client,
        )
        assert repr(adapter) == "LiveEtWriteAdapter(<redacted>)"
        assert BEARER_TOKEN not in repr(adapter)
        with pytest.raises(WpsUsageError):
            adapter.list_worksheets("unapproved-file")
        with pytest.raises(WpsUsageError):
            adapter.find_rows(FILE_ID, "999", "all")
        with pytest.raises(WpsCapabilityUnverified) as cap_err:
            adapter.update_rows(FILE_ID, SHEET_ID, "row-1", [["a", "b", "c"]])
        assert cap_err.value.disposition == SyncStatus.UNRESOLVED
        with pytest.raises(WpsUsageError):
            adapter.append_rows(FILE_ID, SHEET_ID, [["only-two", "cols"]])


def test_live_et_write_adapter_roundtrip_and_conservative_errors() -> None:
    seen: list[tuple[str, str, str | None, str | None]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                request.headers.get("authorization"),
                request.content.decode("utf-8") if request.content else None,
            )
        )
        if request.url.path.endswith("/worksheets"):
            return httpx2.Response(
                200,
                json={"code": 0, "data": {"sheets": [{"sheet_id": 1, "name": "Sheet1"}]}},
            )
        if request.url.path.endswith("/range_data"):
            return httpx2.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "range_data": [
                            {
                                "row_from": 622,
                                "row_to": 622,
                                "col_from": 3,
                                "col_to": 3,
                                "original_cell_value": "PKG-1",
                                "cell_text": "PKG-1",
                            },
                            {
                                "row_from": 622,
                                "row_to": 622,
                                "col_from": 4,
                                "col_to": 4,
                                "original_cell_value": "BAT-1",
                                "cell_text": "BAT-1",
                            },
                            {
                                "row_from": 622,
                                "row_to": 622,
                                "col_from": 13,
                                "col_to": 13,
                                "original_cell_value": "10",
                                "cell_text": "10",
                            },
                        ]
                    },
                },
            )
        if request.url.path.endswith("/rows") and request.method == "POST":
            return httpx2.Response(200, json={"code": 0, "data": {"row": 622}})
        return httpx2.Response(404)

    target = LiveEtWriteTarget(file_id=FILE_ID, sheet_id=SHEET_ID, column_indices=(3, 4, 13))
    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        adapter = build_live_et_write_adapter(
            wps_mode="live",
            targets=[target],
            token_provider=lambda: BEARER_TOKEN,
            limiter=_make_limiter(),
            client=client,
        )
        assert adapter.list_worksheets(FILE_ID) == (Worksheet(sheet_id="1", name="Sheet1"),)
        cells = adapter.find_rows(FILE_ID, SHEET_ID, "index:622")
        assert cells == (
            Cell(row=622, col=0, value="PKG-1", display="PKG-1"),
            Cell(row=622, col=1, value="BAT-1", display="BAT-1"),
            Cell(row=622, col=2, value="10", display="10"),
        )
        receipt = adapter.append_rows(FILE_ID, SHEET_ID, [["PKG-1", "BAT-1", "10"]])
        assert receipt.via == VIA_RANGE_WRITE
        assert receipt.target_locator == "index:622"
        assert receipt.written_values == ("PKG-1", "BAT-1", "10")
        assert seen[-1][0] == "POST"
        assert seen[-1][2] == f"Bearer {BEARER_TOKEN}"
        sent_payload = json.loads(seen[-1][3] or "{}")
        assert sent_payload["range_data"] == [
            {"col": 3, "op_type": "cell_operation_type_formula", "formula": "PKG-1"},
            {"col": 4, "op_type": "cell_operation_type_formula", "formula": "BAT-1"},
            {"col": 13, "op_type": "cell_operation_type_formula", "formula": "10"},
        ]

    # Timeout / 500 during write must report possibly_delivered=True and hide token.
    def boom(_r: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout(f"timeout carrying {BEARER_TOKEN}")

    with httpx2.Client(transport=httpx2.MockTransport(boom)) as client:
        adapter = build_live_et_write_adapter(
            wps_mode="live",
            targets=[target],
            token_provider=lambda: BEARER_TOKEN,
            limiter=_make_limiter(),
            client=client,
        )
        with pytest.raises(WpsTransportError) as err:
            adapter.append_rows(FILE_ID, SHEET_ID, [["PKG-1", "BAT-1", "10"]])
        assert err.value.transport_code is TransportCode.TIMEOUT
        assert err.value.possibly_delivered is True
        assert BEARER_TOKEN not in str(err.value)

    with httpx2.Client(
        transport=httpx2.MockTransport(lambda _r: httpx2.Response(401, text="bad token"))
    ) as client:
        adapter = build_live_et_write_adapter(
            wps_mode="live",
            targets=[target],
            token_provider=lambda: BEARER_TOKEN,
            limiter=_make_limiter(),
            client=client,
        )
        with pytest.raises(WpsSyncError):
            adapter.list_worksheets(FILE_ID)


# --------------------------------------------------------------- build_wps_live_write_service


class _StaticRunPointer:
    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        return (
            RunPointer(
                judgment_run_id="run-1",
                input_digest="digest-1",
                status="completed",
                record_count=1,
                is_current=True,
            ),
        )


class _AllowGate:
    def verify(self, *, query: GateQuery, now: datetime) -> VerificationResult:
        return VerificationResult(True, "conf-ref-1", None, "approved")


class _CounterProbe:
    def __init__(self, rows: list[list[str]], writes: list[int]) -> None:
        self._rows = rows
        self._writes = writes

    def write_call_count(self) -> int:
        return self._writes[0]

    def row_count(self) -> int:
        return len(self._rows)


def test_build_wps_live_write_service_gate_and_idempotent_append(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'live_sync.db'}")
    create_wps_sync_tables(engine)
    factory = sessionmaker(bind=engine, future=True)
    target = LiveEtWriteTarget(file_id=FILE_ID, sheet_id=SHEET_ID, column_indices=(3, 4, 13))

    stored_rows: list[list[str]] = []
    write_calls = [0]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/worksheets"):
            return httpx2.Response(
                200, json={"code": 0, "data": {"sheets": [{"sheet_id": 1, "name": "Sheet1"}]}}
            )
        if request.url.path.endswith("/rows") and request.method == "POST":
            write_calls[0] += 1
            body = json.loads(request.content.decode("utf-8"))
            stored_rows.append([item["formula"] for item in body["range_data"]])
            return httpx2.Response(200, json={"code": 0, "data": {"row": len(stored_rows) + 1}})
        if request.url.path.endswith("/range_data"):
            entries = []
            for idx, row in enumerate(stored_rows, start=2):
                for col_id, val in zip((3, 4, 13), row, strict=True):
                    entries.append(
                        {
                            "row_from": idx,
                            "row_to": idx,
                            "col_from": col_id,
                            "col_to": col_id,
                            "original_cell_value": val,
                            "cell_text": val,
                        }
                    )
            return httpx2.Response(200, json={"code": 0, "data": {"range_data": entries}})
        return httpx2.Response(404)

    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    request = SyncRequest(
        batch_id="batch-1",
        platform="wps365",
        principal_id="app-1",
        file_id=FILE_ID,
        file_token=None,
        sheet_id=SHEET_ID,
        record_key="rec-1",
        op_kind="append",
        operation_discriminator="v1",
        values={"c_batch": "BAT-1", "c_pkg": "PKG-1", "c_val": "10"},
        mapping_version="map-v1",
        candidate=CandidateSpec(batch_column="c_batch", package_column="c_pkg"),
        requires_human_confirmation=True,
    )

    try:
        with (
            httpx2.Client(transport=httpx2.MockTransport(handler)) as client,
            factory() as session,
        ):
            adapter = build_live_et_write_adapter(
                wps_mode="live",
                targets=[target],
                token_provider=lambda: BEARER_TOKEN,
                limiter=_make_limiter(),
                client=client,
            )
            probe = _CounterProbe(stored_rows, write_calls)

            # Fail closed when mode != live or confirmation_gate is missing.
            with pytest.raises(WpsUsageError):
                build_wps_live_write_service(
                    wps_mode="mock",
                    session=session,
                    adapter=adapter,
                    run_pointer=_StaticRunPointer(),
                    probe=probe,
                    clock=lambda: now,
                    confirmation_gate=_AllowGate(),
                )
            with pytest.raises(WpsUsageError):
                build_wps_live_write_service(
                    wps_mode="live",
                    session=session,
                    adapter=adapter,
                    run_pointer=_StaticRunPointer(),
                    probe=probe,
                    clock=lambda: now,
                    confirmation_gate=None,
                )

            # Denied gate blocks before any POST /rows.
            denied_svc = build_wps_live_write_service(
                wps_mode="live",
                session=session,
                adapter=adapter,
                run_pointer=_StaticRunPointer(),
                probe=probe,
                clock=lambda: now,
                confirmation_gate=DeniedConfirmationGate(),
            )
            blocked = denied_svc.new_sync(request)
            assert blocked.status is SyncStatus.BLOCKED_NOT_CONFIRMED
            assert write_calls[0] == 0

            # Approved gate writes once and verifies readback; replay performs 0 extra writes.
            svc = build_wps_live_write_service(
                wps_mode="live",
                session=session,
                adapter=adapter,
                run_pointer=_StaticRunPointer(),
                probe=probe,
                clock=lambda: now,
                confirmation_gate=_AllowGate(),
            )
            first = svc.new_sync(request)
            assert first.status is SyncStatus.CONFIRMED_WRITTEN
            assert write_calls[0] == 1
            assert len(stored_rows) == 1

            replay = svc.new_sync(request)
            assert replay.status is SyncStatus.CONFIRMED_WRITTEN
            assert write_calls[0] == 1
    finally:
        engine.dispose()


# --------------------------------------------------------------- Reverse proxy templates


def test_reverse_proxy_templates_suppress_oauth_query_logging() -> None:
    nginx_conf = (ROOT / "deploy/proxy/nginx.conf.template").read_text(encoding="utf-8")
    assert "log_format x20_no_query" in nginx_conf
    assert "$uri" in nginx_conf
    active_lines = [
        line
        for line in nginx_conf.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    for line in active_lines:
        if "log_format" in line:
            assert "$request_uri" not in line
            assert "$args" not in line
            assert '"$request"' not in line
    assert "TLSv1.2 TLSv1.3" in nginx_conf
    assert "proxy_set_header Host $http_host;" in nginx_conf
    assert "Strict-Transport-Security" in nginx_conf
    assert 'Referrer-Policy "no-referrer"' in nginx_conf
    assert "proxy_buffering off;" in nginx_conf

    caddyfile = (ROOT / "deploy/proxy/Caddyfile.template").read_text(encoding="utf-8")
    assert "query {" in caddyfile
    assert "request>headers>Cookie delete" in caddyfile
    assert "request>headers>Authorization delete" in caddyfile
    assert "reverse_proxy app:8000" in caddyfile
    assert "Strict-Transport-Security" in caddyfile
    assert 'Referrer-Policy "no-referrer"' in caddyfile

    compose_proxy = (ROOT / "deploy/proxy/docker-compose.proxy.yml").read_text(encoding="utf-8")
    assert 'profiles: ["nginx"]' in compose_proxy
    assert 'profiles: ["caddy"]' in compose_proxy
    assert "- private" in compose_proxy
    assert "proxy-nginx:" in compose_proxy
    assert "proxy-caddy:" in compose_proxy
