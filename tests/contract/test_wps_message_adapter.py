"""WPS enterprise messages are exercised entirely through MockTransport."""

import json
import traceback
from collections.abc import Callable, Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from test_judgment_access_api import (
    FIELD_NAME,
    ITEM_CODE,
    _post,
    _seed_batch,
    _seed_spec_item,
    _seed_spec_version,
)

from src.adapters.wps import message_adapter
from src.adapters.wps.errors import ErrorCode, TransportCode, WpsSyncError, WpsTransportError
from src.adapters.wps.message_adapter import (
    AlertCardPayload,
    MessageReceipt,
    MessageReceiver,
    WpsMessageAdapter,
)
from src.adapters.wps.ratelimit import TokenBucket
from src.adapters.wps.retry import DEFAULT_BACKOFF_POLICY, BackoffPolicy, rejection_fact_of
from src.application.judgment_alert_simulation import AlertSimulationService
from src.application.judgment_query_service import JudgmentAlertCandidate, JudgmentQueryService

_TOKEN = "synthetic-msg-credential"
_ORIGIN = "https://x20.example.test"
_RECEIVER = MessageReceiver("oc_synthetic_group", "chat")
_SUMMARY: dict[str, object] = {
    "batch_id": "syn-batch",
    "run_id": "syn-run",
    "alert_key": "a" * 64,
    "trigger": "ctq_failed",
    "failed_records": 2,
    "ctq_failed_records": 1,
    "duplicate_records": 1,
}


def _success(**overrides: object) -> httpx2.Response:
    data = {
        "message_id": "msg_synthetic",
        "chat_id": _RECEIVER.receiver_id,
        "ctime": 1748141280,
        "type": "card",
        "content": {"card": {}},
        **overrides,
    }
    return httpx2.Response(200, json={"code": 0, "msg": "success", "data": data})


class OfflineMessageFixture:
    def __init__(self) -> None:
        self.adapters: list[WpsMessageAdapter] = []
        self.waits: list[float] = []
        self.requests: list[httpx2.Request] = []

    def adapter(
        self,
        responder: Callable[[httpx2.Request], httpx2.Response],
        *,
        limiter: TokenBucket | None = None,
        policy: BackoffPolicy = DEFAULT_BACKOFF_POLICY,
        base_url: str = "https://openapi.wps.cn",
    ) -> WpsMessageAdapter:
        def handle(request: httpx2.Request) -> httpx2.Response:
            self.requests.append(request)
            return responder(request)

        adapter = WpsMessageAdapter(
            transport=httpx2.MockTransport(handle),
            workbench_origin=_ORIGIN,
            sleeper=self.waits.append,
            retry_policy=policy,
            limiter=limiter,
            base_url=base_url,
        )
        self.adapters.append(adapter)
        return adapter

    def close(self) -> None:
        for adapter in self.adapters:
            adapter.close()


@pytest.fixture
def offline() -> Iterator[OfflineMessageFixture]:
    test = OfflineMessageFixture()
    try:
        yield test
    finally:
        test.close()


@pytest.mark.parametrize("receiver_type", ["chat", "user"])
def test_message_wire_contract_and_receipt(offline: OfflineMessageFixture, receiver_type) -> None:
    receiver = MessageReceiver(_RECEIVER.receiver_id, receiver_type)
    payload = AlertCardPayload.from_summary({**_SUMMARY, "deep_link": "/#batch=syn-batch"})
    adapter = offline.adapter(lambda _: _success())

    receipt = adapter.send(
        payload, receiver=receiver, access_token=_TOKEN, idempotency_key=payload.alert_key
    )

    assert receipt == MessageReceipt("msg_synthetic", _RECEIVER.receiver_id, 1748141280, "a" * 64)
    [request] = offline.requests
    assert request.method == "POST"
    assert str(request.url) == "https://openapi.wps.cn/v7/messages/create"
    assert request.headers["Authorization"] == f"Bearer {_TOKEN}"
    assert request.headers["Content-Type"] == "application/json"
    assert not any(name.lower().startswith("x-kso-") for name in request.headers)
    assert "idempotency-key" not in request.headers
    assert request.extensions["timeout"] == {"connect": 2.0, "read": 3.0, "write": 3.0, "pool": 1.0}
    body = json.loads(request.content)
    assert set(body) == {"type", "content", "receiver"}
    assert body["type"] == "card"
    assert body["receiver"] == {"receiver_id": receiver.receiver_id, "type": receiver_type}
    assert set(body["content"]) == {"card"}
    card = body["content"]["card"]
    assert card["config"] == {}
    [locale] = card["i18n_items"]
    assert locale["key"] == "zh-CN"
    summary, action = locale["value"]["elements"]
    assert summary["text"]["text"] == {
        "type": "plain",
        "content": "不合格 2 条，CTQ 不合格 1 条，重复标记 1 条",
    }
    [button] = action["action"]["actions"]
    assert button["button"]["text"]["content"] == "去处理"
    assert button["button"]["link"]["url"] == f"{_ORIGIN}/#batch=syn-batch"
    assert _TOKEN.encode() not in request.content
    assert payload.alert_key.encode() not in request.content
    assert payload.run_id.encode() not in request.content


def test_429_then_5xx_retry_with_backoff_and_limiter(offline: OfflineMessageFixture) -> None:
    clock = 0.0
    limiter_waits = []

    def limit_sleep(delay: float) -> None:
        nonlocal clock
        limiter_waits.append(delay)
        clock += delay

    def retry_sleep(delay: float) -> None:
        nonlocal clock
        offline.waits.append(delay)
        clock += delay

    limiter = TokenBucket(sleeper=limit_sleep, rate=1.0, clock=lambda: clock)
    responses = iter(
        [
            httpx2.Response(429, headers={"Retry-After": "0", "Set-Cookie": "ignored=secret"}),
            httpx2.Response(503),
            _success(),
        ]
    )

    def handle(request: httpx2.Request) -> httpx2.Response:
        offline.requests.append(request)
        return next(responses)

    adapter = WpsMessageAdapter(
        transport=httpx2.MockTransport(handle),
        workbench_origin=_ORIGIN,
        sleeper=retry_sleep,
        limiter=limiter,
    )
    try:
        payload = AlertCardPayload.from_summary(_SUMMARY)
        result = adapter.send(payload, receiver=_RECEIVER, access_token=_TOKEN)
        assert result.idempotency_key == payload.alert_key
    finally:
        adapter.close()
    assert len(offline.requests) == 3
    assert offline.waits == [0.0, 1.0]
    assert limiter_waits == [1.0]
    assert len({request.content for request in offline.requests}) == 1
    assert all("cookie" not in request.headers for request in offline.requests)


@pytest.mark.parametrize(
    ("status", "code"), [(429, ErrorCode.RATE_LIMITED), (502, ErrorCode.SERVER_ERROR)]
)
def test_retry_exhaustion_keeps_error_classification(
    offline: OfflineMessageFixture, status, code
) -> None:
    headers = {"Retry-After": "2"} if status == 429 else {}
    adapter = offline.adapter(lambda _: httpx2.Response(status, headers=headers, text=_TOKEN))
    with pytest.raises(WpsSyncError) as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN
        )
    assert error.value.code == code
    assert _TOKEN not in str(error.value)
    assert len(offline.requests) == 3
    if status == 429:
        assert rejection_fact_of(error.value).status_code == 429
        assert offline.waits == [2.0, 2.0]
    else:
        assert isinstance(error.value, WpsTransportError)
        assert error.value.transport_code == TransportCode.SERVER_ERROR
        assert offline.waits == [0.5, 1.0]


def test_retry_after_http_date(
    offline: OfflineMessageFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(message_adapter, "datetime", FrozenDatetime)
    responses = iter(
        [httpx2.Response(429, headers={"Retry-After": "Thu, 01 Jan 2026 00:00:04 GMT"}), _success()]
    )
    adapter = offline.adapter(lambda _: next(responses))
    adapter.send(AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN)
    assert offline.waits == [4.0]


def test_retry_after_exceeding_budget_stops_without_retry(offline: OfflineMessageFixture) -> None:
    adapter = offline.adapter(
        lambda _: httpx2.Response(429, headers={"Retry-After": "4"}),
        policy=BackoffPolicy(max_seconds=3.0),
    )
    with pytest.raises(WpsSyncError, match="Retry-After") as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN
        )
    assert error.value.code == ErrorCode.RATE_LIMITED
    assert len(offline.requests) == 1
    assert offline.waits == []


@pytest.mark.parametrize(
    ("status", "code"), [(401, ErrorCode.AUTH_FAILED), (403, ErrorCode.PERMISSION_DENIED)]
)
def test_auth_failures_are_not_retried(offline: OfflineMessageFixture, status, code) -> None:
    adapter = offline.adapter(lambda _: httpx2.Response(status, json={"msg": f"Bearer {_TOKEN}"}))
    with pytest.raises(WpsSyncError) as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN
        )
    assert error.value.code == code
    assert _TOKEN not in str(error.value)
    assert "Bearer" not in str(error.value)
    assert len(offline.requests) == 1
    assert offline.waits == []


@pytest.mark.parametrize(
    "response",
    [
        lambda: httpx2.Response(200, content=b"invalid"),
        lambda: httpx2.Response(200, content=b'{"code": 0, "code": 0}'),
        lambda: httpx2.Response(200, content=b'{"code": true}'),
        lambda: httpx2.Response(200, content=b'{"code": 0, "data": []}'),
        lambda: _success(message_id=""),
        lambda: _success(message_id=_TOKEN),
        lambda: _success(chat_id="oc_wrong_chat"),
        lambda: _success(ctime=True),
        lambda: _success(type="text"),
        lambda: _success(content={"text": {}}),
    ],
)
def test_invalid_receipt_is_rejected_without_resending(
    offline: OfflineMessageFixture, response
) -> None:
    adapter = offline.adapter(lambda _: response())
    with pytest.raises(WpsSyncError) as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN
        )
    assert error.value.code == ErrorCode.VERIFY_FAILED
    assert _TOKEN not in str(error.value)
    assert len(offline.requests) == 1


def test_wps_application_rejection_is_not_success(offline: OfflineMessageFixture) -> None:
    adapter = offline.adapter(
        lambda _: httpx2.Response(200, json={"code": 400000003, "msg": _TOKEN})
    )
    with pytest.raises(WpsSyncError) as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN
        )
    assert error.value.code == ErrorCode.BAD_REQUEST
    assert _TOKEN not in str(error.value)
    assert len(offline.requests) == 1


def test_timeout_with_unknown_delivery_is_not_retried(offline: OfflineMessageFixture) -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout(f"Bearer {_TOKEN}", request=request)

    adapter = offline.adapter(timeout)
    with pytest.raises(WpsTransportError) as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN
        )
    assert error.value.possibly_delivered
    assert error.value.transport_code == TransportCode.TIMEOUT
    assert _TOKEN not in "".join(traceback.format_exception(error.value))
    assert len(offline.requests) == 1


@pytest.mark.parametrize(
    "patch",
    [
        {"ocr_text": "synthetic raw scan"},
        {"access_token": _TOKEN},
        {_TOKEN: True},
        {"deep_link": "https://x20.example.test/#batch=syn-batch"},
        {"deep_link": "//elsewhere.test/#batch=syn-batch"},
        {"deep_link": "/#batch=syn-other"},
        {"deep_link": "/?token=abc#batch=syn-batch"},
        {"deep_link": "/#batch=syn-batch\n"},
        {"deep_link": "/#batch=syn%2Dbatch"},
        {"batch_id": "a" * 65},
        {"run_id": "run\x00id"},
        {"alert_key": "a" * 65},
        {"trigger": "ctq_failed\u202e"},
        {"trigger": "batch_failed"},
        {"failed_records": True},
        {"ctq_failed_records": 3},
        {"duplicate_records": 2**31},
    ],
)
def test_summary_rejects_unknown_or_unsafe_values(patch) -> None:
    with pytest.raises(WpsSyncError) as error:
        AlertCardPayload.from_summary({**_SUMMARY, **patch})
    assert error.value.code == ErrorCode.PAYLOAD_SNAPSHOT_INVALID
    assert _TOKEN not in str(error.value)


def test_credential_cannot_be_copied_into_syntactically_valid_batch_id(
    offline: OfflineMessageFixture,
) -> None:
    adapter = offline.adapter(lambda _: _success())
    with pytest.raises(WpsSyncError) as error:
        adapter.send(
            AlertCardPayload.from_summary({**_SUMMARY, "batch_id": _TOKEN}),
            receiver=_RECEIVER,
            access_token=_TOKEN,
        )
    assert error.value.code == ErrorCode.PAYLOAD_SNAPSHOT_INVALID
    assert _TOKEN not in str(error.value)
    assert offline.requests == []


@pytest.mark.parametrize(
    "base",
    [
        "https://external.example.com",
        "https://openapi.wps.cn.attacker.com",
        "https://openapi.wps.cn@external.test",
        "http://openapi.wps.cn",
        "https://openapi.wps.cn:444",
        "https://openapi.wps.cn/v7",
        "https://openapi.wps.cn?",
        "https://openapi.wps.cn\n",
    ],
)
def test_unapproved_origin_is_rejected(offline: OfflineMessageFixture, base: str) -> None:
    with pytest.raises(WpsSyncError, match="origin"):
        offline.adapter(lambda _: _success(), base_url=base)
    assert offline.requests == []


def test_controlled_test_origin_and_no_redirect(offline: OfflineMessageFixture) -> None:
    adapter = offline.adapter(
        lambda _: httpx2.Response(307, headers={"Location": "https://external.example.com"}),
        base_url="https://messages.example.test:8443",
    )
    with pytest.raises(WpsSyncError) as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY), receiver=_RECEIVER, access_token=_TOKEN
        )
    assert error.value.code == ErrorCode.BAD_REQUEST
    [request] = offline.requests
    assert str(request.url) == "https://messages.example.test:8443/v7/messages/create"


def test_network_transport_is_rejected() -> None:
    with pytest.raises(WpsSyncError, match="offline mock"):
        WpsMessageAdapter(
            transport=httpx2.BaseTransport(), workbench_origin=_ORIGIN, sleeper=lambda _: None
        )


def test_conflicting_idempotency_key_is_rejected(offline: OfflineMessageFixture) -> None:
    adapter = offline.adapter(lambda _: _success())
    with pytest.raises(WpsSyncError) as error:
        adapter.send(
            AlertCardPayload.from_summary(_SUMMARY),
            receiver=_RECEIVER,
            access_token=_TOKEN,
            idempotency_key="b" * 64,
        )
    assert error.value.code == ErrorCode.OPERATION_KEY_MISMATCH
    assert offline.requests == []


def test_saved_alert_candidate_through_simulation_is_sent_once(
    offline: OfflineMessageFixture,
    api_client: TestClient,
    demo_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    batch = "syn-message-alert"
    _seed_batch(
        demo_factory,
        batch_id=batch,
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, is_ctq=True)
    result = _post(api_client, batch, field_item_map={FIELD_NAME: ITEM_CODE})
    assert result.status_code == 200
    saved = JudgmentQueryService(demo_factory).preview_alert(batch).candidate
    assert saved is not None and saved.ctq_failed_records == 1

    receipt_keys = []
    adapter = offline.adapter(lambda _: _success())

    def sink(candidate: JudgmentAlertCandidate) -> None:
        assert candidate == saved
        payload = AlertCardPayload.from_summary({"batch_id": batch, **asdict(candidate)})
        receipt = adapter.send(payload, receiver=_RECEIVER, access_token=_TOKEN)
        receipt_keys.append(receipt.idempotency_key)

    ledger = tmp_path / "alert-simulation.sqlite"
    first = AlertSimulationService(demo_factory, ledger, sink).run(batch)
    second = AlertSimulationService(demo_factory, ledger, sink).run(batch)
    assert first == second
    assert first.status == "delivered"
    assert receipt_keys == [first.alert_key] == [saved.alert_key]
    [request] = offline.requests
    assert f"{_ORIGIN}/#batch={batch}".encode() in request.content
