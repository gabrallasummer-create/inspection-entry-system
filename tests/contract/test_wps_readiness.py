"""只读预检契约测试（完整矩阵）"""

import httpx2
import pytest

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsIdentityError,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.et_http_policy import TimeoutPolicy
from src.adapters.wps.et_http_transport import QueryLimits
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtTargets
from src.adapters.wps.ratelimit import TokenBucket

_SHEET = {
    "sheet_id": 1,
    "name": "S1",
    "resource_type": "sheet",
    "max_row": 100,
    "max_col": 26,
    "index": 0,
    "active_area": {"row_from": 1, "row_to": 100, "col_from": 1, "col_to": 26},
    "empty": False,
    "hidden": False,
}
_CELL = {
    "row_from": 1,
    "row_to": 1,
    "col_from": 1,
    "col_to": 1,
    "is_cell_pic": False,
    "original_cell_value": "v",
    "cell_text": "t",
}


class Recorder:
    def __init__(self):
        self.reqs = []

    def handler(self, request):
        tp = request.extensions.get("timeout")
        self.reqs.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": str(request.url.query),
                "host": request.url.host,
                "timeout": (tp.connect, tp.read, tp.write, tp.pool) if tp else None,
            }
        )
        if request.url.path.endswith("/worksheets"):
            return httpx2.Response(200, json={"msg": "ok", "code": 0, "data": {"sheets": [_SHEET]}})
        return httpx2.Response(200, json={"msg": "ok", "code": 0, "data": {"range_data": [_CELL]}})


def _args(rec, **over):
    base = dict(
        handler=rec.handler,
        targets=EtTargets(worksheets_by_file={"f1": frozenset({1})}),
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
        base_url="https://custom.example.com",
        host_whitelist=frozenset({"custom.example.com"}),
        allowed_ports=frozenset({443}),
        timeout=TimeoutPolicy(connect=11.0, read=22.0, write=33.0, pool=44.0),
        query_limits=QueryLimits(
            max_row_index=1000,
            max_col_index=100,
            max_rows_per_read=100,
            max_cols_per_read=26,
            max_cells_per_read=2600,
            max_worksheet_id=100,
            max_value_len=1000,
        ),
        max_body_bytes=1048576,
        file_id="f1",
        sheet_id="1",
        locator="range:1:1:1:1",
    )
    base.update(over)
    return base


def test_01_two_reads():
    from src.application.wps_readiness import check_readiness

    rec = Recorder()
    r = check_readiness(**_args(rec))
    assert r.ok is True
    assert len(rec.reqs) == 2
    assert rec.reqs[0]["method"] == "GET"
    assert rec.reqs[0]["path"] == "/v7/sheets/f1/worksheets"
    assert rec.reqs[1]["method"] == "GET"
    assert rec.reqs[1]["path"] == "/v7/sheets/f1/worksheets/1/range_data"
    # query精确值
    assert rec.reqs[0]["query"] in ("", "b''")
    assert "col_from=1" in rec.reqs[1]["query"] and "row_to=1" in rec.reqs[1]["query"]
    for q in rec.reqs:
        assert q["host"] == "custom.example.com"
        assert q["timeout"] == (11.0, 22.0, 33.0, 44.0)
    assert r.checks[0].passed and not r.checks[0].skipped
    assert r.checks[1].passed and not r.checks[1].skipped


def test_02_sheet_missing():
    from src.application.wps_readiness import check_readiness

    rec = Recorder()
    r = check_readiness(**_args(rec, sheet_id="999"))
    assert r.ok is False
    assert r.error_code == "E_TARGET"
    assert r.orig_code == "WORKSHEET_NOT_FOUND"
    assert len(rec.reqs) == 1
    assert r.checks[0].passed and not r.checks[0].skipped
    assert r.checks[1].skipped and not r.checks[1].passed


def test_03_bad_locator_format():
    from src.application.wps_readiness import check_readiness

    rec = Recorder()
    r = check_readiness(**_args(rec, locator="bad"))
    assert r.ok is False
    assert r.error_code == "E_USAGE"
    assert len(rec.reqs) == 0
    assert r.checks[0].skipped and not r.checks[0].passed
    assert r.checks[1].skipped and not r.checks[1].passed


def test_04_bad_locator_type():
    from src.application.wps_readiness import check_readiness

    rec = Recorder()
    r = check_readiness(**_args(rec, locator=123))
    assert r.ok is False
    assert r.error_code == "E_USAGE"
    assert len(rec.reqs) == 0


def test_05_locator_overlimit():
    from src.application.wps_readiness import check_readiness

    rec = Recorder()
    r = check_readiness(**_args(rec, locator="range:1:1:9999:9999"))
    assert r.ok is False
    assert r.error_code == "E_USAGE"
    assert len(rec.reqs) == 0


def test_06_bad_url():
    from src.application.wps_readiness import check_readiness

    rec = Recorder()
    r = check_readiness(**_args(rec, base_url="http://bad.local"))
    assert r.ok is False
    assert r.error_code == "E_POLICY"
    assert r.orig_code == "HTTP_POLICY_ERROR"
    assert len(rec.reqs) == 0


def test_07_list_transport_error():
    from src.application.wps_readiness import check_readiness

    def fail_handler(req):
        raise RuntimeError("boom")

    r = check_readiness(**_args(Recorder(), handler=fail_handler))
    assert r.ok is False
    assert r.error_code == "E_READ"
    assert r.checks[0].passed is False
    assert r.checks[0].skipped is False
    assert r.checks[1].skipped is True


def test_08_client_create_fail(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("create fail")

    monkeypatch.setattr(httpx2, "Client", boom)
    from src.application.wps_readiness import check_readiness

    r = check_readiness(**_args(Recorder()))
    assert r.ok is False
    assert r.error_code == "E_READ"
    assert r.orig_code == "CLIENT_CREATE_FAILED"
    assert r.checks[0].skipped and r.checks[1].skipped


def test_09_close_fail_on_success(monkeypatch):
    def boom(self):
        raise RuntimeError("close fail")

    monkeypatch.setattr(httpx2.Client, "close", boom)
    from src.application.wps_readiness import check_readiness

    r = check_readiness(**_args(Recorder()))
    assert r.ok is False
    assert r.error_code == "E_READ"
    assert r.orig_code == "CLOSE_FAILED"
    assert r.close_failed is True


def test_10_close_fail_on_failure(monkeypatch):
    def boom(self):
        raise RuntimeError("close fail")

    monkeypatch.setattr(httpx2.Client, "close", boom)
    from src.application.wps_readiness import check_readiness

    r = check_readiness(**_args(Recorder(), sheet_id="999"))
    assert r.ok is False
    assert r.error_code == "E_TARGET"
    assert r.orig_code == "WORKSHEET_NOT_FOUND"
    assert r.close_failed is True


def test_11_no_socket(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "socket", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    from src.application.wps_readiness import check_readiness

    assert check_readiness(**_args(Recorder())).ok is True


def test_12_no_db(monkeypatch):
    import sqlite3
    import sqlite3.dbapi2

    import sqlalchemy

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(
        sqlite3.dbapi2,
        "connect",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError()),
    )
    monkeypatch.setattr(
        sqlalchemy,
        "create_engine",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError()),
    )
    from src.application.wps_readiness import check_readiness

    assert check_readiness(**_args(Recorder())).ok is True


def test_13_close_once(monkeypatch):
    calls = []
    orig = httpx2.Client.close

    def track(self):
        calls.append(1)
        return orig(self)

    monkeypatch.setattr(httpx2.Client, "close", track)
    from src.application.wps_readiness import check_readiness

    assert check_readiness(**_args(Recorder())).ok is True
    assert len(calls) == 1


# === 追加：错误原码/安全detail/剩余分支 ===


@pytest.mark.parametrize(
    "exc,expected_code",
    [
        (WpsUsageError(ErrorCode.USAGE_ERROR, "x"), "E_USAGE"),
        (WpsIdentityError(ErrorCode.WORKSHEET_NOT_FOUND, "x"), "E_TARGET"),
        (
            WpsTransportError(TransportCode.TIMEOUT, possibly_delivered=False, evidence="x"),
            "E_READ",
        ),
        (WpsSyncError(ErrorCode.SERVER_ERROR, "x"), "E_READ"),
    ],
)
def test_error_code_mapping(exc, expected_code):
    from src.application.wps_readiness import _map_error

    ec, oc = _map_error(exc)
    assert ec == expected_code
    assert oc == exc.code.value


def test_unknown_safe_detail():
    from src.application.wps_readiness import check_readiness

    secret = "SECRET_TOKEN_abc123"

    def evil_handler(req):
        raise RuntimeError(f"boom {secret}")

    r = check_readiness(**_args(Recorder(), handler=evil_handler))
    assert r.ok is False
    for c in r.checks:
        assert secret not in c.detail
    assert secret not in (r.orig_code or "")


def test_range_actual_failure():
    from src.application.wps_readiness import check_readiness

    class FailRecorder(Recorder):
        def handler(self, request):
            result = super().handler(request)
            if request.url.path.endswith("range_data"):
                return httpx2.Response(500, json={"msg": "err", "code": 1})
            return result

    rec = FailRecorder()
    r = check_readiness(**_args(rec))
    assert r.ok is False
    assert len(rec.reqs) == 2
    assert r.checks[0].passed is True
    assert r.checks[1].passed is False
    assert r.checks[1].skipped is False


def test_close_fail_non_target(monkeypatch):
    def boom(self):
        raise RuntimeError("close fail")

    monkeypatch.setattr(httpx2.Client, "close", boom)
    from src.application.wps_readiness import check_readiness

    def evil_handler(req):
        raise RuntimeError("list boom")

    r = check_readiness(**_args(Recorder(), handler=evil_handler))
    assert r.ok is False
    assert r.close_failed is True
    assert r.error_code == "E_READ"


@pytest.mark.parametrize(
    "locator",
    [
        "range:2:1:1:1",
        "range:0:1:1:1",
        "range:-1:1:1:1",
        "range:1:1:100:100",
        True,
        None,
        "range:1:1",
        "range:a:b:c:d",
    ],
)
def test_locator_invalid(locator):
    from src.application.wps_readiness import check_readiness

    rec = Recorder()
    r = check_readiness(**_args(rec, locator=locator))
    assert r.ok is False
    assert r.error_code == "E_USAGE"
    assert len(rec.reqs) == 0
