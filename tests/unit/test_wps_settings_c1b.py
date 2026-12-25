"""C1b 配置测试：五字段、before 验证、守卫并集、受控装配。"""

import httpx2
import pytest

from config.settings import Settings
from src.adapters.wps.et_http_policy import TimeoutPolicy
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtSheetAdapter, EtTargets
from src.adapters.wps.http_factory import build_wps_http_factory
from src.adapters.wps.ratelimit import TokenBucket


class RecordingTransport(httpx2.MockTransport):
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


def test_five_fields_defaults():
    s = Settings()
    assert s.wps_api_base_url == ""
    assert s.wps_timeout_connect == 5.0
    assert s.wps_timeout_read == 30.0
    assert s.wps_timeout_write == 30.0
    assert s.wps_timeout_pool == 5.0


@pytest.mark.parametrize(
    "field",
    [
        "wps_timeout_connect",
        "wps_timeout_read",
        "wps_timeout_write",
        "wps_timeout_pool",
    ],
)
@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), 0, -1, "abc", None])
def test_timeout_before_reject(field, bad):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(**{field: bad})


@pytest.mark.parametrize(
    "env_key,field,expect",
    [
        ("WPS_TIMEOUT_CONNECT", "wps_timeout_connect", 10.0),
        ("WPS_TIMEOUT_READ", "wps_timeout_read", 20.0),
        ("WPS_TIMEOUT_WRITE", "wps_timeout_write", 25.0),
        ("WPS_TIMEOUT_POOL", "wps_timeout_pool", 8.0),
    ],
)
def test_env_number_text_accepted(monkeypatch, env_key, field, expect):
    monkeypatch.setenv(env_key, str(expect))
    s = Settings()
    assert getattr(s, field) == expect


@pytest.mark.parametrize(
    "field",
    [
        "wps_timeout_connect",
        "wps_timeout_read",
        "wps_timeout_write",
        "wps_timeout_pool",
    ],
)
@pytest.mark.parametrize("bad_text", ["abc", "true", "nan", "inf", ""])
def test_env_illegal_text_reject(monkeypatch, field, bad_text):
    monkeypatch.setenv(field.upper(), bad_text)
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings()


def test_url_env_and_strict(monkeypatch):
    monkeypatch.setenv("WPS_API_BASE_URL", "https://env.example.com")
    s = Settings()
    assert s.wps_api_base_url == "https://env.example.com"
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(wps_api_base_url=123)


def test_controlled_assembly_real_reads():
    """受控调用方：Settings 非默认 URL + 冻结 builder → C1a 真实两 reads。"""
    from src.adapters.wps.et_http_policy import SignatureState, build_timeout_policy
    from src.adapters.wps.et_http_transport import QueryLimits

    s = Settings(
        wps_api_base_url="https://wps.example.com",
        wps_timeout_connect=6.0,
        wps_timeout_read=31.0,
        wps_timeout_write=32.0,
        wps_timeout_pool=7.0,
    )
    timeout = build_timeout_policy(
        s.wps_timeout_connect,
        s.wps_timeout_read,
        s.wps_timeout_write,
        s.wps_timeout_pool,
    )
    rt = RecordingTransport()
    c = httpx2.Client(transport=rt)
    try:
        tr = build_wps_http_factory(
            wps_mode="mock",
            client=c,
            base_url=s.wps_api_base_url,
            host_whitelist=frozenset(["wps.example.com"]),
            allowed_ports=frozenset([443]),
            timeout=timeout,
            query_limits=QueryLimits(
                max_row_index=1000,
                max_col_index=100,
                max_rows_per_read=100,
                max_cols_per_read=26,
                max_cells_per_read=2600,
                max_worksheet_id=100,
                max_value_len=1000,
            ),
            max_body_bytes=1024 * 1024,
            signature_state=SignatureState.OFF,
            has_signer_capability=False,
        )
        adapter = EtSheetAdapter(
            targets=EtTargets(worksheets_by_file={"f1": frozenset([1])}),
            transport=tr,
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
        sheets = adapter.list_worksheets("f1")
        assert len(sheets) == 1
        cells = adapter.find_rows("f1", "1", "range:1:1:1:1")
        assert len(cells) == 1
        assert len(rt.requests) == 2
        assert rt.requests[0].url.host == "wps.example.com"
        assert rt.requests[0].url.path == "/v7/sheets/f1/worksheets"
        assert rt.requests[1].url.path == "/v7/sheets/f1/worksheets/1/range_data"
        params = dict(rt.requests[1].url.params)
        assert params == {
            "row_from": "1",
            "row_to": "1",
            "col_from": "1",
            "col_to": "1",
        }
        ext = rt.requests[0].extensions.get("timeout")
        assert ext.connect == 6.0 and ext.read == 31.0
        assert ext.write == 32.0 and ext.pool == 7.0
    finally:
        c.close()


def test_empty_url_explicit_reject():
    """空 Settings URL 显式装配 → 拒绝且 send0。"""
    from src.adapters.wps.et_http_policy import SignatureState, WpsHttpPolicyError
    from src.adapters.wps.et_http_transport import QueryLimits

    s = Settings()
    assert s.wps_api_base_url == ""
    rt = RecordingTransport()
    c = httpx2.Client(transport=rt)
    try:
        with pytest.raises(WpsHttpPolicyError):
            build_wps_http_factory(
                wps_mode="mock",
                client=c,
                base_url=s.wps_api_base_url,
                host_whitelist=frozenset(["wps.example.com"]),
                allowed_ports=frozenset([443]),
                timeout=TimeoutPolicy(connect=5.0, read=30.0, write=30.0, pool=5.0),
                query_limits=QueryLimits(
                    max_row_index=1000,
                    max_col_index=100,
                    max_rows_per_read=100,
                    max_cols_per_read=26,
                    max_cells_per_read=2600,
                    max_worksheet_id=100,
                    max_value_len=1000,
                ),
                max_body_bytes=1024 * 1024,
                signature_state=SignatureState.OFF,
                has_signer_capability=False,
            )
        assert len(rt.requests) == 0
    finally:
        c.close()


def test_db_three_entries_controlled_reads(monkeypatch):
    """受控两 reads：DB 三入口 + 禁 socket。"""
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
    import socket

    monkeypatch.setattr(socket, "socket", _fail)

    from src.adapters.wps.et_http_policy import SignatureState, build_timeout_policy
    from src.adapters.wps.et_http_transport import QueryLimits

    s = Settings(
        wps_api_base_url="https://wps.example.com",
        wps_timeout_connect=6.0,
        wps_timeout_read=31.0,
        wps_timeout_write=32.0,
        wps_timeout_pool=7.0,
    )
    timeout = build_timeout_policy(
        s.wps_timeout_connect,
        s.wps_timeout_read,
        s.wps_timeout_write,
        s.wps_timeout_pool,
    )
    rt = RecordingTransport()
    c = httpx2.Client(transport=rt)
    try:
        tr = build_wps_http_factory(
            wps_mode="mock",
            client=c,
            base_url=s.wps_api_base_url,
            host_whitelist=frozenset(["wps.example.com"]),
            allowed_ports=frozenset([443]),
            timeout=timeout,
            query_limits=QueryLimits(
                max_row_index=1000,
                max_col_index=100,
                max_rows_per_read=100,
                max_cols_per_read=26,
                max_cells_per_read=2600,
                max_worksheet_id=100,
                max_value_len=1000,
            ),
            max_body_bytes=1024 * 1024,
            signature_state=SignatureState.OFF,
            has_signer_capability=False,
        )
        adapter = EtSheetAdapter(
            targets=EtTargets(worksheets_by_file={"f1": frozenset([1])}),
            transport=tr,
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
        adapter.list_worksheets("f1")
        adapter.find_rows("f1", "1", "range:1:1:1:1")
        assert len(rt.requests) == 2
    finally:
        c.close()
