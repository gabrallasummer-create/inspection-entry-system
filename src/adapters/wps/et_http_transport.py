"""S2-a2 · et 传输边界的**真实出网实现**（纯离线注入 client，无 httpx / 网络 / DB / token / 签名）。

本件实现 S1 `Transport` 协议（`send(EtRequest) -> EtResponse`），**消费** a1
（`et_http_policy.py`）纯函数策略 + **注入**的 HTTP client；自身**不 import httpx、
不建客户端、不发真实请求、不读 token、不连 DB、不计算签名**。真实 client 绑定属未来独立验证。

权威收尾条款（《S2a2离线限定实施单》+《S2a2独立初核-Query接入返修单》）落地：
  1. `client.send` 只接**无 `?` 的 URL** + 独立有序 `query`（禁双拼）；range_data 四键
     **row_from / row_to / col_from / col_to**（= 冻结 S1 `EtSheetAdapter.find_rows` 官方字段，
     **非自造**）；strict-ASCII 无前导零 decimal、row_from<=row_to / col_from<=col_to、
     坐标/跨度/项数上限、worksheet_id 严格 integer 无前导零 + 显式上限。
  2. 固定安全 `Diagnostic`（`take_diagnostics()` 取清、仅固定 code）；**不改 `EtResponse` /
     冻结错误协议**；status/header 类型严查（bool status 拒）；invalid body 保留 status +
     `json_body=None`；严拒 NaN/Inf/UTF8错/嵌套重复键、body 大小上限先限再解析。
  3. 转换异常按**冻结** `WpsTransportError` + `TransportCode`；注入异常带严格 bool delivery 事实
     + **固定安全证据码 `EvidenceCode`**（禁任意 str，防泄漏异常原文/Header，消费前复核）；
     未知异常安全收口 possibly_delivered=True、不外泄 str(exc)、
     不吞 KeyboardInterrupt/SystemExit。
  4. 最终 URL 复核（不因 a1 factory 输出存在就信任）；请求 header 仅 str 且禁 CR/LF；
     `QueryLimits` / `max_body_bytes` 严格正整数（禁 bool/NaN/负/零）；Mapping 校验时快照。

对应 `docs/reports/M5-b-3-WPS365只读接入-S2最小实施申请.md` §2.1 的 a2。
"""

from __future__ import annotations

import enum
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol
from urllib.parse import urlsplit

from src.adapters.wps.errors import TransportCode, WpsTransportError
from src.adapters.wps.et_http_policy import (
    SignatureState,
    TimeoutPolicy,
    WpsHttpPolicyError,
    assert_s1_read_request,
    build_redirect_policy,
    build_signature_policy,
    build_timeout_policy,
    validate_base_target,
    would_follow_redirect,
)
from src.adapters.wps.et_transport import EtRequest, EtResponse

__all__ = (
    "DiagnosticCode",
    "EvidenceCode",
    "RawHttpResponse",
    "InjectedTransportError",
    "InjectedTimeout",
    "InjectedConnectionError",
    "InjectedProtocolError",
    "InjectedHttpClient",
    "QueryLimits",
    "HttpTransport",
    "assert_final_url_safe",
    "take_diagnostics",
)


class DiagnosticCode(enum.StrEnum):
    """固定安全诊断码。**只有码**，不含响应原文 / Header / 异常文本。"""

    BODY_TOO_LARGE = "BODY_TOO_LARGE"
    BODY_UTF8_ERROR = "BODY_UTF8_ERROR"
    BODY_NOT_JSON_OBJECT = "BODY_NOT_JSON_OBJECT"
    BODY_DUPLICATE_KEY = "BODY_DUPLICATE_KEY"
    BODY_NAN_OR_INF = "BODY_NAN_OR_INF"
    STATUS_CODE_INVALID = "STATUS_CODE_INVALID"
    RESPONSE_HEADER_TYPE_INVALID = "RESPONSE_HEADER_TYPE_INVALID"
    REQUEST_HEADER_TYPE_INVALID = "REQUEST_HEADER_TYPE_INVALID"
    REQUEST_HEADER_CONTROL_CHAR = "REQUEST_HEADER_CONTROL_CHAR"
    URL_CONTROL_CHAR = "URL_CONTROL_CHAR"
    QUERY_INVALID = "QUERY_INVALID"
    SIGNATURE_NOT_OFF = "SIGNATURE_NOT_OFF"
    TRANSPORT_FAULT = "TRANSPORT_FAULT"


class EvidenceCode(enum.StrEnum):
    """注入传输异常的**固定安全证据码**（禁任意 str ⇒ 防把异常原文/Header 送进 evidence）。"""

    TIMEOUT = "ET_HTTP_TIMEOUT"
    CONNECTION_REFUSED = "ET_HTTP_CONNECTION_REFUSED"
    PROTOCOL = "ET_HTTP_PROTOCOL"
    TRANSPORT = "ET_HTTP_TRANSPORT"
    UNKNOWN_EXCEPTION = "ET_HTTP_UNKNOWN_EXCEPTION"


def _require_positive_int(value: object, label: str) -> int:
    """严格正整数：禁 bool（int 子类）/ 非 int（NaN·Inf·float）/ 零 / 负。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WpsHttpPolicyError(f"{label} 必须为正整数（禁 bool/NaN/负/零），实际 {value!r}")
    return value


@dataclass(frozen=True)
class RawHttpResponse:
    """注入 client 返回的原始响应（未经策略判定）。`body` 为原始字节。"""

    status_code: int
    headers: Mapping[str, str]
    body: bytes


class InjectedTransportError(Exception):
    """注入 client 抛的传输异常：带**严格 bool** delivery 事实 + **固定安全证据码**。

    `evidence_code` 必须是 `EvidenceCode`（禁任意 str ⇒ 不泄漏异常原文 / Header）；
    仅持安全码，不持异常原文。字段可被事后改写 ⇒ 消费处（`_to_transport_error`）复核。
    """

    def __init__(self, *, possibly_delivered: bool, evidence_code: EvidenceCode) -> None:
        if not isinstance(possibly_delivered, bool):
            raise TypeError("possibly_delivered 必须严格 bool")
        if not isinstance(evidence_code, EvidenceCode):
            raise ValueError("evidence_code 必须是 EvidenceCode 固定安全枚举（禁任意 str）")
        super().__init__(str(evidence_code))
        self.possibly_delivered = possibly_delivered
        self.evidence_code = evidence_code


class InjectedTimeout(InjectedTransportError):
    """超时（映射 `TransportCode.TIMEOUT`）。"""


class InjectedConnectionError(InjectedTransportError):
    """连接故障（映射 `TransportCode.CONNECTION_REFUSED`）。"""


class InjectedProtocolError(InjectedTransportError):
    """协议故障（映射 `TransportCode.SERVER_ERROR`）。"""


class InjectedHttpClient(Protocol):
    """注入的 HTTP client 协议：只发一次、返回原始响应或抛注入异常；不含策略判定。"""

    def send(
        self,
        method: str,
        url: str,
        *,
        query: Sequence[tuple[str, str]],
        headers: Mapping[str, str],
        timeout: TimeoutPolicy,
        follow_redirects: bool,
    ) -> RawHttpResponse: ...


# 固定安全诊断出口（模块级累加器；take_diagnostics 取清）。
_DIAGNOSTICS: list[DiagnosticCode] = []


def _emit(code: DiagnosticCode) -> None:
    _DIAGNOSTICS.append(code)


def take_diagnostics() -> tuple[DiagnosticCode, ...]:
    """取出并**清空**累计诊断码（仅固定 code，无原文）。"""
    out = tuple(_DIAGNOSTICS)
    _DIAGNOSTICS.clear()
    return out


@dataclass(frozen=True)
class QueryLimits:
    """query 数值上限（全注入、严格正整数；与冻结 S1 `EtRangeLimits` 同名同义）。"""

    max_row_index: int
    max_col_index: int
    max_rows_per_read: int
    max_cols_per_read: int
    max_cells_per_read: int
    max_worksheet_id: int
    max_value_len: int

    def __post_init__(self) -> None:
        for name, value in self.__dict__.items():
            _require_positive_int(value, f"QueryLimits.{name}")


#: range_data 官方四 query 键（= 冻结 S1 `EtSheetAdapter.find_rows` 发送的字段）。
_RANGE_DATA_KEYS = ("row_from", "row_to", "col_from", "col_to")


def _has_control_char(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _has_control_or_space(text: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def assert_final_url_safe(
    final_url: str, *, host_whitelist: frozenset[str], allowed_ports: frozenset[int]
) -> str:
    """最终 URL 复核（term 4：不因 a1 factory 输出存在就信任；策略字段从最终 URL 重新派生）。"""
    if _has_control_or_space(final_url):
        _emit(DiagnosticCode.URL_CONTROL_CHAR)
        raise WpsHttpPolicyError("最终 URL 含控制字符/空白（禁止）")
    if "?" in final_url or "#" in final_url or "\\" in final_url:
        _emit(DiagnosticCode.URL_CONTROL_CHAR)
        raise WpsHttpPolicyError("最终 URL 禁 query/fragment 分隔符或反斜线（query 须单独入参）")
    parts = urlsplit(final_url)
    if parts.scheme != "https":
        _emit(DiagnosticCode.URL_CONTROL_CHAR)
        raise WpsHttpPolicyError(f"最终 URL 须 https，实际 {parts.scheme!r}")
    host = parts.hostname
    if not host or host not in host_whitelist:
        _emit(DiagnosticCode.URL_CONTROL_CHAR)
        raise WpsHttpPolicyError("最终 URL host 未命中白名单")
    try:
        port = parts.port
    except ValueError:
        _emit(DiagnosticCode.URL_CONTROL_CHAR)
        raise WpsHttpPolicyError("最终 URL 端口越界") from None
    resolved = port if port is not None else 443
    if resolved not in allowed_ports:
        _emit(DiagnosticCode.URL_CONTROL_CHAR)
        raise WpsHttpPolicyError(f"最终 URL 端口 {resolved} 不在显式允许集合")
    return final_url


class _NanInf(Exception):
    """JSON 含 NaN / Infinity（内部，转 BODY_NAN_OR_INF 诊断）。"""


class _DupKey(Exception):
    """JSON 对象含重复键（内部，转 BODY_DUPLICATE_KEY 诊断）。"""


def _reject_constant(_value: str) -> float:
    raise _NanInf


def _reject_dup_keys(pairs: Sequence[tuple[str, object]]) -> dict[str, object]:
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise _DupKey
        seen.add(key)
    return dict(pairs)


def _snapshot_request_headers(headers: Mapping[str, str]) -> Mapping[str, str]:
    """快照 + 校验请求 header：键值须 str，禁控制字符（含 CR/LF）；返回不可变快照。"""
    snap: dict[str, str] = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            _emit(DiagnosticCode.REQUEST_HEADER_TYPE_INVALID)
            raise WpsHttpPolicyError("请求 header 键值必须为 str")
        if _has_control_char(key) or _has_control_char(value):
            _emit(DiagnosticCode.REQUEST_HEADER_CONTROL_CHAR)
            raise WpsHttpPolicyError("请求 header 禁控制字符（含 CR/LF）")
        snap[key] = value
    return MappingProxyType(dict(snap))


class HttpTransport:
    """S1 `Transport` 的纯离线实现：消费 a1 策略 + 注入 client；不发真实请求。"""

    def __init__(
        self,
        client: InjectedHttpClient,
        *,
        base_url: str,
        host_whitelist: frozenset[str],
        allowed_ports: frozenset[int],
        signature_state: object,
        has_signer_capability: object,
        timeout: TimeoutPolicy,
        query_limits: QueryLimits,
        max_body_bytes: int,
    ) -> None:
        self._client = client
        self._host_whitelist = frozenset(host_whitelist)
        self._allowed_ports = frozenset(allowed_ports)
        # a1 校验 base（host 必须显式注入，无内建默认）。
        self._base = validate_base_target(base_url, self._host_whitelist, self._allowed_ports)
        # 签名 fail-closed：a2 离线**仅显式 OFF**；ON / UNKNOWN / NOT_GIVEN 一律拒。
        signature = build_signature_policy(signature_state, has_signer_capability)
        if signature.state is not SignatureState.OFF:
            _emit(DiagnosticCode.SIGNATURE_NOT_OFF)
            raise WpsHttpPolicyError("a2 离线仅允许显式 OFF 签名；ON/UNKNOWN/NOT_GIVEN 拒")
        self._signature = signature
        # timeout 逐字段复核（防直接构造 TimeoutPolicy 绕过 factory）。
        self._timeout = build_timeout_policy(
            timeout.connect, timeout.read, timeout.write, timeout.pool
        )
        # redirect 恒不跟随（防 Bearer 被重定向带到第三方主机）。
        self._redirect = build_redirect_policy(False)
        self._limits = query_limits
        self._max_body_bytes = _require_positive_int(max_body_bytes, "max_body_bytes")

    # ------------------------------------------------------------------ send
    def send(self, request: EtRequest) -> EtResponse:
        headers_snapshot = _snapshot_request_headers(request.headers)
        query_snapshot = dict(request.query)
        assert_s1_read_request(request.method, request.path)
        body = request.path.split("/")[1:]
        ordered_query = self._build_ordered_query(body, query_snapshot)
        final_url = assert_final_url_safe(
            self._base.raw + request.path,
            host_whitelist=self._host_whitelist,
            allowed_ports=self._allowed_ports,
        )
        follow = would_follow_redirect(self._redirect, 302)
        try:
            raw = self._client.send(
                request.method,
                final_url,
                query=ordered_query,
                headers=headers_snapshot,
                timeout=self._timeout,
                follow_redirects=follow,
            )
        except InjectedTransportError as exc:
            _emit(DiagnosticCode.TRANSPORT_FAULT)
            raise self._to_transport_error(exc) from None
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            # 未知异常：安全收口 possibly_delivered=True，不外泄 str(exc)。
            _emit(DiagnosticCode.TRANSPORT_FAULT)
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=True,
                evidence=str(EvidenceCode.UNKNOWN_EXCEPTION),
            ) from None
        return self._to_et_response(raw)

    # ------------------------------------------------------------------ query
    def _validate_coordinate(self, value: object, name: str, max_index: int) -> int:
        if not isinstance(value, str) or not value or not value.isascii() or not value.isdigit():
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError(f"{name} 须 strict-ASCII 非负十进制，实际 {value!r}")
        if len(value) > 1 and value[0] == "0":
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError(f"{name} 禁前导零：{value!r}")
        if len(value) > self._limits.max_value_len:
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError(f"{name} 值长度超限：{value!r}")
        number = int(value)
        if number > max_index:
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError(f"{name} 坐标超限：{value!r}")
        return number

    def _build_ordered_query(
        self, body: list[str], query_map: Mapping[str, str]
    ) -> tuple[tuple[str, str], ...]:
        if len(body) == 4:  # list_worksheets：无业务 query
            if query_map:
                _emit(DiagnosticCode.QUERY_INVALID)
                raise WpsHttpPolicyError("list_worksheets 不接受 query 参数")
            return ()
        # range_data（body 长度 6）：worksheet_id 严格 integer（无前导零 + 上限）+ 官方四键 query。
        worksheet_id = body[4]
        if not (worksheet_id.isascii() and worksheet_id.isdigit()):
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError(f"worksheet_id 须严格 integer，实际 {worksheet_id!r}")
        if len(worksheet_id) > 1 and worksheet_id[0] == "0":
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError(f"worksheet_id 禁前导零：{worksheet_id!r}")
        if int(worksheet_id) > self._limits.max_worksheet_id:
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError(f"worksheet_id 超注入上限：{worksheet_id!r}")
        if set(query_map) != set(_RANGE_DATA_KEYS):
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError("range_data query 须恰为 row_from/row_to/col_from/col_to 四键")
        row_from = self._validate_coordinate(
            query_map["row_from"], "row_from", self._limits.max_row_index
        )
        row_to = self._validate_coordinate(
            query_map["row_to"], "row_to", self._limits.max_row_index
        )
        col_from = self._validate_coordinate(
            query_map["col_from"], "col_from", self._limits.max_col_index
        )
        col_to = self._validate_coordinate(
            query_map["col_to"], "col_to", self._limits.max_col_index
        )
        if row_from > row_to or col_from > col_to:
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError("须 row_from<=row_to 且 col_from<=col_to")
        if (
            row_to - row_from + 1 > self._limits.max_rows_per_read
            or col_to - col_from + 1 > self._limits.max_cols_per_read
        ):
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError("行/列跨度超限")
        if (row_to - row_from + 1) * (col_to - col_from + 1) > self._limits.max_cells_per_read:
            _emit(DiagnosticCode.QUERY_INVALID)
            raise WpsHttpPolicyError("项数超限")
        return tuple(sorted(query_map.items()))

    # ------------------------------------------------------------------ errors
    def _to_transport_error(self, exc: InjectedTransportError) -> WpsTransportError:
        if isinstance(exc, InjectedTimeout):
            code = TransportCode.TIMEOUT
        elif isinstance(exc, InjectedConnectionError):
            code = TransportCode.CONNECTION_REFUSED
        else:
            code = TransportCode.SERVER_ERROR
        # evidence 消费前复核：字段可能被事后改写 ⇒ 非 EvidenceCode 用安全兜底，绝不外泄改写值。
        evidence = (
            exc.evidence_code
            if isinstance(exc.evidence_code, EvidenceCode)
            else EvidenceCode.UNKNOWN_EXCEPTION
        )
        return WpsTransportError(
            code, possibly_delivered=exc.possibly_delivered, evidence=str(evidence)
        )

    # ------------------------------------------------------------------ response
    def _to_et_response(self, raw: RawHttpResponse) -> EtResponse:
        status = raw.status_code
        if isinstance(status, bool) or not isinstance(status, int):
            _emit(DiagnosticCode.STATUS_CODE_INVALID)
            raise WpsHttpPolicyError(
                f"响应 status_code 须为 int（禁 bool），实际 {type(status).__name__}"
            )
        response_headers = self._snapshot_response_headers(raw.headers)
        json_body = self._parse_json_object(raw.body)
        return EtResponse(status_code=status, headers=response_headers, json_body=json_body)

    def _snapshot_response_headers(self, headers: Mapping[str, str]) -> Mapping[str, str]:
        if not isinstance(headers, Mapping):
            _emit(DiagnosticCode.RESPONSE_HEADER_TYPE_INVALID)
            raise WpsHttpPolicyError("响应 headers 须为 Mapping")
        snap: dict[str, str] = {}
        for key, value in headers.items():
            if not isinstance(key, str) or not isinstance(value, str):
                _emit(DiagnosticCode.RESPONSE_HEADER_TYPE_INVALID)
                raise WpsHttpPolicyError("响应 header 键值须为 str")
            snap[key] = value
        return MappingProxyType(dict(snap))

    def _parse_json_object(self, body: bytes) -> object | None:
        if len(body) > self._max_body_bytes:
            _emit(DiagnosticCode.BODY_TOO_LARGE)
            return None
        try:
            text = body.decode("utf-8")  # 严 UTF8
        except UnicodeDecodeError:
            _emit(DiagnosticCode.BODY_UTF8_ERROR)
            return None
        try:
            result = json.loads(
                text, parse_constant=_reject_constant, object_pairs_hook=_reject_dup_keys
            )
        except _NanInf:
            _emit(DiagnosticCode.BODY_NAN_OR_INF)
            return None
        except _DupKey:
            _emit(DiagnosticCode.BODY_DUPLICATE_KEY)
            return None
        except ValueError:
            _emit(DiagnosticCode.BODY_NOT_JSON_OBJECT)
            return None
        if not isinstance(result, dict):
            _emit(DiagnosticCode.BODY_NOT_JSON_OBJECT)
            return None
        return result
