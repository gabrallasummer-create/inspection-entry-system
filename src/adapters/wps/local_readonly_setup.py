"""Opt-in loopback OAuth setup, independent of the mock-only product factory.

No credentials, authorization codes or tokens are persisted or logged. This
module exchanges a user-approved code at the fixed official token endpoint,
then checks the bound workbook. The explicit synthetic append mode also runs a one-shot probe.
Run explicitly with ``python -m ...``.
"""

from __future__ import annotations

import argparse
import html
import json
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2

from src.adapters.wps.identity_date_live_probe import ProbeResult, probe_identity_date
from src.adapters.wps.local_append_probe import (
    FORMULA_ROW,
    MARKER,
    REPORT_FORMULA,
    SHEET_NAME,
    probe_append,
    probe_report_formula,
)
from src.adapters.wps.local_setup_protocol import MAX_BODY, SetupFailure, unique_json
from src.adapters.wps.readonly_headers import FILE_ID, verify_headers
from src.adapters.wps.readonly_worksheets import SheetMetadata, VerifiedTarget, read_metadata

AUTH_URL = "https://openapi.wps.cn/oauth2/auth"
TOKEN_URL = "https://openapi.wps.cn/oauth2/token"
SCOPE = "kso.sheets.read"
WRITE_SCOPE = "kso.sheets.readwrite"
PORT = 18765
TTL = 900


def one(values: dict[str, list[str]], key: str) -> str:
    found = values.get(key)
    if found is None or len(found) != 1 or not found[0] or len(found[0]) > 4096:
        raise SetupFailure()
    return found[0]


class LocalSetup:
    """One authorization attempt, bounded lifetime, secret-free representation."""

    def __init__(
        self,
        port: int = PORT,
        target: VerifiedTarget | None = None,
        *,
        check_headers: bool = False,
        request_write_scope: bool = False,
        append_attempt: Path | None = None,
        verify_report_formula: bool = False,
        verify_identity_date: bool = False,
    ) -> None:
        if type(port) is not int or not 1024 <= port <= 65535:
            raise SetupFailure()
        if verify_identity_date and (
            append_attempt is not None
            or verify_report_formula
            or request_write_scope
            or not check_headers
            or target is None
        ):
            raise SetupFailure()
        if append_attempt is not None and (not request_write_scope or not check_headers):
            raise SetupFailure()
        if (check_headers or request_write_scope) and (target is None or target.file_id != FILE_ID):
            raise SetupFailure()
        self.scope = WRITE_SCOPE if request_write_scope else SCOPE
        if verify_report_formula and append_attempt is None:
            raise SetupFailure()
        self.verify_identity_date = verify_identity_date
        self.identity_date_result: ProbeResult | None = None
        self.verify_report_formula = verify_report_formula
        self.append_attempt = append_attempt
        self.append_result: tuple[int, str] | None = None
        self.check_headers = check_headers
        self.target = target
        self.metadata: tuple[SheetMetadata, ...] = ()
        self.origin = f"http://127.0.0.1:{port}"
        self.redirect_uri = self.origin + "/wps/callback"
        self.entry_path = "/setup/" + secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self.state = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + TTL
        self.phase = "ready"
        self.client_id = ""
        self._secret = ""
        self._token = ""
        self.token_deadline = 0.0

    def __repr__(self) -> str:
        return "LocalSetup(<redacted>)"

    def clear(self) -> None:
        self._secret = ""
        self._token = ""
        self.client_id = ""
        self.metadata = ()
        self.append_result = None
        self.identity_date_result = None
        self.phase = "closed"

    def alive(self) -> bool:
        return time.monotonic() < self.deadline and self.phase != "closed"

    def start(self, values: dict[str, list[str]]) -> str:
        if not self.alive() or self.phase != "ready":
            raise SetupFailure()
        if set(values) != {"csrf", "app_id", "app_key"}:
            raise SetupFailure()
        if not secrets.compare_digest(one(values, "csrf"), self.csrf):
            raise SetupFailure()
        app_id, app_key = one(values, "app_id"), one(values, "app_key")
        if not app_id.isascii() or not app_id.isalnum() or any(ord(c) < 33 for c in app_key):
            raise SetupFailure()
        self.client_id, self._secret = app_id, app_key
        self.phase = "authorizing"
        return (
            AUTH_URL
            + "?"
            + urlencode(
                {
                    "client_id": app_id,
                    "response_type": "code",
                    "redirect_uri": self.redirect_uri,
                    "scope": self.scope,
                    "state": self.state,
                }
            )
        )

    def finish(self, values: dict[str, list[str]], client: httpx2.Client) -> None:
        if not self.alive() or self.phase != "authorizing":
            raise SetupFailure()
        if not secrets.compare_digest(one(values, "state"), self.state):
            raise SetupFailure()
        # Matching-state callbacks consume this attempt even on denial/failure.
        self.phase = "failed"
        secret, self._secret = self._secret, ""
        try:
            if set(values) != {"state", "code"}:
                raise SetupFailure()
            code = one(values, "code")
            request = httpx2.Request(
                "POST",
                TOKEN_URL,
                headers={"content-type": "application/x-www-form-urlencoded"},
                content=urlencode(
                    {
                        "grant_type": "authorization_code",
                        "client_id": self.client_id,
                        "client_secret": secret,
                        "code": code,
                        "redirect_uri": self.redirect_uri,
                    }
                ).encode(),
            )
            request.extensions["timeout"] = httpx2.Timeout(10).as_dict()
            response = client.send(request, stream=True, auth=None, follow_redirects=False)
            try:
                if response.status_code != 200:
                    raise SetupFailure()
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > MAX_BODY:
                        raise SetupFailure()
                    body.extend(chunk)
                data = json.loads(body, object_pairs_hook=unique_json)
            finally:
                response.close()
            if not isinstance(data, dict) or "error" in data:
                raise SetupFailure()
            if "code" in data and (type(data["code"]) is not int or data["code"] != 0):
                raise SetupFailure()
            token, expiry = data.get("access_token"), data.get("expires_in")
            if (
                not isinstance(token, str)
                or not token
                or len(token) > 16384
                or not token.isascii()
                or any(ord(c) <= 32 or ord(c) == 127 for c in token)
                or type(expiry) is not int
                or not 0 < expiry <= 7200
                or str(data.get("token_type", "")).lower() != "bearer"
            ):
                raise SetupFailure()
            if self.target is None:
                self._token = token
                self.token_deadline = time.monotonic() + expiry
                self.phase = "authorized"
            else:
                self.phase = "read_failed"
                self.metadata = read_metadata(client, self.target, token)
                self.phase = "read_verified"
                if self.check_headers:
                    self.phase = "headers_failed"
                    verify_headers(client, self.target, token, self.metadata)
                    self.phase = "headers_verified"
                if self.verify_identity_date:
                    self.phase = "identity_date_unverified"
                    self.identity_date_result = probe_identity_date(
                        client, self.target, token, self.metadata
                    )
                    self.phase = "identity_date_observed"
                if self.append_attempt is not None:
                    # Separate the initial header-read burst from the write probe.
                    time.sleep(1)
                    if self.verify_report_formula:
                        self.phase = "formula_unverified"
                        acknowledged = probe_report_formula(
                            client, self.target, token, self.metadata, self.append_attempt
                        )
                        self.phase = "formula_verified" if acknowledged else "formula_display_only"
                    else:
                        self.phase = "append_unverified"
                        self.append_result = probe_append(
                            client, self.target, token, self.metadata, self.append_attempt
                        )
                        self.phase = "append_verified"
        except Exception:
            # Do not retain upstream exception context containing request data.
            raise SetupFailure() from None
        finally:
            secret = ""


def handler_for(setup: LocalSetup, client: httpx2.Client) -> type[BaseHTTPRequestHandler]:
    permission_label = "读写" if setup.scope == WRITE_SCOPE else "只读"

    operation = "本入口只进行读取验证。"
    if setup.verify_identity_date:
        operation = (
            "四表表头核对后，只读扫描示例DEMO-A-350中的固定测试标记并回读。"
            "该模式不会追加；真实写入需经验证的隔离目标或服务端原子幂等。"
        )
    elif setup.verify_report_formula:
        operation = (
            "WPS 授权完成且四表表头核对通过后，"
            f"本机工具将核对 {SHEET_NAME} 第 {FORMULA_ROW} 行的合成标记 {MARKER}，"
            f"向空白的 N{FORMULA_ROW} 写入 {REPORT_FORMULA}，并回读显示值。"
        )
    elif setup.append_attempt is not None:
        operation = (
            "WPS 授权完成且四表表头核对通过后，"
            f"本机工具将自动向 {SHEET_NAME} 追加一条合成记录并回读。"
            f"C（序号）和 D（批次）均为 {MARKER}，M（比表面积）为 10。"
            "回读会检查 N 列原始值。已有本地发送记录时只尝试回读。"
        )

    class Handler(BaseHTTPRequestHandler):
        server_version = "X20Local"
        sys_version = ""

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(3)

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def send_page(self, status: int, body: str) -> None:
            raw = (
                f"<!doctype html><meta charset=utf-8><title>X20 本机{permission_label}接入</title>"
                + body
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            )
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def safe_host(self) -> bool:
            return self.headers.get_all("Host") == [urlsplit(setup.origin).netloc]

        def redirect(self, location: str) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_GET(self) -> None:
            if not self.safe_host() or not setup.alive():
                self.send_page(403, "<p>入口已失效。</p>")
                return
            parsed = urlsplit(self.path)
            if parsed.path == setup.entry_path and not parsed.query and setup.phase == "ready":
                self.send_page(
                    200,
                    f"<h1>X20 本机{permission_label}接入</h1>"
                    f"<p>申请传统表格{permission_label}授权。{html.escape(operation)}"
                    "密钥仅用于本次授权，保留在本机进程内存，不保存到文件或日志。"
                    "请勿在聊天中发送密钥。</p>"
                    f'<form method="post" action="{html.escape(setup.entry_path)}" '
                    'autocomplete="off">'
                    f'<input type="hidden" name="csrf" value="{setup.csrf}">'
                    '<p><label>现有应用 APPID <input name="app_id" required '
                    'maxlength="4096"></label></p>'
                    '<p><label>现有应用 APPKEY <input type="password" name="app_key" required '
                    'maxlength="4096" autocomplete="off"></label></p>'
                    f"<button>前往 WPS 确认{permission_label}授权</button></form>",
                )
            elif parsed.path == "/wps/callback":
                try:
                    setup.finish(
                        parse_qs(parsed.query, keep_blank_values=True, max_num_fields=8), client
                    )
                except (SetupFailure, ValueError):
                    self.redirect(setup.entry_path + "/result")
                    return
                self.redirect(setup.entry_path + "/result")
            elif parsed.path == setup.entry_path + "/result" and not parsed.query:
                if (
                    setup.phase == "identity_date_observed"
                    and setup.identity_date_result is not None
                ):
                    result = setup.identity_date_result
                    self.send_page(
                        200,
                        "<h1>固定测试值观察结果</h1><p>"
                        + html.escape(result.observation.value)
                        + "；仅反映固定值的原始与显示结果，不代表生产验收。"
                        + "本次只读对账，未追加。"
                        + "</p>",
                    )
                elif setup.phase == "formula_verified":
                    self.send_page(
                        200,
                        f"<h1>公式写入请求已获 WPS 确认</h1><p>{SHEET_NAME} N{FORMULA_ROW}"
                        " 显示值为 9.5。公式文本待核对。</p>",
                    )
                elif setup.phase == "formula_display_only":
                    self.send_page(
                        200,
                        "<h1>公式写入响应超时</h1>"
                        f"<p>{SHEET_NAME} N{FORMULA_ROW} 显示值为 9.5。"
                        "WPS 写入响应及实际公式文本待核对。</p>",
                    )
                elif setup.phase == "append_verified" and setup.append_result is not None:
                    row, report = setup.append_result
                    label = {
                        "blank": "原始值为空或未返回",
                        "expected_value": "原始值为 9.5",
                        "other": "原始值存在，与 9.5 不同",
                    }[report]
                    self.send_page(
                        200,
                        f"<h1>合成记录追加回读通过</h1><p>{SHEET_NAME} 第 {row} 行，"
                        f"C、D、M 已核对。N 列{label}。</p>",
                    )
                elif setup.phase in {"read_verified", "headers_verified", "headers_failed"}:
                    header_status = {
                        "headers_verified": "<p>四表指定表头已核对。</p>",
                        "headers_failed": "<p>指定表头未能全部核对，请检查范围与权限。</p>",
                    }.get(setup.phase, "")
                    rows = "".join(
                        "<tr><td>"
                        + html.escape(item.name)
                        + "</td><td>"
                        + html.escape(item.sheet_id)
                        + "</td><td>"
                        + html.escape(str(item.area))
                        + "</td></tr>"
                        for item in setup.metadata
                    )
                    scope_status = (
                        "<p>读写授权请求已完成凭据交换。实际写入能力待验证。</p>"
                        if setup.scope == WRITE_SCOPE
                        else ""
                    )
                    self.send_page(
                        200,
                        "<h1>四表只读元信息已回读</h1><p>未读业务单元格，未写入表格。"
                        "范围为API返回的零基编辑区域，不代表完整公式核验。</p>"
                        + scope_status
                        + header_status
                        + "<table><tr><th>工作表</th><th>标识</th><th>范围</th></tr>"
                        + rows
                        + "</table>",
                    )
                else:
                    message = {
                        "identity_date_unverified": ("固定测试标记扫描或读取未确认；本次未追加。"),
                        "formula_unverified": "公式写入或回读未确认，请核对目标单元格。",
                        "append_unverified": (
                            "单条追加未取得可核验回执。若已有本地发送记录，"
                            "再次运行只尝试按标记回读。"
                        ),
                        "authorized": "只读授权凭据已在本机取得；尚未读取或写入任何表格。",
                        "read_failed": (
                            "授权凭据已取得，但四表只读回读未通过；未写入，不能称验收通过。"
                        ),
                    }.get(setup.phase, "本次授权未完成，请关闭此入口后重新启动，不要重复提交。")
                    self.send_page(200, "<h1>本次结果</h1><p>" + message + "</p>")
            else:
                self.send_page(404, "<p>未找到入口。</p>")

        def do_POST(self) -> None:
            if (
                not self.safe_host()
                or self.path != setup.entry_path
                or self.headers.get_all("Origin") != [setup.origin]
                or self.headers.get("Transfer-Encoding") is not None
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or len(self.headers.get_all("Content-Length", [])) != 1
            ):
                self.send_page(403, "<p>请求不符合本机接入要求。</p>")
                return
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 16384:
                    raise SetupFailure()
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise SetupFailure()
                values = parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=4)
                location = setup.start(values)
            except (SetupFailure, ValueError, UnicodeError):
                self.send_page(400, "<p>本次输入无效或已提交，请重新启动本机入口。</p>")
                return
            self.send_page(
                200,
                f"<h1>准备就绪</h1><p>下一页由WPS展示实际授权范围，请核对传统表格{permission_label}权限。{html.escape(operation)}</p>"
                f'<a href="{html.escape(location, quote=True)}" rel="noreferrer">'
                f"打开WPS{permission_label}授权页</a>",
            )

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(
        description="X20 loopback-only, one-attempt OAuth setup with readback"
    )
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--file-id", required=True)
    parser.add_argument("--file-id-source", required=True)
    parser.add_argument("--verify-headers", action="store_true")
    parser.add_argument("--request-write-scope", action="store_true")
    write_mode = parser.add_mutually_exclusive_group()
    write_mode.add_argument("--append-one-synthetic-row", action="store_true")
    write_mode.add_argument("--verify-synthetic-report-formula", action="store_true")
    write_mode.add_argument("--verify-synthetic-identity-date", action="store_true")
    args = parser.parse_args()
    old_write_probe = args.append_one_synthetic_row or args.verify_synthetic_report_formula
    write_probe = old_write_probe or args.verify_synthetic_identity_date
    setup = LocalSetup(
        args.port,
        VerifiedTarget(args.file_id, args.file_id_source),
        check_headers=args.verify_headers or write_probe,
        request_write_scope=args.request_write_scope or old_write_probe,
        verify_report_formula=args.verify_synthetic_report_formula,
        verify_identity_date=args.verify_synthetic_identity_date,
        append_attempt=(Path.home() / f".{MARKER}.wps-append-attempt" if old_write_probe else None),
    )
    with (
        httpx2.Client(trust_env=False, follow_redirects=False, timeout=10) as client,
        HTTPServer(("127.0.0.1", args.port), handler_for(setup, client)) as server,
    ):
        server.timeout = 1
        # Only the local entry URL is printed, never callback query or credentials.
        print("X20_LOCAL_ENTRY=" + setup.origin + setup.entry_path, flush=True)
        print("X20_CALLBACK=" + setup.redirect_uri, flush=True)
        try:
            while setup.alive():
                server.handle_request()
        except KeyboardInterrupt:
            pass
        finally:
            setup.clear()


if __name__ == "__main__":
    main()
