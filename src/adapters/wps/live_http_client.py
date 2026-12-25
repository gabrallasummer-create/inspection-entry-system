"""Live httpx2 binding client and HttpTransport factory for WPS 365.

Separate module from ``et_http_client.py`` and ``http_factory.py`` so Segment A
offline MockTransport-only guards remain completely untouched. Enforces no event
hooks, no redirects, no env proxies, streaming body limits, and conservative
``possibly_delivered=True`` error mapping on all send/read failures.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence

import httpx2

from src.adapters.wps.errors import ErrorCode, WpsUsageError
from src.adapters.wps.et_http_policy import TimeoutPolicy
from src.adapters.wps.et_http_transport import (
    EvidenceCode,
    HttpTransport,
    InjectedTransportError,
    QueryLimits,
    RawHttpResponse,
)

__all__ = (
    "LiveHttpxBindingClient",
    "build_wps_live_http_factory",
)


def _require_positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数（禁 bool/NaN/负/零），实际 {value!r}")
    return value


def _require_no_hooks(client: httpx2.Client) -> None:
    hooks = getattr(client, "event_hooks", None)
    if not isinstance(hooks, Mapping):
        raise ValueError("client.event_hooks 缺失或类型异常（无法核验为空 ⇒ 拒绝）")
    for name in ("request", "response"):
        if hooks.get(name):
            raise ValueError(f"client.event_hooks[{name!r}] 必须为空（非空 hooks 可改写请求/响应）")


class LiveHttpxBindingClient:
    """Live ``InjectedHttpClient`` binding over ``httpx2.Client``.

    When ``client`` is omitted, creates and owns an ``httpx2.Client`` with
    ``trust_env=False`` and ``follow_redirects=False``; call :meth:`close` on
    shutdown. An injected ``client`` is borrowed and never closed here.
    """

    def __init__(
        self,
        *,
        max_body_bytes: int,
        client: httpx2.Client | None = None,
    ) -> None:
        self._max_body_bytes = _require_positive_int(max_body_bytes, "max_body_bytes")
        self._closed = False
        if client is None:
            self._client = httpx2.Client(trust_env=False, follow_redirects=False)
            self._owns_client = True
        else:
            if not isinstance(client, httpx2.Client):
                raise ValueError("client 必须是 httpx2.Client 实例")
            self._client = client
            self._owns_client = False
        try:
            _require_no_hooks(self._client)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        """Close the owned ``httpx2.Client`` if any (idempotent)."""
        if self._owns_client and not self._closed:
            self._closed = True
            self._client.close()

    def send(
        self,
        method: str,
        url: str,
        *,
        query: Sequence[tuple[str, str]],
        headers: Mapping[str, str],
        timeout: TimeoutPolicy,
        follow_redirects: bool,
        body: bytes | None = None,
    ) -> RawHttpResponse:
        if follow_redirects is not False:
            raise InjectedTransportError(
                possibly_delivered=False, evidence_code=EvidenceCode.TRANSPORT
            )
        try:
            _require_no_hooks(self._client)
        except ValueError:
            raise InjectedTransportError(
                possibly_delivered=False, evidence_code=EvidenceCode.TRANSPORT
            ) from None
        request = httpx2.Request(
            method, url, params=list(query), headers=dict(headers), content=body
        )
        request.extensions["timeout"] = httpx2.Timeout(
            connect=timeout.connect,
            read=timeout.read,
            write=timeout.write,
            pool=timeout.pool,
        ).as_dict()
        response: httpx2.Response | None = None
        try:
            response = self._client.send(request, stream=True, auth=None, follow_redirects=False)
            body = self._read_limited(response)
            return RawHttpResponse(
                status_code=response.status_code,
                headers={str(k): str(v) for k, v in response.headers.items()},
                body=body,
            )
        except (KeyboardInterrupt, SystemExit):
            raise
        except InjectedTransportError:
            raise
        except Exception as exc:
            raise self._to_injected(exc) from None
        finally:
            if response is not None:
                self._close_response(response)

    def _close_response(self, response: httpx2.Response) -> None:
        in_flight = sys.exc_info()[0]
        try:
            response.close()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            if in_flight is None:
                raise InjectedTransportError(
                    possibly_delivered=True, evidence_code=EvidenceCode.TRANSPORT
                ) from None

    def _read_limited(self, response: httpx2.Response) -> bytes:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > self._max_body_bytes:
                raise InjectedTransportError(
                    possibly_delivered=True, evidence_code=EvidenceCode.TRANSPORT
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _to_injected(self, exc: Exception) -> InjectedTransportError:
        if isinstance(exc, httpx2.TimeoutException):
            code = EvidenceCode.TIMEOUT
        elif isinstance(exc, httpx2.NetworkError):
            code = EvidenceCode.CONNECTION_REFUSED
        elif isinstance(exc, httpx2.ProtocolError):
            code = EvidenceCode.PROTOCOL
        else:
            code = EvidenceCode.TRANSPORT
        return InjectedTransportError(possibly_delivered=True, evidence_code=code)


def build_wps_live_http_factory(
    *,
    wps_mode: str,
    base_url: str,
    host_whitelist: frozenset[str],
    allowed_ports: frozenset[int],
    timeout: TimeoutPolicy,
    query_limits: QueryLimits,
    max_body_bytes: int,
    signature_state: object,
    has_signer_capability: object,
    client: httpx2.Client | None = None,
) -> tuple[HttpTransport, LiveHttpxBindingClient]:
    """Assemble live ``HttpTransport`` and its ``LiveHttpxBindingClient``.

    Only accepts ``wps_mode == "live"``. Closes the binding (if it owns the
    underlying client) if ``HttpTransport`` validation fails.
    """
    if wps_mode != "live":
        raise WpsUsageError(
            ErrorCode.USAGE_ERROR, f"live HTTP 工厂仅接受 wps_mode='live'，实际 {wps_mode!r}"
        )
    binding = LiveHttpxBindingClient(client=client, max_body_bytes=max_body_bytes)
    try:
        transport = HttpTransport(
            binding,
            base_url=base_url,
            host_whitelist=host_whitelist,
            allowed_ports=allowed_ports,
            signature_state=signature_state,
            has_signer_capability=has_signer_capability,
            timeout=timeout,
            query_limits=query_limits,
            max_body_bytes=max_body_bytes,
        )
    except Exception:
        binding.close()
        raise
    return transport, binding
