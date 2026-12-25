"""C1a HTTP 工厂测试：离线组合，受控 MockTransport 真实读取链。"""

import httpx2
import pytest

from src.adapters.wps.errors import WpsCapabilityUnverified, WpsUsageError
from src.adapters.wps.et_http_client import HttpxBindingClient, InjectedTransportError
from src.adapters.wps.et_http_policy import SignatureState, TimeoutPolicy, WpsHttpPolicyError
from src.adapters.wps.et_http_transport import HttpTransport, QueryLimits
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtSheetAdapter, EtTargets
from src.adapters.wps.http_factory import build_wps_http_factory
from src.adapters.wps.ratelimit import TokenBucket


class RecordingTransport(httpx2.MockTransport):
    """记录 requests 的 MockTransport，返回合法 worksheets/range_data。"""

    def __init__(self):
        self.requests: list[httpx2.Request] = []
        super().__init__(self._handler)

    def _handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if "worksheets" in path and "range_data" not in path:
            return httpx2.Response(
                200,
                json={
                    "msg": "ok",
                    "code": 0,
                    "data": {
                        "sheets": [
                            {
                                "sheet_id": 1,
                                "name": "Sheet1",
                                "resource_type": "sheet",
                                "max_row": 100,
                                "max_col": 26,
                                "index": 0,
                                "active_area": {
                                    "row_from": 1,
                                    "row_to": 100,
                                    "col_from": 1,
                                    "col_to": 26,
                                },
                                "empty": False,
                                "hidden": False,
                            }
                        ]
                    },
                },
            )
        return httpx2.Response(
            200,
            json={
                "msg": "ok",
                "code": 0,
                "data": {
                    "range_data": [
                        {
                            "row_from": 1,
                            "row_to": 1,
                            "col_from": 1,
                            "col_to": 1,
                            "is_cell_pic": False,
                            "original_cell_value": "v1",
                            "cell_text": "t1",
                        }
                    ]
                },
            },
        )


def _client():
    rt = RecordingTransport()
    return httpx2.Client(transport=rt), rt


def _timeout():
    return TimeoutPolicy(connect=5.0, read=30.0, write=30.0, pool=5.0)


def _qlimits():
    return QueryLimits(
        max_row_index=1000,
        max_col_index=100,
        max_rows_per_read=100,
        max_cols_per_read=26,
        max_cells_per_read=2600,
        max_worksheet_id=100,
        max_value_len=1000,
    )


def _kwargs(**over):
    c, rt = _client()
    kw = dict(
        wps_mode="mock",
        client=c,
        base_url="https://api.example.com",
        host_whitelist=frozenset(["api.example.com"]),
        allowed_ports=frozenset([443]),
        timeout=_timeout(),
        query_limits=_qlimits(),
        max_body_bytes=1024 * 1024,
        signature_state=SignatureState.OFF,
        has_signer_capability=False,
    )
    kw.update(over)
    return kw, rt


def _adapter(t: HttpTransport) -> EtSheetAdapter:
    return EtSheetAdapter(
        targets=EtTargets(worksheets_by_file={"f1": frozenset([1])}),
        transport=t,
        range_limits=EtRangeLimits(
            max_row_index=1000,
            max_col_index=100,
            max_rows_per_read=100,
            max_cols_per_read=26,
            max_cells_per_read=2600,
            max_worksheet_id=100,
            max_range_data_items=100,
            max_worksheet_items=10,
        ),
        limiter=TokenBucket(sleeper=lambda s: None, rate=5.0, capacity=10),
        headers={},
    )


def test_mock_legal_url():
    kw, _ = _kwargs()
    assert isinstance(build_wps_http_factory(**kw), HttpTransport)


def test_real_read_chain():
    """真实读取链：两 reads 断言解析、GET 路径、四 query。"""
    kw, rt = _kwargs()
    t = build_wps_http_factory(**kw)
    adapter = _adapter(t)
    sheets = adapter.list_worksheets("f1")
    assert len(sheets) == 1 and sheets[0].name == "Sheet1"
    cells = adapter.find_rows("f1", "1", "range:1:1:1:1")
    assert len(cells) == 1 and cells[0].value == "v1"
    assert len(rt.requests) == 2
    assert rt.requests[0].method == "GET"
    assert rt.requests[0].url.path == "/v7/sheets/f1/worksheets"
    assert rt.requests[1].method == "GET"
    assert rt.requests[1].url.path == "/v7/sheets/f1/worksheets/1/range_data"
    params = dict(rt.requests[1].url.params)
    assert params == {"row_from": "1", "row_to": "1", "col_from": "1", "col_to": "1"}
    ext_timeout = rt.requests[0].extensions.get("timeout")
    assert ext_timeout.connect == 5.0
    assert ext_timeout.read == 30.0
    assert ext_timeout.write == 30.0
    assert ext_timeout.pool == 5.0


def test_two_writes_reject_count():
    kw, rt = _kwargs()
    t = build_wps_http_factory(**kw)
    adapter = _adapter(t)
    n0 = len(rt.requests)
    with pytest.raises(WpsCapabilityUnverified):
        adapter.append_rows("f1", "1", [["a"]])
    with pytest.raises(WpsCapabilityUnverified):
        adapter.update_rows("f1", "1", "k", [["a"]])
    assert len(rt.requests) == n0


def test_live_send0():
    c, rt = _client()
    with pytest.raises(WpsUsageError):
        build_wps_http_factory(**_kwargs(wps_mode="live", client=c)[0])
    assert len(rt.requests) == 0


def test_unknown_send0():
    c, rt = _client()
    with pytest.raises(WpsUsageError):
        build_wps_http_factory(**_kwargs(wps_mode="x", client=c)[0])
    assert len(rt.requests) == 0


def test_bad_url_send0():
    c, rt = _client()
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(**_kwargs(base_url="https://evil.com", client=c)[0])
    assert len(rt.requests) == 0


def test_port_out_of_bounds():
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(**_kwargs(base_url="https://api.example.com:8443")[0])


def test_sign_on_reject():
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(**_kwargs(signature_state=SignatureState.ON)[0])


def test_sign_on_with_capability_reject():
    # ON + 有签名能力 → 仍拒绝（fail-closed，不因有能力而放行）
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(
            **_kwargs(signature_state=SignatureState.ON, has_signer_capability=True)[0]
        )


def test_nan_timeout():
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(
            **_kwargs(timeout=TimeoutPolicy(connect=float("nan"), read=30.0, write=30.0, pool=5.0))[
                0
            ]
        )


def test_negative_timeout():
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(
            **_kwargs(timeout=TimeoutPolicy(connect=-1.0, read=30.0, write=30.0, pool=5.0))[0]
        )


def test_non_mock_transport():
    c = httpx2.Client()  # 真实 transport，非 Mock
    try:
        with pytest.raises(ValueError):
            build_wps_http_factory(**_kwargs(client=c)[0])
    finally:
        c.close()


def test_factory_not_close():
    c, _ = _client()
    build_wps_http_factory(**_kwargs(client=c)[0])
    assert not c.is_closed
    c.close()


def test_factory_not_close_on_failure():
    c, _ = _client()
    with pytest.raises(WpsUsageError):
        build_wps_http_factory(**_kwargs(wps_mode="live", client=c)[0])
    assert not c.is_closed
    c.close()


def test_db_socket_zero(monkeypatch):
    import sqlite3

    def _fail(*a, **k):
        raise AssertionError("DB拦截")

    monkeypatch.setattr(sqlite3, "connect", _fail)
    try:
        import sqlite3.dbapi2 as dbapi2

        monkeypatch.setattr(dbapi2, "connect", _fail)
    except ImportError:
        pass
    try:
        import sqlalchemy

        monkeypatch.setattr(sqlalchemy, "create_engine", _fail)
    except ImportError:
        pass
    kw, _ = _kwargs()
    t = build_wps_http_factory(**kw)
    adapter = _adapter(t)
    adapter.list_worksheets("f1")
    adapter.find_rows("f1", "1", "range:1:1:1:1")
    assert isinstance(t, HttpTransport)


def test_sign_not_given_reject():
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(**_kwargs(signature_state=SignatureState.NOT_GIVEN)[0])


def test_sign_non_enum_reject():
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(**_kwargs(signature_state="off")[0])


def test_bad_max_body_bytes():
    with pytest.raises(ValueError):
        build_wps_http_factory(**_kwargs(max_body_bytes=0)[0])


def test_bad_query_limits():
    with pytest.raises(ValueError):
        build_wps_http_factory(
            **_kwargs(
                query_limits=QueryLimits(
                    max_row_index=0,
                    max_col_index=100,
                    max_rows_per_read=100,
                    max_cols_per_read=26,
                    max_cells_per_read=2600,
                    max_worksheet_id=100,
                    max_value_len=1000,
                )
            )[0]
        )


def test_validation_failure_not_close():
    c, _ = _client()
    with pytest.raises(WpsHttpPolicyError):
        build_wps_http_factory(**_kwargs(client=c, base_url="https://evil.com")[0])
    assert not c.is_closed
    c.close()


def test_non_empty_hooks_reject():
    """非空 event_hooks 拒绝且 send0。"""

    def _hook(r):
        pass

    rt = RecordingTransport()
    c = httpx2.Client(transport=rt, event_hooks={"request": [_hook]})
    try:
        with pytest.raises(ValueError):
            build_wps_http_factory(**_kwargs(client=c)[0])
        assert len(rt.requests) == 0
    finally:
        c.close()


def test_follow_redirects_true_reject():
    """follow_redirects=True 拒绝且无请求（HttpxBindingClient 层）。"""

    c, rt = _client()
    try:
        binding = HttpxBindingClient(client=c, max_body_bytes=1024 * 1024)
        with pytest.raises(InjectedTransportError):
            binding.send(
                method="GET",
                url="https://api.example.com/v7/sheets/f1/worksheets",
                query=[],
                headers={},
                timeout=_timeout(),
                follow_redirects=True,
            )
        assert len(rt.requests) == 0
    finally:
        c.close()


def test_max_body_bytes_tiny_large_response():
    """max_body_bytes 合法极小 + 受控大响应 → 实际失败。"""
    big = "x" * (1024 * 1024)
    rt = RecordingTransport()
    # 覆盖 handler 返回大响应

    def _big_handler(request):
        rt.requests.append(request)
        return httpx2.Response(
            200,
            json={
                "msg": "ok",
                "code": 0,
                "data": {
                    "sheets": [
                        {
                            "sheet_id": 1,
                            "name": big,
                            "resource_type": "sheet",
                            "max_row": 100,
                            "max_col": 26,
                            "index": 0,
                            "active_area": {
                                "row_from": 1,
                                "row_to": 100,
                                "col_from": 1,
                                "col_to": 26,
                            },
                            "empty": False,
                            "hidden": False,
                        }
                    ]
                },
            },
        )

    rt._handler = _big_handler
    c = httpx2.Client(transport=rt)
    try:
        # max_body_bytes=1 合法（正整数）但大响应应触发限长失败
        kw, _ = _kwargs()
        kw["client"] = c
        kw["max_body_bytes"] = 1
        t = build_wps_http_factory(**kw)
        adapter = _adapter(t)
        from src.adapters.wps.errors import WpsTransportError

        with pytest.raises(WpsTransportError):
            adapter.list_worksheets("f1")
    finally:
        c.close()
