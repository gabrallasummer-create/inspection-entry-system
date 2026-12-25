"""离线只读 CLI：python -m scripts.wps_readonly。"""

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

import httpx2

from config.settings import Settings
from src.adapters.wps.et_http_policy import (
    SignatureState,
    build_timeout_policy,
)
from src.adapters.wps.et_http_transport import QueryLimits
from src.adapters.wps.et_sheet_adapter import (
    EtRangeLimits,
    EtSheetAdapter,
    EtTargets,
)
from src.adapters.wps.http_factory import build_wps_http_factory
from src.adapters.wps.ratelimit import TokenBucket

MAX_FIXTURE_BYTES = 1048576


def _fail(code: str, message: str, requested_mode: str = "mock", text: bool = False) -> int:
    doc: dict[str, object] = {
        "mode": requested_mode,
        "synthetic": True,
        "error": {"code": code, "message": message},
    }
    if text:
        print(f'mode="{requested_mode}"')
        print("synthetic=true")
        print(f"error={json.dumps(doc['error'])}")
    else:
        print(json.dumps(doc))
    return {
        "E_USAGE": 2,
        "E_FIXTURE": 2,
        "E_MODE": 3,
        "E_TARGET": 3,
        "E_POLICY": 3,
        "E_READ": 4,
    }[code]


def _load_fixture(path: str) -> tuple[dict[str, object] | None, tuple[str, str] | None]:
    p = Path(path)
    if not p.exists():
        return None, ("E_FIXTURE", "fixture not found")
    if p.stat().st_size > MAX_FIXTURE_BYTES:
        return None, ("E_FIXTURE", "fixture too large")
    try:
        text = p.read_text(encoding="utf-8")
    except Exception:
        return None, ("E_FIXTURE", "fixture read error")
    try:

        def _reject_dup(pairs: list[tuple[str, object]]) -> dict[str, object]:
            d = {}
            for k, v in pairs:
                if k in d:
                    raise ValueError(f"dup:{k}")
                d[k] = v
            return d

        def _reject_const(s: str) -> object:
            raise ValueError(f"const:{s}")

        fx = json.loads(text, object_pairs_hook=_reject_dup, parse_constant=_reject_const)
    except Exception:
        return None, ("E_FIXTURE", "fixture JSON error")
    # 严格校验
    if not isinstance(fx, dict):
        return None, ("E_FIXTURE", "fixture must be object")
    if set(fx.keys()) != {"schema_version", "targets", "responses"}:
        return None, ("E_FIXTURE", "fixture top-level keys")
    if not isinstance(fx["schema_version"], int) or isinstance(fx["schema_version"], bool):
        return None, ("E_FIXTURE", "schema_version must be int")
    if fx["schema_version"] != 1:
        return None, ("E_FIXTURE", "unknown schema_version")
    tg = fx["targets"]
    if not isinstance(tg, dict) or set(tg.keys()) != {"file_id", "worksheet_ids"}:
        return None, ("E_FIXTURE", "targets keys")
    if not isinstance(tg["file_id"], str) or not tg["file_id"]:
        return None, ("E_FIXTURE", "file_id")
    wids = tg["worksheet_ids"]
    if not isinstance(wids, list) or not wids:
        return None, ("E_FIXTURE", "worksheet_ids")
    for w in wids:
        if not isinstance(w, int) or isinstance(w, bool) or w <= 0:
            return None, ("E_FIXTURE", "worksheet_ids elements")
    if len(set(wids)) != len(wids):
        return None, ("E_FIXTURE", "worksheet_ids duplicate")
    if not isinstance(fx["responses"], list):
        return None, ("E_FIXTURE", "responses must be list")
    for r in fx["responses"]:
        if not isinstance(r, dict):
            return None, ("E_FIXTURE", "response must be object")
        if set(r.keys()) != {"method", "path", "query", "status_code", "json_body"}:
            return None, ("E_FIXTURE", "response keys")
        if r["method"] != "GET":
            return None, ("E_FIXTURE", "method must be GET")
        if not isinstance(r["path"], str) or not r["path"]:
            return None, ("E_FIXTURE", "path")
        if not isinstance(r["query"], dict):
            return None, ("E_FIXTURE", "query")
        for k, v in r["query"].items():
            if not isinstance(k, str) or not isinstance(v, str):
                return None, ("E_FIXTURE", "query values")
        sc = r["status_code"]
        if not isinstance(sc, int) or isinstance(sc, bool) or not (100 <= sc <= 599):
            return None, ("E_FIXTURE", "status_code")
        if not isinstance(r["json_body"], (dict, list)):
            return None, ("E_FIXTURE", "json_body")
    return fx, None


def _make_handler(fx: dict[str, object]) -> Callable[[httpx2.Request], httpx2.Response]:
    def handler(request: httpx2.Request) -> httpx2.Response:
        matches = []
        responses = fx["responses"]
        assert isinstance(responses, list)
        for r in responses:
            if r["method"] == request.method and r["path"] == request.url.path:
                q = sorted(request.url.params.multi_items())
                if q == sorted(r["query"].items()):
                    matches.append(r)
        if len(matches) != 1:
            return httpx2.Response(500, json={"msg": "no unique match", "code": 500})
        m = matches[0]
        return httpx2.Response(m["status_code"], json=m["json_body"])

    return handler


def _parse_range(s: str) -> tuple[int, int, int, int] | None:
    try:
        parts = [int(x) for x in s.split(",")]
    except ValueError:
        return None
    if len(parts) != 4:
        return None
    r1, c1, r2, c2 = parts
    if not all(p > 0 for p in parts):
        return None
    if r1 > r2 or c1 > c2:
        return None
    return r1, c1, r2, c2


class _CliParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        doc: dict[str, object] = {
            "mode": "mock",
            "synthetic": True,
            "error": {"code": "E_USAGE", "message": message},
        }
        print(json.dumps(doc))
        self.exit(2)


def main(argv: list[str] | None = None) -> int:
    ap = _CliParser(prog="scripts.wps_readonly")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("list-worksheets", "read-range"):
        p = sub.add_parser(name)
        p.add_argument("--mode", default="mock", choices=["mock", "live"])
        p.add_argument("--fixture", required=True)
        p.add_argument("--file-id", required=True)
        p.add_argument("--base-url", default=None)
        p.add_argument("--allow-host", action="append", required=True)
        p.add_argument("--allow-port", action="append", required=True, type=int)
        p.add_argument("--text", action="store_true")
        if name == "read-range":
            p.add_argument("--sheet-id", required=True, type=int)
            p.add_argument("--range", required=True)
    args = ap.parse_args(argv)

    # mode 先拒
    if args.mode == "live":
        return _fail(
            "E_MODE", "requested_mode=live rejected", requested_mode="live", text=args.text
        )
    if args.mode != "mock":
        return _fail("E_MODE", "unknown mode", requested_mode=args.mode, text=args.text)

    # fixture
    fx, err = _load_fixture(args.fixture)
    if err:
        code, msg = err
        return _fail(code, msg, text=args.text)
    assert fx is not None

    # 目标一致
    targets = fx["targets"]
    assert isinstance(targets, dict)
    if args.file_id != targets["file_id"]:
        return _fail("E_TARGET", "file_id not in fixture", text=args.text)

    # Settings
    try:
        s = Settings(_env_file=None, wps_mode="mock")
    except Exception:
        return _fail("E_POLICY", "Settings error", text=args.text)
    base_url = args.base_url if args.base_url is not None else s.wps_api_base_url
    if not base_url or not isinstance(base_url, str):
        return _fail("E_POLICY", "empty base_url", text=args.text)
    # host/port
    hosts = set(args.allow_host)
    try:
        ports = set(int(p) for p in args.allow_port)
    except ValueError:
        return _fail("E_USAGE", "port", text=args.text)
    for port_num in ports:
        if not 1 <= port_num <= 65535:
            return _fail("E_USAGE", "port range", text=args.text)
    from urllib.parse import urlparse

    try:
        parsed = urlparse(base_url)
    except Exception:
        return _fail("E_POLICY", "bad base_url", text=args.text)
    if parsed.scheme not in ("https", "http"):
        return _fail("E_POLICY", "bad url scheme", text=args.text)
    url_host = parsed.hostname or ""
    url_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if url_host not in hosts:
        return _fail("E_POLICY", "host not allowed", text=args.text)
    if url_port not in ports:
        return _fail("E_POLICY", "port not allowed", text=args.text)
    try:
        timeout = build_timeout_policy(
            s.wps_timeout_connect,
            s.wps_timeout_read,
            s.wps_timeout_write,
            s.wps_timeout_pool,
        )
    except Exception:
        return _fail("E_POLICY", "timeout policy error", text=args.text)

    # range
    sheet_id = None
    range_str = None
    if args.command == "read-range":
        if args.sheet_id <= 0 or isinstance(args.sheet_id, bool):
            return _fail("E_USAGE", "sheet_id", text=args.text)
        rng = _parse_range(args.range)
        if rng is None:
            return _fail("E_USAGE", "range format", text=args.text)
        r1, c1, r2, c2 = rng
        # 五范围限值前置 → E_POLICY
        if r2 > 1000 or c2 > 100:
            return _fail("E_POLICY", "range index over limit", text=args.text)
        if (r2 - r1 + 1) > 100:
            return _fail("E_POLICY", "rows span over limit", text=args.text)
        if (c2 - c1 + 1) > 26:
            return _fail("E_POLICY", "cols span over limit", text=args.text)
        if (r2 - r1 + 1) * (c2 - c1 + 1) > 2600:
            return _fail("E_POLICY", "cells over limit", text=args.text)
        sheet_id = args.sheet_id
        if sheet_id > 100:
            return _fail("E_POLICY", "worksheet_id over limit", text=args.text)
        if sheet_id not in targets["worksheet_ids"]:
            return _fail("E_TARGET", "sheet not in fixture", text=args.text)
        range_str = f"range:{r1}:{c1}:{r2}:{c2}"

    # range 五限值前置（在 Settings/URL 之后、读取之前）

    # 读取
    c = httpx2.Client(transport=httpx2.MockTransport(_make_handler(fx)))
    try:
        t = build_wps_http_factory(
            wps_mode="mock",
            client=c,
            base_url=base_url,
            host_whitelist=frozenset(hosts),
            allowed_ports=frozenset(ports),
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
            max_body_bytes=1048576,
            signature_state=SignatureState.OFF,
            has_signer_capability=False,
        )
        adapter = EtSheetAdapter(
            targets=EtTargets(
                worksheets_by_file={args.file_id: frozenset(targets["worksheet_ids"])}
            ),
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
        data: dict[str, object]
        target: dict[str, object]
        if args.command == "list-worksheets":
            sheets = adapter.list_worksheets(args.file_id)
            data = {"sheets": [{"sheet_id": sh.sheet_id, "name": sh.name} for sh in sheets]}
            target = {"file_id": args.file_id}
        else:
            assert range_str is not None
            cells = adapter.find_rows(args.file_id, str(sheet_id), range_str)
            data = {
                "cells": [
                    {
                        "row": cl.row,
                        "col": cl.col,
                        "value": cl.value,
                        "formula": cl.formula,
                        "display": cl.display,
                    }
                    for cl in cells
                ]
            }
            target = {"file_id": args.file_id, "sheet_id": sheet_id, "range": args.range}
    except Exception:
        return _fail("E_READ", "read failed", text=args.text)
    finally:
        c.close()

    doc = {
        "mode": "mock",
        "synthetic": True,
        "command": args.command,
        "target": target,
        "data": data,
    }
    if args.text:
        for k in ("mode", "synthetic", "command"):
            print(f"{k}={json.dumps(doc[k])}")
        print(f"target={json.dumps(doc['target'])}")
        print(f"data={json.dumps(doc['data'])}")
    else:
        print(json.dumps(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
