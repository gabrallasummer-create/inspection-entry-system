"""WPS user identity protocol; explicitly MockTransport-only, no real OAuth yet.

API hosts differ from the documentation host. Before live integration, recheck
published endpoints and signing configuration. This unit supports signing OFF only.
Never logs codes, responses, keys or tokens; owns responses, borrows the client.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx2

TOKEN_URL = "https://openapi.wps.cn/oauth2/token"
USER_URL = "https://openapi.wps.cn/v7/users/current"
AUTH_URL = "https://openapi.wps.cn/oauth2/auth"
MAX_BODY = 65536


class OAuthFailure(Exception):
    """Fixed safe message; no upstream exception or response attached."""

    def __init__(self) -> None:
        super().__init__("WPS_IDENTITY_UNAVAILABLE")


@dataclass(frozen=True, slots=True)
class UserIdentity:
    company_id: str
    user_id: str

    def __post_init__(self) -> None:
        for value in (self.company_id, self.user_id):
            if not isinstance(value, str) or not value or len(value) > 256:
                raise OAuthFailure()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OAuthFailure()
        result[key] = value
    return result


@dataclass(repr=False)
class MockUserOAuth:
    """Only explicit mocks accepted, at construction and before every request.

    Client configuration must not be concurrently mutated by its owner. The
    client/transport boundary is not a sandbox for hostile Python callers.
    """

    client: httpx2.Client = field(repr=False)
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str

    def __post_init__(self) -> None:
        for value in (self.client_id, self.client_secret, self.redirect_uri):
            if not isinstance(value, str) or not value or len(value) > 4096:
                raise OAuthFailure()
        self._check_mock()

    def __repr__(self) -> str:
        return "MockUserOAuth(<redacted>)"

    def _check_mock(self) -> None:
        if not isinstance(self.client, httpx2.Client):
            raise OAuthFailure()
        if not isinstance(getattr(self.client, "_transport", None), httpx2.MockTransport):
            raise OAuthFailure()
        mounts = getattr(self.client, "_mounts", None)
        if not isinstance(mounts, dict) or any(
            not isinstance(t, httpx2.MockTransport) for t in mounts.values()
        ):
            raise OAuthFailure()
        hooks = self.client.event_hooks
        if not isinstance(hooks, dict) or any(hooks.values()):
            raise OAuthFailure()

    def _json(self, method: str, url: str, headers: dict[str, str], body: bytes) -> dict[str, Any]:
        self._check_mock()
        request = httpx2.Request(method, url, headers=headers, content=body)
        request.extensions["timeout"] = httpx2.Timeout(5.0).as_dict()
        response: httpx2.Response | None = None
        failed = False
        result: dict[str, Any] = {}
        try:
            response = self.client.send(request, stream=True, auth=None, follow_redirects=False)
            if response.status_code != 200:
                raise OAuthFailure()
            raw = bytearray()
            for chunk in response.iter_bytes():
                if len(raw) + len(chunk) > MAX_BODY:
                    raise OAuthFailure()
                raw.extend(chunk)
            value = json.loads(bytes(raw), object_pairs_hook=_unique_object)
            if not isinstance(value, dict):
                raise OAuthFailure()
            result = value
        except Exception:
            failed = True
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    failed = True
        if failed:
            raise OAuthFailure() from None
        return result

    def authorization_url(self, state: str) -> str:
        return build_authorization_url(self.client_id, self.redirect_uri, state)

    def authenticate(self, code: str) -> UserIdentity:
        if not isinstance(code, str) or not code or len(code) > 4096:
            raise OAuthFailure()
        value = self._json(
            "POST",
            TOKEN_URL,
            {"Content-Type": "application/x-www-form-urlencoded"},
            urlencode(
                {
                    "grant_type": "authorization_code",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                }
            ).encode(),
        )
        if "code" in value and (type(value["code"]) is not int or value["code"] != 0):
            raise OAuthFailure()
        token = value.get("access_token")
        expiry = value.get("expires_in")
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
            raise OAuthFailure()
        if (
            "error" in value
            or not isinstance(token, str)
            or not token
            or len(token) > 8192
            or any(ord(c) <= 32 or ord(c) >= 127 for c in token)
            or type(expiry) not in (int, float)
            or (isinstance(expiry, float) and not math.isfinite(expiry))
            or expiry <= 0
            or expiry > 31536000
            or not isinstance(value.get("token_type"), str)
            or value["token_type"].lower() != "bearer"
        ):
            raise OAuthFailure()
        user = self._json("GET", USER_URL, {"Authorization": "Bearer " + token}, b"")
        if type(user.get("code")) is not int or user["code"] != 0:
            raise OAuthFailure()
        data = user.get("data")
        if not isinstance(data, dict):
            raise OAuthFailure()
        company, user_id = data.get("company_id"), data.get("id")
        if not isinstance(company, str) or not isinstance(user_id, str):
            raise OAuthFailure()
        return UserIdentity(company, user_id)


def build_authorization_url(client_id: str, redirect_uri: str, state: str) -> str:
    """Pure encoding of the official authorization endpoint, owned by adapter."""
    return (
        AUTH_URL
        + "?"
        + urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": "kso.user_base.read",
                "state": state,
            }
        )
    )
