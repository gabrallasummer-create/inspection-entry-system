"""Offline wire contracts; socketpair is local Unix IPC, never WPS network."""

import socket
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest

from src.adapters.wps.local_readonly_setup import (
    MAX_BODY,
    SCOPE,
    TOKEN_URL,
    LocalSetup,
    SetupFailure,
    handler_for,
)

FIXTURE_KEY = "synthetic-app-key"
FIXTURE_CODE = "synthetic-code"
FIXTURE_TOKEN = "synthetic-token"
TOKEN = {"access_token": FIXTURE_TOKEN, "expires_in": 7200, "token_type": "Bearer"}


def start(setup):
    return setup.start({"csrf": [setup.csrf], "app_id": ["AKSYNTHETIC"], "app_key": [FIXTURE_KEY]})


def callback(setup):
    return {"state": [setup.state], "code": [FIXTURE_CODE]}


def wire(setup, client, method, path, body=b"", extra=None):
    headers = {"Host": urlsplit(setup.origin).netloc, "Connection": "close"}
    if method == "POST":
        headers.update(
            {
                "Origin": setup.origin,
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": str(len(body)),
            }
        )
    headers.update(extra or {})
    request = (
        f"{method} {path} HTTP/1.1\r\n"
        + "".join(f"{key}: {value}\r\n" for key, value in headers.items())
        + "\r\n"
    ).encode() + body
    left, right = socket.socketpair()
    errors = []

    def serve():
        with right:
            try:
                handler_for(setup, client)(right, ("127.0.0.1", 1), SimpleNamespace())
            except Exception as exc:
                errors.append(type(exc).__name__)

    thread = threading.Thread(target=serve)
    thread.start()
    with left:
        left.settimeout(5)
        left.sendall(request)
        data = bytearray()
        while chunk := left.recv(65536):
            data.extend(chunk)
    thread.join(5)
    assert not thread.is_alive() and errors == []
    return bytes(data)


def test_exact_scope_one_attempt_and_no_secret_repr():
    setup = LocalSetup()
    url = start(setup)
    assert urlsplit(url).netloc == "openapi.wps.cn"
    assert parse_qs(urlsplit(url).query) == {
        "client_id": ["AKSYNTHETIC"],
        "response_type": ["code"],
        "redirect_uri": [setup.redirect_uri],
        "scope": [SCOPE],
        "state": [setup.state],
    }
    assert FIXTURE_KEY not in url and FIXTURE_KEY not in repr(setup)
    with pytest.raises(SetupFailure):
        start(setup)


def test_token_exchange_exact_request_no_cookie_auth_or_redirect_following():
    setup = LocalSetup()
    start(setup)
    calls = []

    def transport(request):
        calls.append(request)
        assert str(request.url) == TOKEN_URL and request.method == "POST"
        assert parse_qs(request.content.decode()) == {
            "grant_type": ["authorization_code"],
            "client_id": ["AKSYNTHETIC"],
            "client_secret": [FIXTURE_KEY],
            "code": [FIXTURE_CODE],
            "redirect_uri": [setup.redirect_uri],
        }
        assert "cookie" not in request.headers and "authorization" not in request.headers
        assert "x-injected" not in request.headers
        assert not any(key.lower().startswith("x-kso-") for key in request.headers)
        assert request.extensions["timeout"] == {
            key: 10 for key in ("connect", "read", "write", "pool")
        }
        return httpx2.Response(200, json=TOKEN)

    with httpx2.Client(transport=httpx2.MockTransport(transport), trust_env=False) as client:
        client.cookies.set("bad", "bad")
        client.headers["x-injected"] = "bad"
        client.auth = ("bad", "bad")
        setup.finish(callback(setup), client)
        assert setup.phase == "authorized" and setup._secret == ""
        with pytest.raises(SetupFailure):
            setup.finish(callback(setup), client)
    assert len(calls) == 1
    setup.clear()
    assert setup._token == "" and setup.client_id == "" and not setup.alive()


@pytest.mark.parametrize("query", [{"state": ["wrong"], "code": ["x"]}, {"code": ["x"]}])
def test_wrong_state_never_uses_or_consumes_secret(query):
    setup = LocalSetup()
    start(setup)
    with (
        httpx2.Client(transport=httpx2.MockTransport(lambda _: pytest.fail("network"))) as client,
        pytest.raises(SetupFailure),
    ):
        setup.finish(query, client)
    assert setup.phase == "authorizing" and setup._secret == FIXTURE_KEY


def test_matching_state_denial_clears_secret_and_consumes_attempt():
    setup = LocalSetup()
    start(setup)
    with (
        httpx2.Client(transport=httpx2.MockTransport(lambda _: pytest.fail("network"))) as client,
        pytest.raises(SetupFailure),
    ):
        setup.finish({"state": [setup.state], "error": ["access_denied"]}, client)
    assert setup.phase == "failed" and setup._secret == ""


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(302, headers={"location": "https://untrusted.invalid"}),
        httpx2.Response(200, content=b"x" * (MAX_BODY + 1)),
        httpx2.Response(200, content=b'{"access_token":"a","access_token":"b"}'),
        httpx2.Response(200, json={**TOKEN, "expires_in": True}),
        httpx2.Response(200, json={**TOKEN, "expires_in": 7201}),
        httpx2.Response(200, json={**TOKEN, "access_token": "bad\nvalue"}),
        httpx2.Response(200, json={**TOKEN, "token_type": "other"}),
        httpx2.Response(200, json={**TOKEN, "code": False}),
        httpx2.Response(200, json={**TOKEN, "error": "denied"}),
    ],
)
def test_bad_token_response_fails_closed_and_discards_secret(response):
    setup = LocalSetup()
    start(setup)
    calls = []

    def transport(request):
        calls.append(request)
        return response

    with (
        httpx2.Client(transport=httpx2.MockTransport(transport)) as client,
        pytest.raises(SetupFailure, match="^WPS_LOCAL_SETUP_FAILED$"),
    ):
        setup.finish(callback(setup), client)
    assert len(calls) == 1 and setup.phase == "failed" and setup._secret == setup._token == ""


def test_loopback_form_origin_and_clean_callback_wire(capsys):
    setup = LocalSetup()
    with httpx2.Client(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=TOKEN))
    ) as client:
        page = wire(setup, client, "GET", setup.entry_path)
        assert b"200 OK" in page and b'type="password"' in page
        assert b"no-store" in page and b"frame-ancestors 'none'" in page
        assert b"Referrer-Policy: same-origin" in page
        body = urlencode(
            {"csrf": setup.csrf, "app_id": "AKSYNTHETIC", "app_key": FIXTURE_KEY}
        ).encode()
        forbidden = wire(
            setup, client, "POST", setup.entry_path, body, {"Origin": "https://bad.invalid"}
        )
        assert b"403 Forbidden" in forbidden and setup.phase == "ready"
        null_origin = wire(setup, client, "POST", setup.entry_path, body, {"Origin": "null"})
        assert b"403 Forbidden" in null_origin and setup.phase == "ready"
        submitted = wire(setup, client, "POST", setup.entry_path, body)
        assert b"200 OK" in submitted and b"openapi.wps.cn/oauth2/auth" in submitted
        assert FIXTURE_KEY.encode() not in submitted
        query = urlencode({"state": setup.state, "code": FIXTURE_CODE})
        completed = wire(setup, client, "GET", "/wps/callback?" + query)
        assert b"303 See Other" in completed and b"/result" in completed
        assert FIXTURE_CODE.encode() not in completed and FIXTURE_TOKEN.encode() not in completed
        result = wire(setup, client, "GET", setup.entry_path + "/result")
        assert "尚未读取或写入任何表格".encode() in result
        assert FIXTURE_TOKEN.encode() not in result
    assert capsys.readouterr().out == capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "extra",
    [{"Host": "evil.invalid"}, {"Transfer-Encoding": "chunked"}, {"Content-Length": "17000"}],
)
def test_request_boundaries(extra):
    setup = LocalSetup()
    with httpx2.Client(transport=httpx2.MockTransport(lambda _: pytest.fail("network"))) as client:
        response = wire(setup, client, "POST", setup.entry_path, b"x=y", extra)
    assert b"403 Forbidden" in response or b"400 Bad Request" in response
    assert setup.phase == "ready"


def test_expiry_and_ambiguous_form_rejected():
    setup = LocalSetup()
    with pytest.raises(SetupFailure):
        setup.start({"csrf": [setup.csrf, setup.csrf], "app_id": ["A"], "app_key": ["K"]})
    setup.deadline = 0
    with pytest.raises(SetupFailure):
        start(setup)
    with httpx2.Client(transport=httpx2.MockTransport(lambda _: pytest.fail("network"))) as client:
        assert b"403 Forbidden" in wire(setup, client, "GET", setup.entry_path)


def test_write_scope_is_opt_in_and_bound_to_verified_workbook():
    from src.adapters.wps.local_readonly_setup import WRITE_SCOPE
    from src.adapters.wps.readonly_headers import FILE_ID
    from src.adapters.wps.readonly_worksheets import VerifiedTarget

    with pytest.raises(SetupFailure):
        LocalSetup(request_write_scope=True)
    with pytest.raises(SetupFailure):
        LocalSetup(target=VerifiedTarget("other", "fixture"), request_write_scope=True)

    setup = LocalSetup(target=VerifiedTarget(FILE_ID, "fixture"), request_write_scope=True)
    with httpx2.Client() as client:
        page = wire(setup, client, "GET", setup.entry_path)
    assert "确认读写授权".encode() in page
    assert parse_qs(urlsplit(start(setup)).query)["scope"] == [WRITE_SCOPE]


@pytest.mark.parametrize("headers_ok", [False, True])
def test_explicit_append_waits_for_header_verification(tmp_path, monkeypatch, headers_ok):
    from src.adapters.wps import local_readonly_setup as local
    from src.adapters.wps.readonly_worksheets import VerifiedTarget

    target = VerifiedTarget(local.FILE_ID, "fixture")
    attempt = tmp_path / "attempt"
    calls = []

    def setup_headers(*args):
        calls.append("headers")
        if not headers_ok:
            raise SetupFailure()

    def probe(_client, workbook, token, _metadata, ledger):
        assert workbook == target and token == FIXTURE_TOKEN and ledger == attempt
        calls.append("append")
        return 42, "expected_value"

    monkeypatch.setattr(local, "read_metadata", lambda *_args: ())
    monkeypatch.setattr(local, "verify_headers", setup_headers)
    monkeypatch.setattr(local, "probe_append", probe)
    monkeypatch.setattr(local.time, "sleep", lambda _: None)
    for kwargs in ({"check_headers": True}, {"request_write_scope": True}):
        with pytest.raises(SetupFailure):
            LocalSetup(target=target, append_attempt=attempt, **kwargs)

    setup = LocalSetup(
        target=target, check_headers=True, request_write_scope=True, append_attempt=attempt
    )
    with httpx2.Client(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=TOKEN))
    ) as client:
        page = wire(setup, client, "GET", setup.entry_path)
        assert local.MARKER.encode() in page and local.SHEET_NAME.encode() in page
        assert "追加一条合成记录并回读".encode() in page
        assert parse_qs(urlsplit(start(setup)).query)["scope"] == [local.WRITE_SCOPE]
        if headers_ok:
            setup.finish(callback(setup), client)
        else:
            with pytest.raises(SetupFailure):
                setup.finish(callback(setup), client)
            assert setup.phase == "headers_failed"
        result = wire(setup, client, "GET", setup.entry_path + "/result")
        assert ("合成记录追加回读通过".encode() in result) is headers_ok
        assert FIXTURE_TOKEN.encode() not in result
        with pytest.raises(SetupFailure):
            setup.finish(callback(setup), client)
    assert calls == (["headers", "append"] if headers_ok else ["headers"])


def test_identity_date_mode_requires_fixed_target_read_scope_and_headers(tmp_path):
    from src.adapters.wps.readonly_headers import FILE_ID
    from src.adapters.wps.readonly_worksheets import VerifiedTarget

    target = VerifiedTarget(FILE_ID, "fixture")
    for kwargs in (
        {},
        {"target": target, "request_write_scope": True},
        {"target": target, "check_headers": True, "request_write_scope": True},
        {
            "target": target,
            "check_headers": True,
            "request_write_scope": True,
            "append_attempt": tmp_path / "attempt",
        },
    ):
        with pytest.raises(SetupFailure):
            LocalSetup(verify_identity_date=True, **kwargs)
    setup = LocalSetup(target=target, check_headers=True, verify_identity_date=True)
    assert setup.scope == "kso.sheets.read"
    assert setup.append_attempt is None
    with httpx2.Client(transport=httpx2.MockTransport(lambda _: pytest.fail("network"))) as client:
        page = wire(setup, client, "GET", setup.entry_path)
    assert "该模式不会追加".encode() in page
    assert parse_qs(urlsplit(start(setup)).query)["scope"] == [SCOPE]


def test_identity_date_mode_executes_only_after_auth_and_header_checks(monkeypatch):
    from src.adapters.wps import local_readonly_setup as module
    from src.adapters.wps.identity_date_live_probe import ProbeResult
    from src.adapters.wps.identity_date_probe_candidate import Observation
    from src.adapters.wps.readonly_headers import FILE_ID
    from src.adapters.wps.readonly_worksheets import VerifiedTarget

    target = VerifiedTarget(FILE_ID, "fixture")
    setup = LocalSetup(target=target, check_headers=True, verify_identity_date=True)
    calls = []
    monkeypatch.setattr(module, "read_metadata", lambda *args: calls.append("metadata") or ())
    monkeypatch.setattr(module, "verify_headers", lambda *args: calls.append("headers"))
    monkeypatch.setattr(
        module,
        "probe_identity_date",
        lambda *args: calls.append("probe") or ProbeResult(Observation.INCOMPLETE, False),
    )
    start(setup)
    with httpx2.Client(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=TOKEN))
    ) as client:
        setup.finish(callback(setup), client)
    assert calls == ["metadata", "headers", "probe"]
    assert setup.phase == "identity_date_observed"
    assert setup._secret == setup._token == ""
    assert FIXTURE_KEY not in repr(setup) and FIXTURE_TOKEN not in repr(setup)
