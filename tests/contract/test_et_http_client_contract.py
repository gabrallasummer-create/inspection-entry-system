"""真实库绑定段A · httpx2 注入 client 契约测试（dev-only httpx2 + 显式 MockTransport；无网络）。

对应《真实库绑定A-离线限定实施单》：
  1. 流式限长：stream=True 逐块累计，超 max_body_bytes 立即停 + 安全异常；
     finally 关 response 不关 client。
  2. timeout 走 Request.extensions["timeout"] 四项（核实际），不用 send(timeout=...)。
  3. 防默认污染：独立 httpx2.Request + auth=None；
     带默认 params/cookies/Header/Auth/Hook 的 client 不污染。
  4. 禁跳转按实际 send 参数 follow_redirects=False；不自动重试。
  5. 实际 send 异常保守 possibly_delivered=True；固定 EvidenceCode；
     不 str(exc)；KI/SE 放过但归还 response。
  6. 脱敏：公开异常/diag/calls 不泄 str(exc)/rawrequest；401/429/5xx 为响应事实。
  7. Hook 旁路（Codex 初核）：构造与每次 send 前拒绝非空 request/response hooks
     （含构造后外部追加）；拒绝在任何 Mock handler 调用前，计数 0。
  8. Mock-only：所用 transport/mounts 必须为 MockTransport（默认网络 Client、
     自建非网络 transport、非 Mock mounts 均构造即拒，不发送）。
  9. close 失败安全收口：固定 EvidenceCode/True，不覆盖在途异常与 KI/SE 语义。

**阶段边界**：仅 dev-only httpx2 + MockTransport，无网络/DB/token/OAuth/签名；不宣称生产可用性。
"""

from __future__ import annotations

import httpx2
import pytest

from src.adapters.wps.et_http_client import HttpxBindingClient
from src.adapters.wps.et_http_policy import TimeoutPolicy
from src.adapters.wps.et_http_transport import (
    EvidenceCode,
    InjectedTransportError,
    RawHttpResponse,
)


class _Stream(httpx2.SyncByteStream):
    """可控流：分块产出，可中途抛异常，可跟踪 close/读取块数。"""

    def __init__(self, chunks, exc: Exception | None = None) -> None:
        self._chunks = list(chunks)
        self._exc = exc
        self.closed = False
        self.read_count = 0

    def __iter__(self):
        for chunk in self._chunks:
            self.read_count += 1
            yield chunk
        if self._exc is not None:
            raise self._exc

    def close(self) -> None:
        self.closed = True


class _Handler:
    """MockTransport handler：记录请求，按脚本返回 Response 或抛异常。"""

    def __init__(self, response=None, exc: Exception | None = None) -> None:
        self.requests: list[httpx2.Request] = []
        self.response = response
        self.exc = exc
        self.count = 0

    def __call__(self, request: httpx2.Request):
        self.requests.append(request)
        self.count += 1
        if self.exc is not None:
            raise self.exc
        return self.response


def make_binding(handler: _Handler, max_body_bytes: int = 65536, **client_kw) -> HttpxBindingClient:
    client = httpx2.Client(transport=httpx2.MockTransport(handler), **client_kw)
    return HttpxBindingClient(client=client, max_body_bytes=max_body_bytes)


def tp() -> TimeoutPolicy:
    return TimeoutPolicy(connect=1.0, read=2.0, write=2.0, pool=1.0)


def do_send(binding: HttpxBindingClient, **over):
    kw: dict[str, object] = dict(
        method="GET",
        url="https://kdocs.example.com/v7/sheets/FID/worksheets",
        query=[("row_from", "0")],
        headers={"Authorization": "Bearer S"},
        timeout=tp(),
        follow_redirects=False,
    )
    kw.update(over)
    return binding.send(**kw)  # type: ignore[arg-type]


# --------------------------------------------- positive + timeout ext


def test_positive_returns_raw_response() -> None:
    handler = _Handler(
        httpx2.Response(200, headers={"Content-Type": "application/json"}, content=b'{"a":1}')
    )
    binding = make_binding(handler)
    resp = do_send(binding)
    assert isinstance(resp, RawHttpResponse)
    assert resp.status_code == 200
    assert resp.body == b'{"a":1}'
    assert handler.count == 1
    req = handler.requests[0]
    assert req.method == "GET"
    assert "row_from=0" in str(req.url)
    assert req.headers.get("Authorization") == "Bearer S"


def test_timeout_extensions_four_items() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx2.Request):
        captured["timeout"] = request.extensions.get("timeout")
        return httpx2.Response(200, content=b"{}")

    binding = make_binding(handler)
    do_send(binding)
    timeout = captured["timeout"]
    assert isinstance(timeout, httpx2.Timeout)
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (1.0, 2.0, 2.0, 1.0)


def test_streaming_body_assembled() -> None:
    stream = _Stream([b'{"a":', b"1}"])
    handler = _Handler(httpx2.Response(200, stream=stream))
    binding = make_binding(handler)
    resp = do_send(binding)
    assert resp.body == b'{"a":1}'
    assert stream.read_count == 2


# --------------------------------------------------------------------------- streaming length limit


def test_over_limit_stops_and_safe_exception() -> None:
    stream = _Stream([b"12345", b"67890", b"X"])  # 第 2 块即超 max_body_bytes=6
    handler = _Handler(httpx2.Response(200, stream=stream))
    binding = make_binding(handler, max_body_bytes=6)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.possibly_delivered is True  # 保守
    assert ei.value.evidence_code is EvidenceCode.TRANSPORT
    assert stream.closed is True  # response 被关
    assert stream.read_count == 2  # 读到超限块即停，未读第 3 块


def test_read_error_conservative_and_closed() -> None:
    stream = _Stream([b"abc"], exc=httpx2.ReadError("mid-read boom"))
    handler = _Handler(httpx2.Response(200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.possibly_delivered is True
    assert ei.value.evidence_code is EvidenceCode.CONNECTION_REFUSED  # ReadError → NetworkError
    assert stream.closed is True


# --------------------------------------------- close response not client


def test_response_closed_client_not_closed() -> None:
    stream = _Stream([b"{}"])
    handler = _Handler(httpx2.Response(200, stream=stream))
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    binding = HttpxBindingClient(client=client, max_body_bytes=65536)
    do_send(binding)
    assert stream.closed is True
    assert client.is_closed is False  # 不关 client


# --------------------------------------------------------------------------- pollution


def test_default_pollution_rejected() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx2.Request):
        captured["url"] = str(request.url)
        captured["headers"] = {k.lower(): v for k, v in request.headers.items()}
        return httpx2.Response(200, content=b"{}")

    binding = make_binding(
        handler,
        params={"pollute_param": "1"},
        headers={"X-Pollute": "yes"},
        cookies={"pollute_cookie": "1"},
        auth=httpx2.BasicAuth("u", "p"),
    )
    do_send(binding)
    assert "pollute_param" not in str(captured["url"])
    assert "x-pollute" not in captured["headers"]
    assert "cookie" not in captured["headers"]
    assert captured["headers"].get("authorization") == "Bearer S"  # 非默认 BasicAuth


# --------------------------------------------------------------------------- hook bypass


def _polluting_hook(request: httpx2.Request) -> httpx2.Request:
    """复现 Codex 探针：request hook 改 host + 加污染 Header。"""
    request.url = httpx2.URL("https://other.example/changed")
    request.headers["x-polluted"] = "yes"
    return request


@pytest.mark.parametrize("hook_kind", ["request", "response"])
def test_nonempty_hooks_rejected_at_construction(hook_kind: str) -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    hook = _polluting_hook if hook_kind == "request" else (lambda r: r)
    client = httpx2.Client(
        transport=httpx2.MockTransport(handler),
        event_hooks={hook_kind: [hook]},
    )
    with pytest.raises(ValueError):
        HttpxBindingClient(client=client, max_body_bytes=65536)
    assert handler.count == 0  # 构造即拒，未发送


def test_request_hook_added_after_construction_rejected_before_send() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    binding = HttpxBindingClient(client=client, max_body_bytes=65536)  # 构造时无 hook：合法
    client.event_hooks["request"].append(_polluting_hook)  # 构造后外部追加（TOCTOU）
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.possibly_delivered is False  # 未发送
    assert handler.count == 0  # 拒绝在任何 Mock handler 调用前


def test_response_hook_added_after_construction_rejected_before_send() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    binding = HttpxBindingClient(client=client, max_body_bytes=65536)
    client.event_hooks["response"].append(lambda r: r)  # 构造后外部追加
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.possibly_delivered is False
    assert handler.count == 0


def test_legal_no_hook_path_one_call() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    binding = make_binding(handler)
    do_send(binding)
    assert handler.count == 1  # 无 hook 合法路径恰好 1 次


def test_event_hooks_non_mapping_rejected() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client._event_hooks = "not-a-mapping"  # 类型异常 ⇒ 无法核验为空 ⇒ 拒
    with pytest.raises(ValueError):
        HttpxBindingClient(client=client, max_body_bytes=65536)
    assert handler.count == 0


# --------------------------------------------------------------------------- Mock-only transport


class _CountingTransport(httpx2.BaseTransport):
    """非网络自建计数 transport：被使用即失败（证明绑定拒绝非 MockTransport）。"""

    def __init__(self) -> None:
        self.count = 0

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        self.count += 1
        raise AssertionError("non-Mock transport must never be used")


def test_default_network_client_rejected_without_sending() -> None:
    client = httpx2.Client()  # 默认 HTTPTransport（网络路径）；只核类型，不发送
    with pytest.raises(ValueError):
        HttpxBindingClient(client=client, max_body_bytes=65536)
    client.close()


def test_custom_non_network_transport_rejected() -> None:
    counter = _CountingTransport()
    client = httpx2.Client(transport=counter)
    with pytest.raises(ValueError):
        HttpxBindingClient(client=client, max_body_bytes=65536)
    assert counter.count == 0  # 构造即拒，未触达 transport


def test_non_mock_mounts_rejected() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    client = httpx2.Client(
        transport=httpx2.MockTransport(handler),
        mounts={"https://other.example": _CountingTransport()},
    )
    with pytest.raises(ValueError):
        HttpxBindingClient(client=client, max_body_bytes=65536)
    client.close()


def test_transport_swapped_after_construction_rejected_before_send() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    binding = HttpxBindingClient(client=client, max_body_bytes=65536)
    client._transport = _CountingTransport()  # 外部换成非 Mock（顺序性修改）
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.possibly_delivered is False
    assert handler.count == 0


def test_mounts_non_mapping_rejected() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    client._mounts = None  # 类型异常 ⇒ 无法核验 mounts ⇒ 拒（fail-closed）
    with pytest.raises(ValueError):
        HttpxBindingClient(client=client, max_body_bytes=65536)


# --------------------------------------------------------------------------- close failure


class _BadCloseStream(httpx2.SyncByteStream):
    """MockStream 故障：流正常产出，但 close() 抛原始 Exception（原文含敏感串）。"""

    def __init__(self, chunks) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def __iter__(self):
        yield from self._chunks

    def close(self) -> None:
        self.closed = True
        raise RuntimeError("close boom Bearer SECRET-CLOSE-LEAK")


class _LateCloseBoomResponse(httpx2.Response):
    """首次 close() 正常（httpx2 iter_raw 收尾调用），其后 close() 抛指定异常。

    精确隔离**绑定 finally 里的 response.close()** 失败：首次由库内部迭代收尾消费，
    第二次才由绑定 finally 触发 ⇒ 区分「库内迭代期 close」与「绑定 finally close」。
    """

    def __init__(self, boom: BaseException, *args, **kwargs) -> None:
        self._boom = boom
        self.close_calls = 0
        super().__init__(*args, **kwargs)

    def close(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            super().close()
            return
        raise self._boom


def test_stream_close_failure_during_read_is_safely_mapped() -> None:
    # MockStream 故障：迭代收尾时 stream.close() 抛 ⇒ 安全映射，不泄漏原文。
    stream = _BadCloseStream([b"{}"])
    handler = _Handler(httpx2.Response(200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.possibly_delivered is True
    assert ei.value.evidence_code is EvidenceCode.TRANSPORT
    assert "SECRET-CLOSE-LEAK" not in str(ei.value)
    assert "SECRET-CLOSE-LEAK" not in repr(ei.value)


def test_close_failure_safe_collection_on_success() -> None:
    # 绑定 finally 的 response.close() 失败（成功路径、无在途异常）⇒ 固定码/True 收口。
    stream = _Stream([b"{}"])
    boom = RuntimeError("close boom Bearer SECRET-CLOSE-LEAK")
    handler = _Handler(_LateCloseBoomResponse(boom, 200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.possibly_delivered is True  # 固定 True
    assert ei.value.evidence_code is EvidenceCode.TRANSPORT
    assert stream.closed is True  # response 资源已归还
    assert "SECRET-CLOSE-LEAK" not in str(ei.value)
    assert "SECRET-CLOSE-LEAK" not in repr(ei.value)


def test_close_failure_does_not_override_inflight_exception() -> None:
    stream = _Stream([b"abc"], exc=httpx2.ReadError("mid-read boom"))
    boom = RuntimeError("close boom Bearer SECRET-CLOSE-LEAK")
    handler = _Handler(_LateCloseBoomResponse(boom, 200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.evidence_code is EvidenceCode.CONNECTION_REFUSED  # 原异常优先
    assert stream.closed is True
    assert "SECRET-CLOSE-LEAK" not in str(ei.value)
    assert "SECRET-CLOSE-LEAK" not in repr(ei.value)


def test_close_failure_does_not_convert_keyboard_interrupt() -> None:
    stream = _Stream([b"{"], exc=KeyboardInterrupt())
    boom = RuntimeError("close boom Bearer SECRET-CLOSE-LEAK")
    handler = _Handler(_LateCloseBoomResponse(boom, 200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(KeyboardInterrupt):
        do_send(binding)
    assert stream.closed is True


def test_close_failure_does_not_convert_system_exit() -> None:
    stream = _Stream([b"{"], exc=SystemExit())
    boom = RuntimeError("close boom Bearer SECRET-CLOSE-LEAK")
    handler = _Handler(_LateCloseBoomResponse(boom, 200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(SystemExit):
        do_send(binding)
    assert stream.closed is True


@pytest.mark.parametrize("exc_cls", [KeyboardInterrupt, SystemExit])
def test_close_raising_ki_se_passthrough(exc_cls: type[BaseException]) -> None:
    # 绑定 finally 的 response.close() 自身抛 KI/SE：按原语义放行，不转安全异常、不吞。
    stream = _Stream([b"{}"])
    handler = _Handler(_LateCloseBoomResponse(exc_cls(), 200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(exc_cls):
        do_send(binding)
    assert stream.closed is True


# --------------------------------------------------------------------------- redirect / retry


@pytest.mark.parametrize("status", [301, 302, 307])
def test_no_redirect_one_request(status: int) -> None:
    seen = {"n": 0}

    def handler(request: httpx2.Request):
        seen["n"] += 1
        if seen["n"] == 1:
            return httpx2.Response(
                status, headers={"Location": "https://kdocs.example.com/next"}, content=b""
            )
        return httpx2.Response(200, content=b'{"followed":1}')

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    binding = HttpxBindingClient(client=client, max_body_bytes=65536)
    resp = do_send(binding)
    assert resp.status_code == status
    assert seen["n"] == 1  # 不跟随、不重发


def test_no_auto_retry_on_timeout() -> None:
    handler = _Handler(exc=httpx2.ConnectTimeout("boom"))
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.evidence_code is EvidenceCode.TIMEOUT
    assert ei.value.possibly_delivered is True
    assert handler.count == 1  # 不自动重试


# --------------------------------------------- exception mapping


@pytest.mark.parametrize(
    "exc,code",
    [
        (httpx2.ConnectTimeout("x"), EvidenceCode.TIMEOUT),
        (httpx2.ReadTimeout("x"), EvidenceCode.TIMEOUT),
        (httpx2.WriteTimeout("x"), EvidenceCode.TIMEOUT),
        (httpx2.PoolTimeout("x"), EvidenceCode.TIMEOUT),
        (httpx2.ConnectError("x"), EvidenceCode.CONNECTION_REFUSED),
        (httpx2.ReadError("x"), EvidenceCode.CONNECTION_REFUSED),
        (httpx2.RemoteProtocolError("x"), EvidenceCode.PROTOCOL),
        (httpx2.LocalProtocolError("x"), EvidenceCode.PROTOCOL),
        (httpx2.TransportError("x"), EvidenceCode.TRANSPORT),
        (RuntimeError("x"), EvidenceCode.TRANSPORT),
    ],
)
def test_exception_mapping_conservative_true(exc: Exception, code: EvidenceCode) -> None:
    handler = _Handler(exc=exc)
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert ei.value.evidence_code is code
    assert ei.value.possibly_delivered is True  # 一律保守 True，不依名判 False


def test_unknown_exception_no_str_leak() -> None:
    handler = _Handler(exc=RuntimeError("Authorization: Bearer SECRET-LEAK"))
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding)
    assert "SECRET-LEAK" not in str(ei.value.evidence_code)


# --------------------------------------------------------------------------- KI / SE


def test_keyboard_interrupt_passthrough() -> None:
    stream = _Stream([b"{"], exc=KeyboardInterrupt())
    handler = _Handler(httpx2.Response(200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(KeyboardInterrupt):
        do_send(binding)
    assert stream.closed is True  # response 资源归还


def test_system_exit_passthrough() -> None:
    stream = _Stream([b"{"], exc=SystemExit())
    handler = _Handler(httpx2.Response(200, stream=stream))
    binding = make_binding(handler)
    with pytest.raises(SystemExit):
        do_send(binding)
    assert stream.closed is True


# --------------------------------------------------------------------------- follow_redirects guard


def test_follow_redirects_true_rejected_before_send() -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    binding = make_binding(handler)
    with pytest.raises(InjectedTransportError) as ei:
        do_send(binding, follow_redirects=True)
    assert ei.value.possibly_delivered is False  # 未发送
    assert handler.count == 0


# --------------------------------------------- status facts


@pytest.mark.parametrize("status", [401, 429, 503])
def test_auth_ratelimit_server_are_response_facts(status: int) -> None:
    handler = _Handler(httpx2.Response(status, content=b'{"e":1}'))
    binding = make_binding(handler)
    resp = do_send(binding)
    assert resp.status_code == status
    assert resp.body == b'{"e":1}'


@pytest.mark.parametrize("bad", [True, 0, -1, 1.5])
def test_max_body_bytes_validation(bad: object) -> None:
    handler = _Handler(httpx2.Response(200, content=b"{}"))
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    with pytest.raises((ValueError, TypeError)):
        HttpxBindingClient(client=client, max_body_bytes=bad)  # type: ignore[arg-type]
