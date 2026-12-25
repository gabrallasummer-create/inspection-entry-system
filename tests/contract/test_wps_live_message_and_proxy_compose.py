"""Contract tests for LiveWpsMessageAdapter and egress/private Compose proxy split."""

from __future__ import annotations

import json
from pathlib import Path

import httpx2
import pytest

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.live_message_adapter import build_live_wps_message_adapter
from src.adapters.wps.message_adapter import (
    AlertCardPayload,
    MessageReceiver,
    WpsMessageAdapter,
)
from src.adapters.wps.ratelimit import TokenBucket
from src.adapters.wps.retry import BackoffPolicy

ROOT = Path(__file__).resolve().parents[2]
WORKBENCH_ORIGIN = "https://inspect.example.test"
TOKEN = "live-msg-bearer-sentinel"
ALERT_KEY = "a" * 64


def _payload() -> AlertCardPayload:
    return AlertCardPayload(
        batch_id="batch-1",
        run_id="run-1",
        alert_key=ALERT_KEY,
        trigger="ctq_failed",
        failed_records=2,
        ctq_failed_records=1,
    )


def _receiver() -> MessageReceiver:
    return MessageReceiver(receiver_id="chat-123", type="chat")


def _limiter() -> TokenBucket:
    clock = [0.0]

    def sleeper(dt: float) -> None:
        clock[0] += dt

    return TokenBucket(rate=100.0, capacity=100.0, clock=lambda: clock[0], sleeper=sleeper)


def _ok_body() -> dict[str, object]:
    return {
        "code": 0,
        "data": {
            "type": "card",
            "message_id": "msg-001",
            "chat_id": "chat-123",
            "ctime": 1700000000,
        },
    }


def test_offline_message_adapter_guard_remains_strict() -> None:
    with pytest.raises(WpsSyncError):
        WpsMessageAdapter(
            transport=httpx2.HTTPTransport(),
            workbench_origin=WORKBENCH_ORIGIN,
            sleeper=lambda _dt: None,
        )


def test_live_message_adapter_validation_and_redaction() -> None:
    with httpx2.Client(transport=httpx2.MockTransport(lambda _r: httpx2.Response(200))) as client:
        with pytest.raises(WpsUsageError):
            build_live_wps_message_adapter(
                wps_mode="mock",
                workbench_origin=WORKBENCH_ORIGIN,
                sleeper=lambda _dt: None,
                client=client,
            )
        with pytest.raises(WpsUsageError):
            build_live_wps_message_adapter(
                wps_mode="live",
                workbench_origin=WORKBENCH_ORIGIN,
                base_url="https://evil.example",
                sleeper=lambda _dt: None,
                client=client,
            )
        adapter = build_live_wps_message_adapter(
            wps_mode="live",
            workbench_origin=WORKBENCH_ORIGIN,
            sleeper=lambda _dt: None,
            limiter=_limiter(),
            client=client,
        )
        assert repr(adapter) == "LiveWpsMessageAdapter(<redacted>)"
        with pytest.raises(WpsSyncError) as mismatch:
            adapter.send(
                _payload(), receiver=_receiver(), access_token=TOKEN, idempotency_key="b" * 64
            )
        assert mismatch.value.code is ErrorCode.OPERATION_KEY_MISMATCH
        with pytest.raises(WpsSyncError) as bad_tok:
            adapter.send(_payload(), receiver=_receiver(), access_token="bad token with spaces")
        assert bad_tok.value.code is ErrorCode.AUTH_FAILED
        with pytest.raises(WpsSyncError) as leaked:
            adapter.send(
                _payload(),
                receiver=MessageReceiver(
                    receiver_id="chat-with-live-msg-bearer-sentinel", type="chat"
                ),
                access_token=TOKEN,
            )
        assert leaked.value.code is ErrorCode.PAYLOAD_SNAPSHOT_INVALID


def test_live_message_adapter_success_and_auth_failures() -> None:
    seen: list[tuple[str, str, str | None, dict[str, object]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(
            (
                request.method,
                str(request.url),
                request.headers.get("authorization"),
                json.loads(request.content.decode("utf-8")),
            )
        )
        return httpx2.Response(200, json=_ok_body())

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        adapter = build_live_wps_message_adapter(
            wps_mode="live",
            workbench_origin=WORKBENCH_ORIGIN,
            sleeper=lambda _dt: None,
            limiter=_limiter(),
            client=client,
        )
        receipt = adapter.send(_payload(), receiver=_receiver(), access_token=TOKEN)
        assert receipt.message_id == "msg-001"
        assert receipt.chat_id == "chat-123"
        assert seen[0][0] == "POST"
        assert seen[0][1] == "https://openapi.wps.cn/v7/messages/create"
        assert seen[0][2] == f"Bearer {TOKEN}"
        assert seen[0][3]["type"] == "card"

    for status, expected_code in ((401, ErrorCode.AUTH_FAILED), (403, ErrorCode.PERMISSION_DENIED)):
        calls = [0]

        def fail_auth(
            _r: httpx2.Request, code: int = status, counter: list[int] = calls
        ) -> httpx2.Response:
            counter[0] += 1
            return httpx2.Response(code, text="denied")

        with httpx2.Client(transport=httpx2.MockTransport(fail_auth)) as client:
            adapter = build_live_wps_message_adapter(
                wps_mode="live",
                workbench_origin=WORKBENCH_ORIGIN,
                sleeper=lambda _dt: None,
                limiter=_limiter(),
                client=client,
            )
            with pytest.raises(WpsSyncError) as err:
                adapter.send(_payload(), receiver=_receiver(), access_token=TOKEN)
            assert err.value.code is expected_code
            assert calls[0] == 1


@pytest.mark.parametrize("status_code", [500, 502, 503])
def test_live_message_adapter_5xx_is_possibly_delivered_without_retry(status_code: int) -> None:
    calls = [0]

    def handler(_r: httpx2.Request) -> httpx2.Response:
        calls[0] += 1
        return httpx2.Response(status_code, text=f"upstream error {TOKEN}")

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        adapter = build_live_wps_message_adapter(
            wps_mode="live",
            workbench_origin=WORKBENCH_ORIGIN,
            sleeper=lambda _dt: None,
            limiter=_limiter(),
            retry_policy=BackoffPolicy(max_attempts=3, base_seconds=0.01, max_seconds=1.0),
            client=client,
        )
        with pytest.raises(WpsTransportError) as err:
            adapter.send(_payload(), receiver=_receiver(), access_token=TOKEN)
        assert err.value.possibly_delivered is True
        assert err.value.transport_code is TransportCode.SERVER_ERROR
        assert TOKEN not in str(err.value)
        assert calls[0] == 1


def test_live_message_adapter_retries_429_and_handles_transport_timeout() -> None:
    calls = [0]
    sleeps: list[float] = []

    def handler(_r: httpx2.Request) -> httpx2.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx2.Response(429, headers={"Retry-After": "0"}, text="rate limited")
        return httpx2.Response(200, json=_ok_body())

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        adapter = build_live_wps_message_adapter(
            wps_mode="live",
            workbench_origin=WORKBENCH_ORIGIN,
            sleeper=sleeps.append,
            limiter=_limiter(),
            retry_policy=BackoffPolicy(max_attempts=3, base_seconds=0.01, max_seconds=1.0),
            client=client,
        )
        receipt = adapter.send(_payload(), receiver=_receiver(), access_token=TOKEN)
        assert receipt.message_id == "msg-001"
        assert calls[0] == 2

    def timeout_handler(_r: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout(f"timeout {TOKEN}")

    with httpx2.Client(transport=httpx2.MockTransport(timeout_handler)) as client:
        adapter = build_live_wps_message_adapter(
            wps_mode="live",
            workbench_origin=WORKBENCH_ORIGIN,
            sleeper=lambda _dt: None,
            limiter=_limiter(),
            client=client,
        )
        with pytest.raises(WpsTransportError) as err:
            adapter.send(_payload(), receiver=_receiver(), access_token=TOKEN)
        assert err.value.possibly_delivered is True
        assert err.value.transport_code is TransportCode.TIMEOUT
        assert TOKEN not in str(err.value)


def test_proxy_compose_egress_private_isolation_and_base_compose_untouched() -> None:
    base = json.loads((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert base["networks"]["private"]["internal"] is True
    assert "egress" not in base["networks"]
    assert base["services"]["app"]["environment"]["WPS_MODE"] == "mock"

    overlay = (ROOT / "deploy/proxy/docker-compose.proxy.yml").read_text(encoding="utf-8")
    assert "egress:" in overlay
    assert "WPS_MODE:" in overlay
    assert "WPS_APP_ID:" in overlay
    assert "WPS_APP_SECRET:" in overlay
    assert "WPS_REDIRECT_URI:" in overlay
    assert overlay.count("- egress") == 3
    assert overlay.count("- private") == 3
    assert "PROXY_HTTPS_PORT" in overlay
    assert "NGINX_CONF_PATH" in overlay
    assert "NGINX_CERTS_DIR" in overlay
