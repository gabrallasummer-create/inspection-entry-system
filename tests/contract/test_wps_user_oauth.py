"""Offline exact-protocol, malformed-response and client-boundary contracts."""

import json
from urllib.parse import parse_qs

import httpx2
import pytest

from src.adapters.wps.user_oauth import (
    MAX_BODY,
    TOKEN_URL,
    USER_URL,
    MockUserOAuth,
    OAuthFailure,
    UserIdentity,
)

REDIRECT = "https://inspection.example.test/auth/wps/callback"
TOKEN = {"access_token": "fixture-token-SECRET", "token_type": "Bearer", "expires_in": 7200}
USER = {"code": 0, "data": {"company_id": "900000009", "id": "fixture-user"}}


def make(handler):
    client = httpx2.Client(transport=httpx2.MockTransport(handler), trust_env=False)
    return MockUserOAuth(client, "WPS_DEMO_APP_ID", "fixture-key-SECRET", REDIRECT)


def test_exact_wire_and_no_default_pollution():
    seen = []

    def handler(req):
        seen.append(req)
        assert req.extensions["timeout"] == {k: 5.0 for k in ("connect", "read", "write", "pool")}
        assert not any(k.lower().startswith("x-kso-") for k in req.headers)
        assert "x-injected" not in req.headers
        assert "cookie" not in req.headers
        if req.method == "POST":
            assert str(req.url) == TOKEN_URL
            assert req.headers["content-type"] == "application/x-www-form-urlencoded"
            assert parse_qs(req.content.decode()) == {
                "grant_type": ["authorization_code"],
                "client_id": ["WPS_DEMO_APP_ID"],
                "client_secret": ["fixture-key-SECRET"],
                "code": ["code +/&"],
                "redirect_uri": [REDIRECT],
            }
            assert "authorization" not in req.headers
            return httpx2.Response(200, json=TOKEN)
        assert str(req.url) == USER_URL and req.method == "GET"
        assert req.headers["authorization"] == "Bearer fixture-token-SECRET"
        return httpx2.Response(200, json=USER)

    adapter = make(handler)
    adapter.client.headers["x-injected"] = "bad"
    adapter.client.cookies.set("fixture", "bad")
    adapter.client.auth = ("fixture", "bad")
    try:
        assert adapter.authenticate("code +/&") == UserIdentity("900000009", "fixture-user")
        assert len(seen) == 2
        assert not adapter.client.is_closed
        assert "SECRET" not in repr(adapter)
    finally:
        adapter.client.close()


@pytest.mark.parametrize(
    "response",
    [
        {},
        [],
        {**TOKEN, "error": "denied"},
        {**TOKEN, "code": 42},
        {**TOKEN, "code": False},
        {**TOKEN, "access_token": ""},
        {**TOKEN, "access_token": "bad\r\nvalue"},
        {**TOKEN, "access_token": "非ASCII-token"},
        {**TOKEN, "expires_in": True},
        {**TOKEN, "expires_in": 0},
        {**TOKEN, "expires_in": -1},
        {**TOKEN, "expires_in": float("nan")},
        {**TOKEN, "expires_in": float("inf")},
        {**TOKEN, "expires_in": "7200"},
        {**TOKEN, "expires_in": 10**1000},
        {**TOKEN, "token_type": "other"},
        {k: v for k, v in TOKEN.items() if k != "token_type"},
    ],
)
def test_invalid_token_stops_before_user_call(response):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx2.Response(200, content=json.dumps(response).encode())

    a = make(handler)
    try:
        with pytest.raises(OAuthFailure, match="^WPS_IDENTITY_UNAVAILABLE$"):
            a.authenticate("fixture-code")
        assert len(calls) == 1
    finally:
        a.client.close()


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"code": False, "data": USER["data"]},
        {**USER, "code": 1},
        {**USER, "data": []},
        {"code": 0, "data": {"company_id": "", "id": "x"}},
        {"code": 0, "data": {"company_id": "900000009", "id": 7}},
        {"code": 0, "data": {"id": "x"}},
    ],
)
def test_invalid_identity_is_rejected(response):
    a = make(lambda r: httpx2.Response(200, json=TOKEN if r.method == "POST" else response))
    try:
        with pytest.raises(OAuthFailure):
            a.authenticate("fixture-code")
    finally:
        a.client.close()


@pytest.mark.parametrize("status", [301, 302, 400, 401, 429, 500])
def test_no_redirect_or_retry(status):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx2.Response(status, headers={"location": USER_URL})

    a = make(handler)
    try:
        with pytest.raises(OAuthFailure):
            a.authenticate("fixture-code")
        assert len(calls) == 1
    finally:
        a.client.close()


@pytest.mark.parametrize("body", [b"[]", b"not json", b'{"a":1,"a":2}', b"x" * (MAX_BODY + 1)])
def test_body_shape_duplicate_keys_and_bound(body):
    responses = []

    def handler(req):
        r = httpx2.Response(200, content=body)
        responses.append(r)
        return r

    a = make(handler)
    try:
        with pytest.raises(OAuthFailure):
            a.authenticate("fixture-code")
        assert all(r.is_closed for r in responses)
    finally:
        a.client.close()


def test_raw_exception_does_not_escape():
    def fail(req):
        raise RuntimeError("fixture-key-SECRET fixture-code fixture-token-SECRET")

    a = make(fail)
    try:
        with pytest.raises(OAuthFailure) as e:
            a.authenticate("fixture-code")
        assert str(e.value) == "WPS_IDENTITY_UNAVAILABLE"
        assert e.value.__context__ is None
    finally:
        a.client.close()


def test_default_network_client_refused_without_io():
    with httpx2.Client(trust_env=False) as c, pytest.raises(OAuthFailure):
        MockUserOAuth(c, "a", "b", REDIRECT)


@pytest.mark.parametrize("kind", ["hooks", "mount", "transport"])
def test_mutated_borrowed_client_refused_before_handler(kind):
    calls = []
    a = make(lambda r: calls.append(r) or httpx2.Response(200, json=TOKEN))
    original = a.client._transport
    try:
        if kind == "hooks":
            a.client.event_hooks["request"].append(lambda req: None)
        elif kind == "mount":
            a.client._mounts[httpx2._utils.URLPattern("https://other.test")] = None
        else:
            a.client._transport = None
        with pytest.raises(OAuthFailure):
            a.authenticate("fixture-code")
        assert calls == []
    finally:
        a.client._transport = original
        a.client._mounts = {}
        a.client.event_hooks = {"request": [], "response": []}
        a.client.close()
