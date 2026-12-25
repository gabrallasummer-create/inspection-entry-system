"""S2-a2 · et 真实出网边界纯离线契约测试（注入 Fake；无 httpx/网络/DB/token/签名）。

对应《S2a2离线限定实施单》+《S2a2独立初核-Query接入返修单》：
  1. client.send 只接**无 `?` 的 URL** + 独立有序 query（禁双拼）；range_data 四键
     **row_from/row_to/col_from/col_to**（= 冻结 S1 `EtSheetAdapter.find_rows` 官方字段，非自造）；
     strict-ASCII 无前导零、row_from<=row_to/col_from<=col_to、坐标/跨度/项数上限、
     worksheet_id 严格 integer 无前导零 + 上限。
  2. 固定安全 Diagnostic（take_diagnostics 取清、仅固定 code）；**不改 EtResponse**；
     status/header 类型严查（bool status 拒）；invalid body 保 status + json_body=None；
     严拒 NaN/Inf/UTF8错/嵌套重复键、body 大小上限先限再解析。
  3. 冻结 WpsTransportError + TransportCode；注入异常带严格 bool delivery + **固定 EvidenceCode**
     （禁任意 str、消费前复核）；
     未知异常安全收口 possibly_delivered=True、不泄 str(exc)、不吞 KI/SE。
  4. 最终 URL 复核；请求 header 仅 str 禁 CR/LF；QueryLimits/max_body_bytes 严格正整数；
     Mapping 校验时快照。常驻组合用例：真实 EtSheetAdapter.find_rows → HttpTransport → Fake。

**阶段边界**：仅离线注入 Fake，非真实 HTTP 客户端接入；不 import httpx、不发真实请求、
不改任何既有/冻结文件、不读 token、不连 DB。
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from src.adapters.wps.errors import TransportCode, WpsTransportError
from src.adapters.wps.et_http_policy import (
    SignatureState,
    TimeoutPolicy,
    WpsHttpPolicyError,
)
from src.adapters.wps.et_http_transport import (
    DiagnosticCode,
    EvidenceCode,
    HttpTransport,
    InjectedConnectionError,
    InjectedHttpClient,
    InjectedProtocolError,
    InjectedTimeout,
    InjectedTransportError,
    QueryLimits,
    RawHttpResponse,
    assert_final_url_safe,
    take_diagnostics,
)
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtSheetAdapter, EtTargets
from src.adapters.wps.et_transport import EtRequest, EtResponse, Transport
from src.adapters.wps.ratelimit import TokenBucket

HOST = "kdocs.example.com"
ALLOWED_PORTS = frozenset({443})
BASE_URL = "https://kdocs.example.com"


class FakeClient:
    """测试用内存 client：记录实际收到的入参，可脚本化返回 / 抛异常。**非真实客户端**。"""

    def __init__(
        self,
        response: RawHttpResponse | None = None,
        exc: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, object]] = []
        self.closed = False
        self._response = response if response is not None else RawHttpResponse(200, {}, b"{}")
        self._exc = exc

    def send(self, method, url, *, query, headers, timeout, follow_redirects):  # type: ignore[no-untyped-def]
        self.calls.append(
            {
                "method": method,
                "url": url,
                "query": tuple(query),
                "headers": headers,  # 存引用：缺快照的变异会被「send 后改原 dict」测出
                "timeout": timeout,
                "follow_redirects": follow_redirects,
            }
        )
        if self._exc is not None:
            raise self._exc
        return self._response

    def close(self) -> None:
        self.closed = True


def default_limits() -> QueryLimits:
    return QueryLimits(
        max_row_index=1_000_000,
        max_col_index=1_000_000,
        max_rows_per_read=10_000,
        max_cols_per_read=10_000,
        max_cells_per_read=1_000_000,
        max_worksheet_id=100_000,
        max_value_len=9,
    )


def make_transport(client: InjectedHttpClient, **over: object) -> HttpTransport:
    kw: dict[str, object] = dict(
        base_url=BASE_URL,
        host_whitelist=frozenset({HOST}),
        allowed_ports=ALLOWED_PORTS,
        signature_state=SignatureState.OFF,
        has_signer_capability=False,
        timeout=TimeoutPolicy(connect=1.0, read=2.0, write=2.0, pool=1.0),
        query_limits=default_limits(),
        max_body_bytes=65536,
    )
    kw.update(over)
    return HttpTransport(client, **kw)  # type: ignore[arg-type]


def list_request(**over: object) -> EtRequest:
    kw: dict[str, object] = dict(method="GET", path="/v7/sheets/FID/worksheets")
    kw.update(over)
    return EtRequest(**kw)  # type: ignore[arg-type]


def range_request(query: object | None = None, **over: object) -> EtRequest:
    if query is None:
        query = {"row_from": "0", "row_to": "9", "col_from": "0", "col_to": "4"}
    kw: dict[str, object] = dict(
        method="GET", path="/v7/sheets/FID/worksheets/7/range_data", query=query
    )
    kw.update(over)
    return EtRequest(**kw)  # type: ignore[arg-type]


def ok_json(obj: str = '{"a":1}') -> RawHttpResponse:
    return RawHttpResponse(200, {}, obj.encode("utf-8"))


def ok_range_response() -> RawHttpResponse:
    """合法 range_data 响应（供常驻组合用例的 EtSheetAdapter.find_rows 解析）。"""
    body = {
        "code": 0,
        "msg": "ok",
        "data": {
            "range_data": [
                {
                    "row_from": 2,
                    "row_to": 2,
                    "col_from": 1,
                    "col_to": 1,
                    "is_cell_pic": False,
                    "original_cell_value": "v",
                    "cell_text": "v",
                }
            ]
        },
    }
    return RawHttpResponse(200, {}, json.dumps(body).encode("utf-8"))


@pytest.fixture(autouse=True)
def _clear_diag():
    take_diagnostics()
    yield
    take_diagnostics()


# --------------------------------------------------------------------------- protocol


def test_transport_conforms_via_real_call() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    assert isinstance(t, Transport)
    assert isinstance(t.send(list_request()), EtResponse)


def test_etresponse_shape_unchanged_no_evidence_field() -> None:
    fields = {f.name for f in dataclasses.fields(EtResponse)}
    assert fields == {"status_code", "headers", "json_body"}


# --------------------------------------------------------------------------- positive


def test_positive_list_no_query_no_questionmark() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    resp = t.send(list_request())
    assert resp.status_code == 200
    assert resp.json_body == {"a": 1}
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["url"] == "https://kdocs.example.com/v7/sheets/FID/worksheets"
    assert "?" not in str(call["url"])
    assert call["query"] == ()
    assert call["follow_redirects"] is False
    assert client.closed is False


def test_positive_range_official_keys_ordered_not_double() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    t.send(range_request())
    call = client.calls[0]
    assert "?" not in str(call["url"])
    assert call["url"] == "https://kdocs.example.com/v7/sheets/FID/worksheets/7/range_data"
    # 官方四键，按键名确定性排序，单独传入（不拼 URL）。
    assert call["query"] == (("col_from", "0"), ("col_to", "4"), ("row_from", "0"), ("row_to", "9"))
    assert len(client.calls) == 1


def test_positive_bearer_header_sent_inmemory_but_not_leaked() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    secret = "Bearer SECRET-TOKEN-XYZ"
    t.send(list_request(headers={"Authorization": secret}))
    assert client.calls[0]["headers"]["Authorization"] == secret
    assert "SECRET-TOKEN-XYZ" not in repr(take_diagnostics())


# --------------------------------------------- resident combo S1->a2->Fake


def test_resident_combo_s1_official_keys_pass_exactly_once() -> None:
    """真实 EtSheetAdapter.find_rows → HttpTransport → Fake：官方四键恰好传递一次。"""
    client = FakeClient(ok_range_response())
    http = make_transport(client)
    adapter = EtSheetAdapter(
        targets=EtTargets(worksheets_by_file={"FID": frozenset({7})}),
        transport=http,
        range_limits=EtRangeLimits(
            max_row_index=1_000_000,
            max_col_index=1_000_000,
            max_rows_per_read=10_000,
            max_cols_per_read=10_000,
            max_cells_per_read=1_000_000,
            max_worksheet_id=100_000,
            max_range_data_items=1000,
            max_worksheet_items=1000,
        ),
        limiter=TokenBucket(sleeper=lambda _s: None),
        headers={},
    )
    cells = adapter.find_rows("FID", "7", "range:2:5:1:3")
    assert len(client.calls) == 1  # 合法计数 1
    call = client.calls[0]
    assert "?" not in str(call["url"])  # 无 URL/query 双拼
    assert call["query"] == (("col_from", "1"), ("col_to", "3"), ("row_from", "2"), ("row_to", "5"))
    assert call["follow_redirects"] is False
    assert client.closed is False
    assert len(cells) == 1  # 整条 S1→a2→Fake 链路通，解析出单元格


def test_invented_keys_rejected_zero_send() -> None:
    """自造 r0/r1/c0/c1 键一律拒、Fake 0 发送（对齐 Codex 探针 invented 侧）。"""
    client = FakeClient(ok_json())
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(range_request(query={"r0": "0", "r1": "9", "c0": "0", "c1": "4"}))
    assert len(client.calls) == 0


# --------------------------------------------------------------------------- query validation


@pytest.mark.parametrize(
    "bad",
    [
        {"row_from": "0", "row_to": "9", "col_from": "0"},  # 缺 col_to
        {"row_from": "0", "row_to": "9", "col_from": "0", "col_to": "4", "z": "1"},  # 未知键
        {"row_from": "00", "row_to": "9", "col_from": "0", "col_to": "4"},  # 前导零
        {"row_from": "-1", "row_to": "9", "col_from": "0", "col_to": "4"},  # 负
        {"row_from": "1e3", "row_to": "9", "col_from": "0", "col_to": "4"},  # 非十进制
        {"row_from": "９", "row_to": "9", "col_from": "0", "col_to": "4"},  # 非 ASCII
        {"row_from": "9", "row_to": "0", "col_from": "0", "col_to": "4"},  # row_from>row_to
        {"row_from": "0", "row_to": "9", "col_from": "4", "col_to": "0"},  # col_from>col_to
        {"row_from": "0", "row_to": "2000000", "col_from": "0", "col_to": "4"},  # 行坐标超限
        {"row_from": "0", "row_to": "9", "col_from": "0", "col_to": "2000000"},  # 列坐标超限
        {"row_from": "0", "row_to": "99999", "col_from": "0", "col_to": "4"},  # 行跨度超限
        {"row_from": "0", "row_to": "1000", "col_from": "0", "col_to": "1000"},  # 项数超限
        {"row_from": "1234567890", "row_to": "9", "col_from": "0", "col_to": "4"},  # 值过长
    ],
)
def test_query_invalid_rejected_before_send(bad: dict[str, str]) -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(range_request(query=bad))
    assert len(client.calls) == 0


def test_list_with_query_rejected() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(list_request(query={"x": "1"}))
    assert len(client.calls) == 0


@pytest.mark.parametrize("wid", ["abc", "07", "999999"])  # 非整数 / 前导零 / 超上限(100000)
def test_worksheet_id_rejected(wid: str) -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(range_request(**{"path": f"/v7/sheets/FID/worksheets/{wid}/range_data"}))
    assert len(client.calls) == 0


# --------------------------------------------------------------------------- limits validation


def test_query_limits_reject_non_positive_int() -> None:
    base = dict(
        max_row_index=1000,
        max_col_index=1000,
        max_rows_per_read=100,
        max_cols_per_read=100,
        max_cells_per_read=1000,
        max_worksheet_id=1000,
        max_value_len=9,
    )
    for bad in [True, 0, -1, 1.5, float("nan")]:
        with pytest.raises(WpsHttpPolicyError):
            QueryLimits(**{**base, "max_row_index": bad})  # type: ignore[arg-type]


def test_query_limits_accepts_valid() -> None:
    QueryLimits(
        max_row_index=1,
        max_col_index=1,
        max_rows_per_read=1,
        max_cols_per_read=1,
        max_cells_per_read=1,
        max_worksheet_id=1,
        max_value_len=1,
    )


def test_max_body_bytes_reject_bad() -> None:
    client = FakeClient(ok_json())
    for bad in [True, 0, -1, 1.5, float("nan")]:
        with pytest.raises(WpsHttpPolicyError):
            make_transport(client, max_body_bytes=bad)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- redirect


def test_no_redirects_client_receives_false_and_no_resend() -> None:
    client = FakeClient(RawHttpResponse(302, {}, b""))
    t = make_transport(client)
    resp = t.send(range_request())
    assert resp.status_code == 302
    assert len(client.calls) == 1
    assert client.calls[0]["follow_redirects"] is False


# --------------------------------------------------------------------------- signature


@pytest.mark.parametrize(
    "state,cap",
    [
        (SignatureState.ON, True),
        (SignatureState.ON, False),
        (SignatureState.NOT_GIVEN, False),
    ],
)
def test_signature_not_off_rejected(state: SignatureState, cap: bool) -> None:
    client = FakeClient(ok_json())
    with pytest.raises(WpsHttpPolicyError):
        make_transport(client, signature_state=state, has_signer_capability=cap)


def test_signature_raw_string_rejected() -> None:
    client = FakeClient(ok_json())
    with pytest.raises(WpsHttpPolicyError):
        make_transport(client, signature_state="off")


# --------------------------------------------------------------------------- factory bypass recheck


def test_timeout_direct_dataclass_bad_value_rechecked() -> None:
    client = FakeClient(ok_json())
    with pytest.raises(WpsHttpPolicyError):
        make_transport(client, timeout=TimeoutPolicy(connect=0, read=1, write=1, pool=1))


# --------------------------------------------- exception mapping + evidence


def test_injected_timeout_maps_to_transportcode() -> None:
    client = FakeClient(
        exc=InjectedTimeout(possibly_delivered=False, evidence_code=EvidenceCode.TIMEOUT)
    )
    t = make_transport(client)
    with pytest.raises(WpsTransportError) as ei:
        t.send(list_request())
    assert ei.value.transport_code is TransportCode.TIMEOUT
    assert ei.value.possibly_delivered is False
    assert ei.value.evidence == str(EvidenceCode.TIMEOUT)


def test_injected_connection_refused_maps() -> None:
    client = FakeClient(
        exc=InjectedConnectionError(
            possibly_delivered=False, evidence_code=EvidenceCode.CONNECTION_REFUSED
        )
    )
    t = make_transport(client)
    with pytest.raises(WpsTransportError) as ei:
        t.send(list_request())
    assert ei.value.transport_code is TransportCode.CONNECTION_REFUSED


def test_injected_protocol_error_maps_server_error() -> None:
    client = FakeClient(
        exc=InjectedProtocolError(possibly_delivered=True, evidence_code=EvidenceCode.PROTOCOL)
    )
    t = make_transport(client)
    with pytest.raises(WpsTransportError) as ei:
        t.send(list_request())
    assert ei.value.transport_code is TransportCode.SERVER_ERROR
    assert ei.value.possibly_delivered is True


def test_injected_base_transport_error_maps_server_error() -> None:
    client = FakeClient(
        exc=InjectedTransportError(possibly_delivered=True, evidence_code=EvidenceCode.TRANSPORT)
    )
    t = make_transport(client)
    with pytest.raises(WpsTransportError) as ei:
        t.send(list_request())
    assert ei.value.transport_code is TransportCode.SERVER_ERROR


def test_injected_evidence_code_must_be_safe_enum() -> None:
    with pytest.raises(ValueError):
        InjectedTimeout(possibly_delivered=False, evidence_code="LEAK-SECRET")  # type: ignore[arg-type]


def test_injected_nonbool_delivery_rejected() -> None:
    with pytest.raises(TypeError):
        InjectedTimeout(possibly_delivered=1, evidence_code=EvidenceCode.TIMEOUT)  # type: ignore[arg-type]


def test_evidence_code_field_mutation_safe_at_consumption() -> None:
    """直接改 evidence_code 字段绕过构造 ⇒ 消费前复核用安全兜底，不外泄改写值。"""
    exc = InjectedTimeout(possibly_delivered=True, evidence_code=EvidenceCode.TIMEOUT)
    exc.evidence_code = "LEAK-SECRET"  # type: ignore[assignment]
    client = FakeClient(exc=exc)
    t = make_transport(client)
    with pytest.raises(WpsTransportError) as ei:
        t.send(list_request())
    assert ei.value.transport_code is TransportCode.TIMEOUT
    assert "LEAK-SECRET" not in str(ei.value.evidence)
    assert ei.value.evidence == str(EvidenceCode.UNKNOWN_EXCEPTION)


def test_unknown_exception_safe_catch_no_leak() -> None:
    secret = "Authorization: Bearer LEAK-ME"
    client = FakeClient(exc=RuntimeError(secret))
    t = make_transport(client)
    with pytest.raises(WpsTransportError) as ei:
        t.send(list_request())
    assert ei.value.transport_code is TransportCode.SERVER_ERROR
    assert ei.value.possibly_delivered is True
    assert ei.value.evidence == str(EvidenceCode.UNKNOWN_EXCEPTION)
    assert secret not in str(ei.value)


def test_keyboard_interrupt_not_swallowed() -> None:
    client = FakeClient(exc=KeyboardInterrupt())
    t = make_transport(client)
    with pytest.raises(KeyboardInterrupt):
        t.send(list_request())


def test_system_exit_not_swallowed() -> None:
    client = FakeClient(exc=SystemExit())
    t = make_transport(client)
    with pytest.raises(SystemExit):
        t.send(list_request())


# --------------------------------------------------------------------------- status / header type


def test_bool_status_rejected() -> None:
    client = FakeClient(RawHttpResponse(True, {}, b"{}"))  # type: ignore[arg-type]
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(list_request())


def test_header_non_str_value_rejected() -> None:
    client = FakeClient(RawHttpResponse(200, {"X": 1}, b"{}"))  # type: ignore[dict-item]
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(list_request())


def test_request_header_crlf_rejected_before_send() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(list_request(headers={"Authorization": "Bearer x\r\nInjected: y"}))
    assert len(client.calls) == 0


def test_request_header_non_str_rejected() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(list_request(headers={"X": 1}))  # type: ignore[dict-item]
    assert len(client.calls) == 0


# --------------------------------------------- strict JSON + diag


@pytest.mark.parametrize(
    "body,code",
    [
        (b"null", DiagnosticCode.BODY_NOT_JSON_OBJECT),
        (b"[1,2]", DiagnosticCode.BODY_NOT_JSON_OBJECT),
        (b"42", DiagnosticCode.BODY_NOT_JSON_OBJECT),
        (b'{"x": NaN}', DiagnosticCode.BODY_NAN_OR_INF),
        (b'{"x": Infinity}', DiagnosticCode.BODY_NAN_OR_INF),
        (b'{"a":1,"a":2}', DiagnosticCode.BODY_DUPLICATE_KEY),
        (b'{"o":{"b":1,"b":2}}', DiagnosticCode.BODY_DUPLICATE_KEY),
        (b"\xff\xfe", DiagnosticCode.BODY_UTF8_ERROR),
        (b"not json", DiagnosticCode.BODY_NOT_JSON_OBJECT),
    ],
)
def test_invalid_body_keeps_status_json_none_plus_diag(body: bytes, code: DiagnosticCode) -> None:
    client = FakeClient(RawHttpResponse(200, {}, body))
    t = make_transport(client)
    resp = t.send(list_request())
    assert resp.status_code == 200
    assert resp.json_body is None
    assert code in take_diagnostics()


def test_body_too_large() -> None:
    client = FakeClient(RawHttpResponse(200, {}, b"x" * 100))
    t = make_transport(client, max_body_bytes=10)
    resp = t.send(list_request())
    assert resp.json_body is None
    assert DiagnosticCode.BODY_TOO_LARGE in take_diagnostics()


@pytest.mark.parametrize("status", [401, 429, 503])
def test_auth_ratelimit_server_are_response_facts(status: int) -> None:
    client = FakeClient(RawHttpResponse(status, {}, b'{"e":1}'))
    t = make_transport(client)
    resp = t.send(list_request())
    assert resp.status_code == status
    assert resp.json_body == {"e": 1}


def test_diagnostics_take_clears() -> None:
    client = FakeClient(RawHttpResponse(200, {}, b"null"))
    t = make_transport(client)
    t.send(list_request())
    assert DiagnosticCode.BODY_NOT_JSON_OBJECT in take_diagnostics()
    assert take_diagnostics() == ()


# --------------------------------------------------------------------------- Mapping snapshot


def test_mapping_mutation_after_send_does_not_change_sent() -> None:
    client = FakeClient(ok_json())
    t = make_transport(client)
    headers = {"Authorization": "Bearer A"}
    req = list_request(headers=headers)
    t.send(req)
    headers["Authorization"] = "Bearer MUTATED"
    assert client.calls[0]["headers"]["Authorization"] == "Bearer A"


# --------------------------------------------------------------------------- final URL re-verify


def test_final_url_safe_accepts_clean() -> None:
    out = assert_final_url_safe(
        "https://kdocs.example.com/v7/sheets/FID/worksheets",
        host_whitelist=frozenset({HOST}),
        allowed_ports=ALLOWED_PORTS,
    )
    assert out == "https://kdocs.example.com/v7/sheets/FID/worksheets"


@pytest.mark.parametrize(
    "bad",
    [
        "https://kdocs.example.com/p\nath",  # 控制字符
        "https://kdocs.example.com/p ath",  # 空白
        "https://kdocs.example.com/p?x=1",  # query 分隔符
        "https://kdocs.example.com/p#frag",  # fragment 分隔符
        "http://kdocs.example.com/p",  # 非 https
        "https://evil.example.com/p",  # host 未命中
        "https://kdocs.example.com:1234/p",  # 端口不在集合
        "https://kdocs.example.com:99999/p",  # 端口越界
    ],
)
def test_final_url_safe_rejects(bad: str) -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_final_url_safe(bad, host_whitelist=frozenset({HOST}), allowed_ports=ALLOWED_PORTS)


def test_response_headers_not_mapping_rejected() -> None:
    client = FakeClient(RawHttpResponse(200, ["not", "mapping"], b"{}"))  # type: ignore[arg-type]
    t = make_transport(client)
    with pytest.raises(WpsHttpPolicyError):
        t.send(list_request())


def test_response_headers_snapshotted() -> None:
    client = FakeClient(RawHttpResponse(200, {"Content-Type": "application/json"}, b'{"a":1}'))
    t = make_transport(client)
    resp = t.send(list_request())
    assert resp.headers["Content-Type"] == "application/json"
