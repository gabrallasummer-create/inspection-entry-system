"""Live WPS 365 alert card message adapter for ``WPS_MODE=live``.

Separate module from ``message_adapter.py`` so the offline MockTransport-only
contract remains completely untouched. Reuses payload/receipt validation and
uses ``LiveHttpxBindingClient`` (no event hooks, no redirects, no env proxies,
streaming 64 KB cap, explicit 4-field timeout). Unlike the offline mock, any
live HTTP 5xx is treated conservatively as ``possibly_delivered=True`` with NO
blind retry.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from threading import Lock

import httpx2

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.et_http_policy import TimeoutPolicy
from src.adapters.wps.et_http_transport import EvidenceCode, InjectedTransportError
from src.adapters.wps.live_http_client import LiveHttpxBindingClient
from src.adapters.wps.message_adapter import (
    _API_ORIGIN,
    _BEARER,
    _MAX_RESPONSE_BYTES,
    _MESSAGE_PATH,
    AlertCardPayload,
    MessageReceipt,
    MessageReceiver,
    _card,
    _https_origin,
    _matches,
    _receipt,
    _retry_after_seconds,
)
from src.adapters.wps.ratelimit import DEFAULT_RATE, TokenBucket
from src.adapters.wps.retry import (
    DEFAULT_BACKOFF_POLICY,
    BackoffPolicy,
    SendStage,
    new_rejected_response,
    run_with_retry,
)

__all__ = (
    "LiveWpsMessageAdapter",
    "build_live_wps_message_adapter",
)

_DEFAULT_TIMEOUT = TimeoutPolicy(connect=5.0, read=10.0, write=10.0, pool=5.0)


class LiveWpsMessageAdapter:
    """Live ``/v7/messages/create`` alert card sender over ``LiveHttpxBindingClient``."""

    def __init__(
        self,
        *,
        wps_mode: str,
        workbench_origin: str,
        sleeper: Callable[[float], None],
        base_url: str = _API_ORIGIN,
        retry_policy: BackoffPolicy = DEFAULT_BACKOFF_POLICY,
        limiter: TokenBucket | None = None,
        timeout: TimeoutPolicy | None = None,
        client: httpx2.Client | None = None,
    ) -> None:
        if wps_mode != "live":
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR,
                f"LiveWpsMessageAdapter 仅接受 wps_mode='live'，实际 {wps_mode!r}",
            )
        api_origin = _https_origin(base_url)
        if api_origin != _API_ORIGIN:
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR,
                "Live WPS message API origin must match https://openapi.wps.cn",
            )
        self._endpoint = api_origin + _MESSAGE_PATH
        self._workbench_origin = _https_origin(workbench_origin)
        self._sleeper = sleeper
        self._retry_policy = retry_policy
        self._limiter = (
            limiter if limiter is not None else TokenBucket(rate=DEFAULT_RATE, sleeper=sleeper)
        )
        self._limiter_lock = Lock()
        self._timeout = timeout if timeout is not None else _DEFAULT_TIMEOUT
        self._binding = LiveHttpxBindingClient(client=client, max_body_bytes=_MAX_RESPONSE_BYTES)

    def __repr__(self) -> str:
        return "LiveWpsMessageAdapter(<redacted>)"

    def close(self) -> None:
        """Close the owned ``httpx2.Client`` if any (idempotent)."""
        self._binding.close()

    def _transport_code(self, code: EvidenceCode) -> TransportCode:
        if code is EvidenceCode.TIMEOUT:
            return TransportCode.TIMEOUT
        if code is EvidenceCode.CONNECTION_REFUSED:
            return TransportCode.CONNECTION_REFUSED
        return TransportCode.SERVER_ERROR

    def send(
        self,
        payload: AlertCardPayload,
        *,
        receiver: MessageReceiver,
        access_token: str,
        idempotency_key: str | None = None,
    ) -> MessageReceipt:
        key = payload.alert_key
        if idempotency_key is not None and idempotency_key != key:
            raise WpsSyncError(
                ErrorCode.OPERATION_KEY_MISMATCH, "Alert and idempotency keys differ"
            )
        if not _matches(access_token, _BEARER):
            raise WpsSyncError(ErrorCode.AUTH_FAILED, "Invalid WPS message credential")
        body = json.dumps(
            {
                "type": "card",
                "content": {"card": _card(payload, self._workbench_origin)},
                "receiver": {"receiver_id": receiver.receiver_id, "type": receiver.type},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if access_token in body or access_token in key or access_token in self._endpoint:
            raise WpsSyncError(ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Credential in message metadata")
        encoded_body = body.encode("utf-8")
        headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}

        def attempt() -> MessageReceipt:
            with self._limiter_lock:
                self._limiter.acquire()
            try:
                raw = self._binding.send(
                    "POST",
                    self._endpoint,
                    query=(),
                    headers=headers,
                    timeout=self._timeout,
                    follow_redirects=False,
                    body=encoded_body,
                )
            except InjectedTransportError as exc:
                raise WpsTransportError(
                    self._transport_code(exc.evidence_code),
                    possibly_delivered=True,
                    evidence=exc.evidence_code.value,
                ) from None

            status = raw.status_code
            if status == 429:
                retry_after_header: str | None = None
                for h_key, h_val in raw.headers.items():
                    if h_key.lower() == "retry-after":
                        retry_after_header = h_val
                        break
                after = _retry_after_seconds(retry_after_header)
                if after is not None and after > self._retry_policy.max_seconds:
                    raise WpsSyncError(ErrorCode.RATE_LIMITED, "Retry-After exceeds retry budget")
                raise new_rejected_response(
                    status_code=status, retry_after_seconds=after, evidence="MESSAGE_HTTP_429"
                )
            if status == 401:
                raise WpsSyncError(ErrorCode.AUTH_FAILED, "WPS message HTTP 401")
            if status == 403:
                raise WpsSyncError(ErrorCode.PERMISSION_DENIED, "Message permission denied")
            if 500 <= status < 600:
                # Live HTTP 5xx cannot prove non-delivery; fail conservatively with no blind retry.
                raise WpsTransportError(
                    TransportCode.SERVER_ERROR,
                    possibly_delivered=True,
                    evidence=f"MESSAGE_LIVE_HTTP_{status}",
                )
            if not 200 <= status < 300:
                raise WpsSyncError(ErrorCode.BAD_REQUEST, f"Unexpected WPS message HTTP {status}")
            return _receipt(raw.body, receiver, key, access_token)

        return run_with_retry(
            attempt, stage=SendStage.P2, sleeper=self._sleeper, policy=self._retry_policy
        )


def build_live_wps_message_adapter(
    *,
    wps_mode: str,
    workbench_origin: str,
    sleeper: Callable[[float], None],
    base_url: str = _API_ORIGIN,
    retry_policy: BackoffPolicy = DEFAULT_BACKOFF_POLICY,
    limiter: TokenBucket | None = None,
    timeout: TimeoutPolicy | None = None,
    client: httpx2.Client | None = None,
) -> LiveWpsMessageAdapter:
    """Explicit factory assembling ``LiveWpsMessageAdapter`` for ``WPS_MODE=live``."""
    return LiveWpsMessageAdapter(
        wps_mode=wps_mode,
        workbench_origin=workbench_origin,
        sleeper=sleeper,
        base_url=base_url,
        retry_policy=retry_policy,
        limiter=limiter,
        timeout=timeout,
        client=client,
    )
