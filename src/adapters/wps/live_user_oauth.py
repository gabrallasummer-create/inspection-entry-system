"""Live WPS 365 user OAuth adapter and LoginService builder.

Separate module from ``user_oauth.py`` so ``MockUserOAuth`` stays strictly
MockTransport-only for Segment A contract tests. Supports signing OFF only,
uses fixed official endpoints, disables redirects and env proxies, streams
responses with a hard byte limit, and never logs codes, secrets, or tokens.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx2

from src.adapters.wps.user_oauth import (
    MAX_BODY,
    TOKEN_URL,
    USER_URL,
    OAuthFailure,
    UserIdentity,
    build_authorization_url,
)
from src.application.wps_login import COMPANY_ID, LoginConfig, LoginService
from src.application.wps_login_store import LoginStore

# Placeholder v7 encoded enterprise ID alias normalized to canonical COMPANY_ID.
# Pass custom `company_id_aliases` when deploying against a real WPS 365 org.
WPS_V7_COMPANY_ID = "ORG_V7_DEMO"

__all__ = (
    "LiveUserOAuth",
    "WPS_V7_COMPANY_ID",
    "build_live_login_service",
)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OAuthFailure()
        result[key] = value
    return result


def _default_timeout() -> httpx2.Timeout:
    return httpx2.Timeout(connect=5.0, read=30.0, write=30.0, pool=5.0)


class LiveUserOAuth:
    """Live WPS 365 OAuth2 identity client over fixed official HTTPS endpoints.

    An injected ``client`` is borrowed (caller owns its lifecycle), allowing
    offline contract tests to pass ``httpx2.MockTransport``. When ``client`` is
    omitted, this adapter creates and owns an ``httpx2.Client`` with
    ``trust_env=False`` and ``follow_redirects=False``; call :meth:`close` on
    shutdown.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        *,
        client: httpx2.Client | None = None,
        timeout: httpx2.Timeout | None = None,
        company_id_aliases: Mapping[str, str] | None = None,
    ) -> None:
        for value in (client_id, client_secret, redirect_uri):
            if not isinstance(value, str) or not value or len(value) > 4096:
                raise OAuthFailure()
        aliases: dict[str, str] = {}
        if company_id_aliases is not None:
            for src_id, dst_id in company_id_aliases.items():
                if (
                    not isinstance(src_id, str)
                    or not src_id
                    or len(src_id) > 256
                    or not isinstance(dst_id, str)
                    or not dst_id
                    or len(dst_id) > 256
                ):
                    raise OAuthFailure()
                aliases[src_id] = dst_id
        self.client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._timeout = timeout if timeout is not None else _default_timeout()
        self._company_id_aliases = aliases
        self._closed = False
        if client is None:
            self._client = httpx2.Client(trust_env=False, follow_redirects=False)
            self._owns_client = True
        else:
            if not isinstance(client, httpx2.Client):
                raise OAuthFailure()
            self._client = client
            self._owns_client = False
        try:
            self._check_client()
        except Exception:
            self.close()
            raise

    def __repr__(self) -> str:
        return "LiveUserOAuth(<redacted>)"

    def close(self) -> None:
        """Close the owned ``httpx2.Client`` if any (idempotent)."""
        if self._owns_client and not self._closed:
            self._closed = True
            self._client.close()

    def _check_client(self) -> None:
        if not isinstance(self._client, httpx2.Client):
            raise OAuthFailure()
        hooks = self._client.event_hooks
        if not isinstance(hooks, dict) or any(hooks.values()):
            raise OAuthFailure()

    def _json(self, method: str, url: str, headers: dict[str, str], body: bytes) -> dict[str, Any]:
        self._check_client()
        request = httpx2.Request(method, url, headers=headers, content=body)
        request.extensions["timeout"] = self._timeout.as_dict()
        response: httpx2.Response | None = None
        failed = False
        result: dict[str, Any] = {}
        try:
            response = self._client.send(request, stream=True, auth=None, follow_redirects=False)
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
                    "client_secret": self._client_secret,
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
        company = self._company_id_aliases.get(company, company)
        return UserIdentity(company, user_id)


def build_live_login_service(
    *,
    wps_mode: str,
    app_id: str,
    app_secret: str,
    redirect_uri: str,
    timeout_connect: float = 5.0,
    timeout_read: float = 30.0,
    timeout_write: float = 30.0,
    timeout_pool: float = 5.0,
    client: httpx2.Client | None = None,
    store: LoginStore | None = None,
) -> tuple[LoginService, LiveUserOAuth]:
    """Assemble ``LoginService`` and ``LiveUserOAuth`` for ``WPS_MODE=live``.

    Closes the owned ``httpx2.Client`` if ``LoginService`` rejects the
    configuration (for example, mismatched ``client_id``).
    """
    if wps_mode != "live":
        raise ValueError("WPS_MODE must be 'live' to build live login service")
    parsed = urlsplit(redirect_uri)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    config = LoginConfig(redirect_uri, origin)
    timeout = httpx2.Timeout(
        connect=timeout_connect,
        read=timeout_read,
        write=timeout_write,
        pool=timeout_pool,
    )
    oauth = LiveUserOAuth(
        client_id=app_id,
        client_secret=app_secret,
        redirect_uri=redirect_uri,
        client=client,
        timeout=timeout,
        company_id_aliases={WPS_V7_COMPANY_ID: COMPANY_ID},
    )
    try:
        service = LoginService(config, oauth, store=store)
    except Exception:
        oauth.close()
        raise
    return service, oauth
