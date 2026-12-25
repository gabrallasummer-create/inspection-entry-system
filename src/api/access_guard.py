"""Loopback-only demo access guard (scope §9.4–9.6).

This is **not** authentication. It is the narrow入口 a local synthetic demo is allowed
to have: a fixed Host allowlist, a fixed browser Origin allowlist, and a real-connection
loopback check. Deliberately:

* **no** ``X-Forwarded-For`` / ``X-Forwarded-Host`` is honoured — the client address is
  taken from the ASGI scope, i.e. the address that actually connected;
* **no** wildcard CORS, no credentials, no ``Access-Control-Allow-Origin: *``;
* a request **without** an ``Origin`` (``TestClient``, ``curl``) is allowed only when the
  real peer is loopback — never because the caller merely claims to be local.
"""

from collections.abc import Iterable

from starlette.types import ASGIApp, Receive, Scope, Send

from src.api.errors import _envelope, error_response

# Only the two回环 names this demo is served under. The Vite dev server on :5173 is
# expected to set ``changeOrigin`` so the forwarded Host stays 127.0.0.1:8000.
ALLOWED_HOSTS = frozenset({"127.0.0.1:8000", "localhost:8000"})
ALLOWED_ORIGINS = frozenset({"http://127.0.0.1:5173", "http://localhost:5173"})
LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


def header_value(scope: Scope, name: str) -> str | None:
    """Return one header value (``name`` is case-insensitive), else ``None``."""
    target = name.encode("latin-1").lower()
    headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))
    for key, value in headers:
        if key.lower() == target:
            return value.decode("latin-1")
    return None


def peer_address(scope: Scope) -> str:
    """The address that actually connected; forwarded headers are ignored on purpose."""
    client: tuple[str, int] | None = scope.get("client")
    if client is None:
        return ""
    return client[0]


def check_access(
    scope: Scope,
    *,
    allowed_hosts: Iterable[str] = ALLOWED_HOSTS,
    allowed_origins: Iterable[str] = ALLOWED_ORIGINS,
    require_loopback_peer: bool = True,
) -> tuple[int, str, str, str] | None:
    """Return ``(status, code, message, hint)`` when the request must be refused."""
    hosts = allowed_hosts if isinstance(allowed_hosts, frozenset) else frozenset(allowed_hosts)
    origins = (
        allowed_origins if isinstance(allowed_origins, frozenset) else frozenset(allowed_origins)
    )
    host = header_value(scope, "host") or ""
    if host not in hosts:
        return (
            400,
            "HOST_NOT_ALLOWED",
            "请求来源不被允许（仅允许本机演示入口）",
            "请通过 http://127.0.0.1:5173 访问，不要直连其它地址",
        )

    origin = header_value(scope, "origin")
    if origin is None:
        # Non-browser client (TestClient / curl): allowed only from a real loopback peer
        # unless live staging/prod proxy mode explicitly disables the loopback check.
        if require_loopback_peer and peer_address(scope) not in LOOPBACK_PEERS:
            return (
                403,
                "ORIGIN_NOT_ALLOWED",
                "请求来源不被允许（仅允许本机演示入口）",
                "本机直连请求必须来自回环地址",
            )
        return None

    if origin not in origins:
        return (
            403,
            "ORIGIN_NOT_ALLOWED",
            "请求来源不被允许（仅允许本机演示入口）",
            "请通过 http://127.0.0.1:5173 访问，不要从其它站点发起",
        )
    return None


class AccessGuard:
    """ASGI middleware applying :func:`check_access` to every HTTP request."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Iterable[str] = ALLOWED_HOSTS,
        allowed_origins: Iterable[str] = ALLOWED_ORIGINS,
        require_loopback_peer: bool = True,
    ) -> None:
        self.app = app
        self.allowed_hosts = frozenset(allowed_hosts)
        self.allowed_origins = frozenset(allowed_origins)
        self.require_loopback_peer = require_loopback_peer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        refusal = check_access(
            scope,
            allowed_hosts=self.allowed_hosts,
            allowed_origins=self.allowed_origins,
            require_loopback_peer=self.require_loopback_peer,
        )
        if refusal is None:
            await self.app(scope, receive, send)
            return
        status, code, message, hint = refusal
        response = error_response(status, _envelope(code, message, hint=hint))
        await response(scope, receive, send)
