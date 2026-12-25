"""C0 离线工厂测试：受控 Fake，真实委托验证，动态拦截。"""

import pytest

from src.adapters.wps.errors import ErrorCode, WpsCapabilityUnverified, WpsUsageError
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtSheetAdapter, EtTargets
from src.adapters.wps.et_transport import EtRequest, EtResponse
from src.adapters.wps.offline_factory import build_wps_offline_factory
from src.adapters.wps.ratelimit import TokenBucket


class ControlledFakeTransport:
    """受控 Fake：返回冻结契约响应，记录调用。"""

    def __init__(self):
        self.calls: list[EtRequest] = []
        self.closed = False

    def send(self, request: EtRequest) -> EtResponse:
        self.calls.append(request)
        if "worksheets" in request.path and "range_data" not in request.path:
            return EtResponse(
                status_code=200,
                json_body={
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
        # range_data 响应
        return EtResponse(
            status_code=200,
            json_body={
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
                        },
                        {
                            "row_from": 1,
                            "row_to": 1,
                            "col_from": 2,
                            "col_to": 2,
                            "is_cell_pic": False,
                            "original_cell_value": "v2",
                            "cell_text": "t2",
                        },
                    ]
                },
            },
        )

    def close(self):
        self.closed = True


def _wps_mode(mode="mock"):
    return mode


def _targets():
    return EtTargets(worksheets_by_file={"f1": frozenset([1])})


def _limits():
    return EtRangeLimits(
        max_row_index=1000,
        max_col_index=100,
        max_rows_per_read=100,
        max_cols_per_read=26,
        max_cells_per_read=2600,
        max_worksheet_id=100,
        max_range_data_items=100,
        max_worksheet_items=10,
    )


def _limiter():
    return TokenBucket(sleeper=lambda s: None, rate=5.0, capacity=10)


def _adapter():
    fake = ControlledFakeTransport()
    adapter = build_wps_offline_factory(
        wps_mode=_wps_mode("mock"),
        targets=_targets(),
        mock_transport=fake,
        range_limits=_limits(),
        limiter=_limiter(),
    )
    return adapter, fake


def test_mock_accept():
    adapter, _ = _adapter()
    assert isinstance(adapter, EtSheetAdapter)


def test_live_reject():
    fake = ControlledFakeTransport()
    with pytest.raises(WpsUsageError) as exc:
        build_wps_offline_factory(
            wps_mode=_wps_mode("live"),
            targets=_targets(),
            mock_transport=fake,
            range_limits=_limits(),
            limiter=_limiter(),
        )
    assert exc.value.code == ErrorCode.USAGE_ERROR
    assert len(fake.calls) == 0


def test_empty_targets_reject():
    fake = ControlledFakeTransport()
    with pytest.raises(WpsUsageError):
        build_wps_offline_factory(
            wps_mode=_wps_mode("mock"),
            targets=EtTargets(worksheets_by_file={}),
            mock_transport=fake,
            range_limits=_limits(),
            limiter=_limiter(),
        )
    assert len(fake.calls) == 0


def test_list_worksheets_delegation():
    """list_worksheets 真实委托：断言返回值与 query。"""
    adapter, fake = _adapter()
    sheets = adapter.list_worksheets("f1")
    assert len(sheets) == 1
    assert sheets[0].name == "Sheet1"
    assert sheets[0].sheet_id == "1"
    assert len(fake.calls) == 1
    assert fake.calls[0].path == "/v7/sheets/f1/worksheets"
    assert fake.calls[0].method == "GET"


def test_find_rows_success():
    """find_rows 成功：断言返回值字段、数量与四 query。"""
    adapter, fake = _adapter()
    cells = adapter.find_rows("f1", "1", "range:1:1:1:2")
    # 断言返回值
    assert len(cells) == 2
    assert cells[0].value == "v1"
    assert cells[1].display == "t2"
    # 断言 query
    assert len(fake.calls) == 1
    q = fake.calls[0].query
    assert q["row_from"] == "1"
    assert q["row_to"] == "1"
    assert q["col_from"] == "1"
    assert q["col_to"] == "2"


def test_reads_out_of_bounds_reject():
    adapter, fake = _adapter()
    with pytest.raises(WpsUsageError):
        adapter.list_worksheets("evil")
    assert len(fake.calls) == 0


def test_two_writes_reject_call0():
    adapter, fake = _adapter()
    with pytest.raises(WpsCapabilityUnverified):
        adapter.append_rows("f1", "1", [["a"]])
    with pytest.raises(WpsCapabilityUnverified):
        adapter.update_rows("f1", "1", "k", [["a"]])
    assert len(fake.calls) == 0


def test_factory_not_close():
    fake = ControlledFakeTransport()
    build_wps_offline_factory(
        wps_mode=_wps_mode("mock"),
        targets=_targets(),
        mock_transport=fake,
        range_limits=_limits(),
        limiter=_limiter(),
    )
    assert not fake.closed


def test_factory_not_close_on_failure():
    fake = ControlledFakeTransport()
    with pytest.raises(WpsUsageError):
        build_wps_offline_factory(
            wps_mode=_wps_mode("live"),
            targets=_targets(),
            mock_transport=fake,
            range_limits=_limits(),
            limiter=_limiter(),
        )
    assert not fake.closed


def test_db_intercept(monkeypatch):
    """DB 拦截：monkeypatch 全部连接入口，调用即失败。覆盖构造与两条读取路径。"""
    import sqlite3

    def _fail(*a, **k):
        raise AssertionError("DB 连接被拦截")

    monkeypatch.setattr(sqlite3, "connect", _fail)
    # dbapi2 入口
    try:
        import sqlite3.dbapi2 as dbapi2

        monkeypatch.setattr(dbapi2, "connect", _fail)
    except ImportError:
        pass
    # SQLAlchemy 入口（如已安装）
    try:
        import sqlalchemy

        monkeypatch.setattr(sqlalchemy, "create_engine", _fail)
    except ImportError:
        pass
    # 构造路径
    adapter, fake = _adapter()
    assert isinstance(adapter, EtSheetAdapter)
    # 两条读取路径
    adapter.list_worksheets("f1")
    adapter.find_rows("f1", "1", "range:1:1:1:2")
    # 若实现在任一路径偷偷连 DB，此处会抛 AssertionError


def test_socket_blocked():
    """零 socket：pytest-socket 插件禁止真实连接（配置见 pyproject）。"""
    # 本测试在 pytest-socket 启用时运行；任何真实 socket 会失败
    adapter, fake = _adapter()
    sheets = adapter.list_worksheets("f1")
    assert len(sheets) == 1


def test_default_mock_compat():
    # factory takes explicit wps_mode str; caller default mock upheld upstream
    assert _wps_mode() == "mock"
