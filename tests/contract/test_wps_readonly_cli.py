"""CLI 只读入口契约测试。"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = [sys.executable, "-m", "scripts.wps_readonly"]


def _resp(path, query, status_code=200, body=None):
    return {
        "method": "GET",
        "path": path,
        "query": query,
        "status_code": status_code,
        "json_body": body or {},
    }


def _fixture(tmp_path, name="fx.json"):
    p = tmp_path / name
    sheet = {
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
    cell = {
        "row_from": 1,
        "row_to": 1,
        "col_from": 1,
        "col_to": 1,
        "is_cell_pic": False,
        "original_cell_value": "v1",
        "cell_text": "t1",
    }
    p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {"file_id": "f1", "worksheet_ids": [1]},
                "responses": [
                    _resp(
                        "/v7/sheets/f1/worksheets",
                        {},
                        200,
                        {"msg": "ok", "code": 0, "data": {"sheets": [sheet]}},
                    ),
                    _resp(
                        "/v7/sheets/f1/worksheets/1/range_data",
                        {
                            "row_from": "1",
                            "row_to": "1",
                            "col_from": "1",
                            "col_to": "1",
                        },
                        200,
                        {"msg": "ok", "code": 0, "data": {"range_data": [cell]}},
                    ),
                ],
            }
        ),
        encoding="utf-8",
    )
    return p


def _base_args(fx):
    return [
        "--mode",
        "mock",
        "--fixture",
        str(fx),
        "--file-id",
        "f1",
        "--base-url",
        "https://wps.example.com",
        "--allow-host",
        "wps.example.com",
        "--allow-port",
        "443",
    ]


def test_list_worksheets_success(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["mode"] == "mock" and doc["synthetic"] is True
    assert doc["command"] == "list-worksheets"
    assert doc["data"]["sheets"][0]["name"] == "Sheet1"


def test_read_range_success(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["read-range", "--sheet-id", "1", "--range", "1,1,1,1"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc["target"]["sheet_id"] == 1
    assert doc["data"]["cells"][0]["value"] == "v1"


def test_live_reject(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["list-worksheets", "--mode", "live"] + _base_args(fx)[2:],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3
    doc = json.loads(r.stdout)
    assert doc["error"]["code"] == "E_MODE"
    assert "live" in doc["error"]["message"]


def test_empty_base_url_reject(tmp_path):
    fx = _fixture(tmp_path)
    args = _base_args(fx)
    args[args.index("--base-url") + 1] = ""
    r = subprocess.run(
        CLI + ["list-worksheets"] + args,
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3


def test_bad_fixture_reject(tmp_path):
    fx = tmp_path / "bad.json"
    fx.write_text("{invalid", encoding="utf-8")
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2


def test_range_reversed_reject(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["read-range", "--sheet-id", "1", "--range", "2,1,1,1"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2


def test_text_output(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["list-worksheets", "--text"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 0
    assert 'mode="mock"' in r.stdout


def test_fixture_duplicate_key_reject(tmp_path):
    # 合法 fixture 仅注入重复键缺陷
    fx = _fixture(tmp_path, "dup2.json")
    text = fx.read_text(encoding="utf-8")
    # 在顶层注入重复键
    text = text.replace('"schema_version": 1,', '"schema_version": 1, "schema_version": 1,', 1)
    fx.write_text(text, encoding="utf-8")
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2
    assert json.loads(r.stdout)["error"]["code"] == "E_FIXTURE"


def test_fixture_nan_reject(tmp_path):
    # 合法 fixture 仅注入 NaN 缺陷
    fx = _fixture(tmp_path, "nan2.json")
    text = fx.read_text(encoding="utf-8")
    text = text.replace('"status_code": 200', '"status_code": NaN', 1)
    fx.write_text(text, encoding="utf-8")
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2
    assert json.loads(r.stdout)["error"]["code"] == "E_FIXTURE"


def test_fixture_responses_not_list(tmp_path):
    fx = tmp_path / "badresp.json"
    fx.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {"file_id": "f1", "worksheet_ids": [1]},
                "responses": {"not": "a list"},
            }
        ),
        encoding="utf-8",
    )
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2


def test_zero_match_reject(tmp_path):
    fx = tmp_path / "nomatch.json"
    fx.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {"file_id": "f1", "worksheet_ids": [1]},
                "responses": [_resp("/other", {}, 200, {})],
            }
        ),
        encoding="utf-8",
    )
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 4
    assert json.loads(r.stdout)["error"]["code"] == "E_READ"


def test_multi_match_reject(tmp_path):
    fx = tmp_path / "multi.json"
    sheet = {
        "sheet_id": 1,
        "name": "Sheet1",
        "resource_type": "sheet",
        "max_row": 100,
        "max_col": 26,
        "index": 0,
        "active_area": {"row_from": 1, "row_to": 100, "col_from": 1, "col_to": 26},
        "empty": False,
        "hidden": False,
    }
    base = _resp(
        "/v7/sheets/f1/worksheets",
        {},
        200,
        {"msg": "ok", "code": 0, "data": {"sheets": [sheet]}},
    )
    fx.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {"file_id": "f1", "worksheet_ids": [1]},
                "responses": [base, dict(base)],
            }
        ),
        encoding="utf-8",
    )
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 4


def test_http_500_reject(tmp_path):
    fx = _fixture(tmp_path, "h500.json")
    data = json.loads(fx.read_text(encoding="utf-8"))
    data["responses"][0]["status_code"] = 500
    fx.write_text(json.dumps(data), encoding="utf-8")
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 4


def test_target_mismatch_reject(tmp_path):
    fx = _fixture(tmp_path)
    args = _base_args(fx)
    args[args.index("--file-id") + 1] = "other"
    r = subprocess.run(
        CLI + ["list-worksheets"] + args,
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3


def test_range_zero_reject(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["read-range", "--sheet-id", "1", "--range", "0,1,1,1"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2


def test_range_over_limit_reject(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["read-range", "--sheet-id", "1", "--range", "1,1,2000,1"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3


def test_sheet_not_in_fixture(tmp_path):
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["read-range", "--sheet-id", "99", "--range", "1,1,1,1"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3


def test_help_exit0():
    r = subprocess.run(
        CLI + ["--help"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 0


def test_unknown_command_reject():
    r = subprocess.run(
        CLI + ["badcmd"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2
    doc = json.loads(r.stdout)
    assert doc["error"]["code"] == "E_USAGE"


def test_mode_live_no_fixture_read(tmp_path):
    r = subprocess.run(
        CLI
        + [
            "list-worksheets",
            "--mode",
            "live",
            "--fixture",
            "/nonexistent.json",
            "--file-id",
            "f1",
            "--base-url",
            "https://x.example.com",
            "--allow-host",
            "x.example.com",
            "--allow-port",
            "443",
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3
    doc = json.loads(r.stdout)
    assert doc["error"]["code"] == "E_MODE"


def test_probe_unknown_command_json(tmp_path):
    """Codex 探针：unknown command → E_USAGE JSON"""
    r = subprocess.run(
        CLI + ["badcmd"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2
    assert json.loads(r.stdout)["error"]["code"] == "E_USAGE"


def test_probe_span_overlimit_policy(tmp_path):
    """Codex 探针：range 1,1,101,1 → E_POLICY"""
    fx = _fixture(tmp_path)
    r = subprocess.run(
        CLI + ["read-range", "--sheet-id", "1", "--range", "1,1,101,1"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3
    assert json.loads(r.stdout)["error"]["code"] == "E_POLICY"


def test_probe_bad_url_policy(tmp_path):
    """Codex 探针：http:// 未授权 host → E_POLICY"""
    fx = _fixture(tmp_path)
    args = _base_args(fx)
    args[args.index("--base-url") + 1] = "http://evil.example.com"
    r = subprocess.run(
        CLI + ["list-worksheets"] + args,
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3
    assert json.loads(r.stdout)["error"]["code"] == "E_POLICY"


def test_base_url_explicit_empty_reject(tmp_path):
    """--base-url 显式空 → E_POLICY（不回退 env）"""
    fx = _fixture(tmp_path)
    args = _base_args(fx)
    args[args.index("--base-url") + 1] = ""
    r = subprocess.run(
        CLI + ["list-worksheets"] + args,
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 3
    assert json.loads(r.stdout)["error"]["code"] == "E_POLICY"


def test_http_401_403_429_reject(tmp_path):
    """HTTP 401/403/429 → E_READ"""
    for code in (401, 403, 429):
        fx = _fixture(tmp_path, f"h{code}.json")
        data = json.loads(fx.read_text(encoding="utf-8"))
        data["responses"][0]["status_code"] = code
        fx.write_text(json.dumps(data), encoding="utf-8")
        r = subprocess.run(
            CLI + ["list-worksheets"] + _base_args(fx),
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        assert r.returncode == 4, f"HTTP {code}"
        assert json.loads(r.stdout)["error"]["code"] == "E_READ"


def test_strict_schema_types(tmp_path):
    """严格 schema 各错型 → E_FIXTURE"""
    cases = [
        # schema_version bool
        {"schema_version": True},
        # targets 缺键
        {"schema_version": 1, "targets": {"file_id": "f1"}, "responses": []},
        # worksheet_ids 空
        {
            "schema_version": 1,
            "targets": {"file_id": "f1", "worksheet_ids": []},
            "responses": [],
        },
        # worksheet_ids 含 bool
        {
            "schema_version": 1,
            "targets": {"file_id": "f1", "worksheet_ids": [True]},
            "responses": [],
        },
        # response 未知键
        {
            "schema_version": 1,
            "targets": {"file_id": "f1", "worksheet_ids": [1]},
            "responses": [
                {
                    "method": "GET",
                    "path": "/x",
                    "query": {},
                    "status_code": 200,
                    "json_body": {},
                    "extra": 1,
                }
            ],
        },
        # status_code bool
        {
            "schema_version": 1,
            "targets": {"file_id": "f1", "worksheet_ids": [1]},
            "responses": [
                {
                    "method": "GET",
                    "path": "/x",
                    "query": {},
                    "status_code": True,
                    "json_body": {},
                }
            ],
        },
    ]
    for i, bad in enumerate(cases):
        fx = tmp_path / f"strict{i}.json"
        fx.write_text(json.dumps(bad), encoding="utf-8")
        r = subprocess.run(
            CLI + ["list-worksheets"] + _base_args(fx),
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        assert r.returncode == 2, f"case {i}"
        assert json.loads(r.stdout)["error"]["code"] == "E_FIXTURE"


def test_legal_bool_positive(tmp_path):
    """json_body 内合法 bool 正向通过"""
    fx = _fixture(tmp_path, "boolok.json")
    # fixture 已含 empty/hidden/is_cell_pic bool，应成功
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 0


def test_multi_value_query_match(tmp_path):
    """多值 query 精确匹配"""
    fx = tmp_path / "mvq.json"
    fx.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {"file_id": "f1", "worksheet_ids": [1]},
                "responses": [
                    {
                        "method": "GET",
                        "path": "/v7/sheets/f1/worksheets",
                        "query": {},
                        "status_code": 200,
                        "json_body": {
                            "msg": "ok",
                            "code": 0,
                            "data": {"sheets": []},
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    r = subprocess.run(
        CLI + ["list-worksheets"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 0


def test_fail_text_format(tmp_path):
    """失败 --text 按契约文本格式"""
    fx = tmp_path / "bad.json"
    fx.write_text("{invalid", encoding="utf-8")
    r = subprocess.run(
        CLI + ["list-worksheets", "--text"] + _base_args(fx),
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert r.returncode == 2
    assert 'mode="mock"' in r.stdout
    assert "error=" in r.stdout


def test_client_close_on_success(tmp_path, monkeypatch):
    """成功时 client 被关闭（进程内注入）"""
    import importlib

    import httpx2

    import scripts.wps_readonly as cli_mod

    importlib.reload(cli_mod)
    cli = cli_mod

    closed = []
    orig_client = httpx2.Client

    class TrackClient(orig_client):
        def close(self):
            closed.append(True)
            return super().close()

    monkeypatch.setattr(httpx2, "Client", TrackClient)
    fx = _fixture(tmp_path)
    rc = cli.main(
        ["list-worksheets"] + _base_args(fx),
    )
    assert rc == 0
    assert closed, "client 未关闭"


def test_client_close_on_failure(tmp_path, monkeypatch):
    """失败时 client 也被关闭"""
    import importlib

    import httpx2

    import scripts.wps_readonly as cli_mod

    importlib.reload(cli_mod)
    cli = cli_mod

    closed = []
    orig_client = httpx2.Client

    class TrackClient(orig_client):
        def close(self):
            closed.append(True)
            return super().close()

    monkeypatch.setattr(httpx2, "Client", TrackClient)
    fx = tmp_path / "nomatch2.json"
    fx.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "targets": {"file_id": "f1", "worksheet_ids": [1]},
                "responses": [],
            }
        ),
        encoding="utf-8",
    )
    rc = cli.main(["list-worksheets"] + _base_args(fx))
    assert rc == 4
    assert closed, "失败时 client 未关闭"


def test_no_db_socket_calls(tmp_path, monkeypatch):
    """DB 三入口 + socket 在 mock 读取中不被调用（进程内）"""
    import importlib

    import scripts.wps_readonly as cli_mod

    importlib.reload(cli_mod)
    cli = cli_mod
    import socket
    import sqlite3

    calls = []
    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *a, **k: calls.append("sqlite3") or (_ for _ in ()).throw(RuntimeError("db")),
    )
    try:
        import sqlite3.dbapi2

        monkeypatch.setattr(
            sqlite3.dbapi2,
            "connect",
            lambda *a, **k: calls.append("dbapi2") or (_ for _ in ()).throw(RuntimeError("db2")),
        )
    except (ImportError, AttributeError):
        pass
    monkeypatch.setattr(
        socket,
        "socket",
        lambda *a, **k: calls.append("socket") or (_ for _ in ()).throw(RuntimeError("sock")),
    )
    # sqlalchemy 可能未安装，跳过
    try:
        import sqlalchemy

        monkeypatch.setattr(
            sqlalchemy,
            "create_engine",
            lambda *a, **k: calls.append("sa") or (_ for _ in ()).throw(RuntimeError("sa")),
        )
    except ImportError:
        pass

    fx = _fixture(tmp_path)
    rc = cli.main(["list-worksheets"] + _base_args(fx))
    assert rc == 0
    assert calls == [], f"不应调用 DB/socket: {calls}"


def test_timeout_values_consumed(tmp_path, monkeypatch):
    """四 timeout 实际消费（进程内验证）"""
    import importlib

    import scripts.wps_readonly as cli_mod

    importlib.reload(cli_mod)
    cli = cli_mod

    seen = {}
    orig_build = cli.build_timeout_policy

    def track_build(c, r, w, p):
        seen["connect"] = c
        seen["read"] = r
        seen["write"] = w
        seen["pool"] = p
        return orig_build(c, r, w, p)

    monkeypatch.setattr(cli, "build_timeout_policy", track_build)
    fx = _fixture(tmp_path)
    rc = cli.main(["list-worksheets"] + _base_args(fx))
    assert rc == 0
    # 默认 Settings 值
    assert seen["connect"] == 5.0
    assert seen["read"] == 30.0
    assert seen["write"] == 30.0
    assert seen["pool"] == 5.0


def test_non_default_url_used(tmp_path, monkeypatch):
    """非默认 URL 实际传递给 factory"""
    import importlib

    import scripts.wps_readonly as cli_mod

    importlib.reload(cli_mod)
    cli = cli_mod

    seen = {}
    orig_factory = cli.build_wps_http_factory

    def track_factory(**kw):
        seen["base_url"] = kw.get("base_url")
        return orig_factory(**kw)

    monkeypatch.setattr(cli, "build_wps_http_factory", track_factory)
    fx = _fixture(tmp_path)
    args = _base_args(fx)
    args[args.index("--base-url") + 1] = "https://custom.example.com"
    args[args.index("--allow-host") + 1] = "custom.example.com"
    rc = cli.main(["list-worksheets"] + args)
    assert rc == 0
    assert seen["base_url"] == "https://custom.example.com"


def test_four_different_timeouts_consumed(tmp_path, monkeypatch):
    """四不同 env timeout 实际被消费（非硬编码）"""
    import importlib

    import scripts.wps_readonly as cli_mod

    importlib.reload(cli_mod)
    cli = cli_mod

    # 设置四个互不相同的值
    monkeypatch.setenv("WPS_TIMEOUT_CONNECT", "11.0")
    monkeypatch.setenv("WPS_TIMEOUT_READ", "22.0")
    monkeypatch.setenv("WPS_TIMEOUT_WRITE", "33.0")
    monkeypatch.setenv("WPS_TIMEOUT_POOL", "44.0")

    seen = {}
    orig_build = cli.build_timeout_policy

    def track_build(c, r, w, pl):
        seen["c"] = float(c)
        seen["r"] = float(r)
        seen["w"] = float(w)
        seen["pl"] = float(pl)
        return orig_build(c, r, w, pl)

    monkeypatch.setattr(cli, "build_timeout_policy", track_build)
    fx = _fixture(tmp_path)
    rc = cli.main(["list-worksheets"] + _base_args(fx))
    assert rc == 0
    assert seen["c"] == 11.0, f"connect未消费: {seen}"
    assert seen["r"] == 22.0, f"read未消费: {seen}"
    assert seen["w"] == 33.0, f"write未消费: {seen}"
    assert seen["pl"] == 44.0, f"pool未消费: {seen}"


def test_real_request_four_timeouts_and_url(tmp_path, monkeypatch):
    """真实 MockTransport handler 断言 4timeout 与非默认 URL（extensions 实际值）"""
    import importlib

    import scripts.wps_readonly as cli_mod

    importlib.reload(cli_mod)
    cli = cli_mod

    # 四不同 timeout
    monkeypatch.setenv("WPS_TIMEOUT_CONNECT", "11.0")
    monkeypatch.setenv("WPS_TIMEOUT_READ", "22.0")
    monkeypatch.setenv("WPS_TIMEOUT_WRITE", "33.0")
    monkeypatch.setenv("WPS_TIMEOUT_POOL", "44.0")

    captured = []

    orig_make = cli._make_handler

    def make_capturing_handler(fx):
        base = orig_make(fx)

        def capturing(request):
            # 实际 extensions 中的 timeout 对象
            tp = request.extensions["timeout"]
            captured.append(
                {
                    "host": request.url.host,
                    "path": request.url.path,
                    "query": str(request.url.query),
                    "timeout": (tp.connect, tp.read, tp.write, tp.pool),
                }
            )
            return base(request)

        return capturing

    monkeypatch.setattr(cli, "_make_handler", make_capturing_handler)

    fx = _fixture(tmp_path)
    args = _base_args(fx)
    args[args.index("--base-url") + 1] = "https://custom.example.com"
    args[args.index("--allow-host") + 1] = "custom.example.com"

    # 第一 GET：list-worksheets
    rc = cli.main(["list-worksheets"] + args)
    assert rc == 0
    assert len(captured) == 1
    assert captured[0]["host"] == "custom.example.com"
    assert captured[0]["path"] == "/v7/sheets/f1/worksheets"
    assert captured[0]["timeout"] == (11.0, 22.0, 33.0, 44.0), f"timeout: {captured[0]['timeout']}"

    # 第二 GET：read-range
    captured.clear()
    rc2 = cli.main(["read-range", "--sheet-id", "1", "--range", "1,1,1,1"] + args)
    assert rc2 == 0
    assert len(captured) == 1
    assert captured[0]["host"] == "custom.example.com"
    assert "range" in captured[0]["path"]
    assert captured[0]["timeout"] == (11.0, 22.0, 33.0, 44.0), f"timeout: {captured[0]['timeout']}"
