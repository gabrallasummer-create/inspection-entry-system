"""Offline contract for WPS message creation. Only an injected mock can handle requests."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit

import httpx2

from src.adapters.wps.errors import ErrorCode, TransportCode, WpsSyncError, WpsTransportError
from src.adapters.wps.ratelimit import DEFAULT_RATE, TokenBucket
from src.adapters.wps.retry import (
    DEFAULT_BACKOFF_POLICY,
    BackoffPolicy,
    SendStage,
    new_rejected_response,
    run_with_retry,
)

_API_ORIGIN = "https://openapi.wps.cn"
_MESSAGE_PATH = "/v7/messages/create"
_BATCH_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ALERT_KEY = re.compile(r"[0-9a-f]{64}")
_WPS_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_BEARER = re.compile(r"[A-Za-z0-9._~+/=-]{1,4096}")
_HTTPS_ORIGIN = re.compile(r"https://[a-zA-Z0-9.-]{1,253}(?::[0-9]{1,5})?/?")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_MAX_COUNT = 2**31 - 1
_MAX_RESPONSE_BYTES = 64 * 1024


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _https_origin(value: str) -> str:
    if _matches(value, _HTTPS_ORIGIN):
        parts = urlsplit(value)
        try:
            if (
                parts.hostname
                and all(_DNS_LABEL.fullmatch(label) for label in parts.hostname.split("."))
                and (parts.port is None or parts.port > 0)
            ):
                return value.rstrip("/").lower()
        except ValueError:
            pass
    raise WpsSyncError(ErrorCode.USAGE_ERROR, "WPS message requires a valid HTTPS origin")


@dataclass(frozen=True, slots=True)
class AlertCardPayload:
    batch_id: str
    run_id: str
    alert_key: str
    trigger: Literal["ctq_failed", "batch_failed"]
    failed_records: int
    ctq_failed_records: int
    duplicate_records: int = 0
    deep_link: str | None = None

    def __post_init__(self) -> None:
        if not (_matches(self.batch_id, _BATCH_ID) and _matches(self.run_id, _BATCH_ID)):
            raise WpsSyncError(ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Invalid alert batch/run ID")
        if not _matches(self.alert_key, _ALERT_KEY):
            raise WpsSyncError(ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Invalid alert key")
        counts = (self.failed_records, self.ctq_failed_records, self.duplicate_records)
        if any(type(count) is not int or not 0 <= count <= _MAX_COUNT for count in counts):
            raise WpsSyncError(ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Invalid alert counts")
        if not 0 <= self.ctq_failed_records <= self.failed_records or not self.failed_records:
            raise WpsSyncError(ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Inconsistent alert counts")
        expected_trigger = "ctq_failed" if self.ctq_failed_records else "batch_failed"
        if self.trigger != expected_trigger:
            raise WpsSyncError(ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Invalid alert trigger")
        if self.deep_link is not None and self.deep_link != self.batch_path:
            raise WpsSyncError(ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Invalid alert batch link")

    @classmethod
    def from_summary(cls, summary: Mapping[str, object]) -> AlertCardPayload:
        """Accept the saved alert candidate plus its batch ID."""
        try:
            return cls(**summary)  # type: ignore[arg-type]
        except TypeError:
            # Python's constructor error includes unexpected field names.
            raise WpsSyncError(
                ErrorCode.PAYLOAD_SNAPSHOT_INVALID, "Unexpected or missing alert summary fields"
            ) from None

    @property
    def batch_path(self) -> str:
        return f"/#batch={self.batch_id}"


@dataclass(frozen=True, slots=True)
class MessageReceiver:
    receiver_id: str
    type: Literal["chat", "user"]

    def __post_init__(self) -> None:
        if not _matches(self.receiver_id, _WPS_ID) or self.type not in ("chat", "user"):
            raise WpsSyncError(ErrorCode.USAGE_ERROR, "Invalid WPS message receiver")


@dataclass(frozen=True, slots=True)
class MessageReceipt:
    message_id: str
    chat_id: str
    created_at: int
    idempotency_key: str


def _card(payload: AlertCardPayload, workbench_origin: str) -> dict[str, object]:
    title = "CTQ 不合格告警" if payload.trigger == "ctq_failed" else "批次不合格告警"
    summary = (
        f"不合格 {payload.failed_records} 条，CTQ 不合格 {payload.ctq_failed_records} 条，"
        f"重复标记 {payload.duplicate_records} 条"
    )
    return {
        "config": {},
        "i18n_items": [
            {
                "key": "zh-CN",
                "value": {
                    "header": {
                        "title": {"tag": "text", "text": {"type": "plain", "content": title}}
                    },
                    "elements": [
                        {"text": {"tag": "text", "text": {"type": "plain", "content": summary}}},
                        {
                            "action": {
                                "tag": "action",
                                "layout": "flow",
                                "actions": [
                                    {
                                        "button": {
                                            "tag": "button",
                                            "text": {"type": "plain", "content": "去处理"},
                                            "style": "normal",
                                            "link": {"url": workbench_origin + payload.batch_path},
                                        }
                                    }
                                ],
                            }
                        },
                    ],
                },
            }
        ],
    }


def _retry_after_seconds(raw: str | None) -> float | None:
    if raw is None:
        return None
    raw = raw.strip()
    if raw.isascii() and raw.isdecimal():
        digits = raw.lstrip("0")
        # A very large valid delay must suppress the retry, even if float conversion overflows.
        return float(digits or "0")
    try:
        date = parsedate_to_datetime(raw)
    except (ValueError, OverflowError):
        return None
    return max(0.0, (date.replace(tzinfo=date.tzinfo or UTC) - datetime.now(UTC)).total_seconds())


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate response field")
    return result


def _reject_constant(_: str) -> object:
    raise ValueError("Non-JSON response value")


def _receipt(body: bytes, receiver: MessageReceiver, key: str, access_token: str) -> MessageReceipt:
    invalid = WpsSyncError(ErrorCode.VERIFY_FAILED, "Invalid WPS message receipt")
    if len(body) > _MAX_RESPONSE_BYTES:
        raise invalid
    try:
        envelope = json.loads(
            body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant
        )
    except (ValueError, RecursionError):
        raise invalid from None
    if not isinstance(envelope, dict) or type(envelope.get("code")) is not int:
        raise invalid
    if envelope["code"] != 0:
        raise WpsSyncError(ErrorCode.BAD_REQUEST, "WPS rejected message creation")
    data = envelope.get("data")
    if not isinstance(data, dict) or data.get("type") != "card":
        raise invalid
    content = data.get("content")
    if "content" in data and (
        not isinstance(content, dict) or not isinstance(content.get("card"), dict)
    ):
        raise invalid
    message_id, chat_id, created_at = data.get("message_id"), data.get("chat_id"), data.get("ctime")
    if (
        not isinstance(message_id, str)
        or not _matches(message_id, _WPS_ID)
        or not isinstance(chat_id, str)
        or not _matches(chat_id, _WPS_ID)
        or type(created_at) is not int
        or created_at < 0
        or (receiver.type == "chat" and chat_id != receiver.receiver_id)
        or access_token in message_id
        or access_token in chat_id
    ):
        raise invalid
    return MessageReceipt(message_id, chat_id, created_at, key)


class WpsMessageAdapter:
    """Build and validate the documented wire contract in a trusted offline test."""

    def __init__(
        self,
        *,
        transport: httpx2.BaseTransport,
        workbench_origin: str,
        sleeper: Callable[[float], None],
        base_url: str = _API_ORIGIN,
        retry_policy: BackoffPolicy = DEFAULT_BACKOFF_POLICY,
        limiter: TokenBucket | None = None,
    ) -> None:
        if type(transport) is not httpx2.MockTransport:
            raise WpsSyncError(ErrorCode.USAGE_ERROR, "WPS messages require an offline mock")
        api_origin = _https_origin(base_url)
        api_host = urlsplit(api_origin).hostname
        if api_origin != _API_ORIGIN and (
            api_host is None or not api_host.endswith((".test", ".invalid"))
        ):
            raise WpsSyncError(ErrorCode.USAGE_ERROR, "WPS message API origin is outside whitelist")
        self._endpoint = api_origin + _MESSAGE_PATH
        self._workbench_origin = _https_origin(workbench_origin)
        self._sleeper = sleeper
        self._retry_policy = retry_policy
        self._limiter = (
            limiter if limiter is not None else TokenBucket(rate=DEFAULT_RATE, sleeper=sleeper)
        )
        self._limiter_lock = Lock()
        # MockTransport has no network retry mechanism. Backoff is handled only below.
        self._client = httpx2.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(connect=2.0, read=3.0, write=3.0, pool=1.0),
        )

    def close(self) -> None:
        self._client.close()

    def send(
        self,
        payload: AlertCardPayload,
        *,
        receiver: MessageReceiver,
        access_token: str,
        idempotency_key: str | None = None,
    ) -> MessageReceipt:
        """Bind retries and the receipt to the caller's alert key.

        The documented endpoint has no idempotency field. The simulation ledger
        owns duplicate suppression across calls.
        """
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
                request = httpx2.Request(
                    "POST", self._endpoint, content=encoded_body, headers=headers
                )
                response = self._client.send(request)
            except Exception as exc:
                code = (
                    TransportCode.TIMEOUT
                    if isinstance(exc, httpx2.TimeoutException)
                    else TransportCode.SERVER_ERROR
                )
                raise WpsTransportError(
                    code, possibly_delivered=True, evidence="MESSAGE_TRANSPORT_FAILED"
                ) from None
            status = response.status_code
            if status == 429:
                after = _retry_after_seconds(response.headers.get("Retry-After"))
                if after is not None and after > self._retry_policy.max_seconds:
                    raise WpsSyncError(ErrorCode.RATE_LIMITED, "Retry-After exceeds retry budget")
                raise new_rejected_response(
                    status_code=status, retry_after_seconds=after, evidence="MESSAGE_HTTP_429"
                )
            if status == 401:
                raise new_rejected_response(status_code=status, evidence="MESSAGE_HTTP_401")
            if status == 403:
                raise WpsSyncError(ErrorCode.PERMISSION_DENIED, "Message permission denied")
            if 500 <= status < 600:
                # In this strictly mock-only boundary, a 5xx models rejection
                # before delivery. Live HTTP status cannot establish that fact.
                raise WpsTransportError(
                    TransportCode.SERVER_ERROR,
                    possibly_delivered=False,
                    evidence="MESSAGE_MOCK_5XX_REJECTION",
                )
            if not 200 <= status < 300:
                raise WpsSyncError(ErrorCode.BAD_REQUEST, "Unexpected WPS message HTTP status")
            return _receipt(response.content, receiver, key, access_token)

        return run_with_retry(
            attempt, stage=SendStage.P2, sleeper=self._sleeper, policy=self._retry_policy
        )
