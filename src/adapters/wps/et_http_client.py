"""真实库绑定段A · httpx2 注入 client（dev-only httpx2 + 显式 MockTransport；无网络）。

本件把 a2 `InjectedHttpClient` 协议绑定到**已安装 dev-only httpx2**：真实 `httpx2.Client`
仅带**显式 MockTransport**（不建网络连接、不用默认网络 Transport）。段A离线限定：**不提升依赖、
不从 mock 组合根导入/装配本模块、不宣称生产可用性**（生产可用性属段 B/D，另授权）。

权威编辑条款（《真实库绑定A-离线限定实施单》+《段A独立初核-Hook旁路返修单》）落地：
  1. 流式限长：`Client.send(..., stream=True)` 逐块累计 decoded bytes，超显式 `max_body_bytes`
     立即停止 + 安全异常；`finally` 关**本次 response**（不关 client）。
  2. timeout 走 `Request.extensions["timeout"]`（httpx2.Timeout 四项），核实际四项；
     不用不存在的 `send(timeout=...)`。
  3. 防默认污染：独立 `httpx2.Request`（非 build_request 默认 merge）+ `auth=None` 禁默认 auth；
     发送前核快照。
  4. 禁跳转按实际 send 参数 `follow_redirects=False`；不自动重试。
  5. 所有实际 send 异常**保守 possibly_delivered=True**（不依异常名判 False）；固定 EvidenceCode；
     不 `str(exc)`（`raise ... from None`）；KeyboardInterrupt/SystemExit 放过但归还 response。
  6. OFF-only 由上层 a2 校验；Bearer 哨兵仅内存；
     绑定公开异常/diag/calls 脱敏，不 str(rawrequest)。
  7. Hook 旁路防护（Codex 初核）：request hook 可改写 url/headers 旁路策略 ⇒
     **构造与每次 send 之前拒绝非空 request/response event hooks**（含构造后外部追加）；
     拒绝在任何 Mock handler 调用前（计数 0），无 hook 合法路径恰好 1 次。
  8. Mock-only：所用 transport 与全部 mounts 必须为**显式 MockTransport**
     （构造 + 每次 send 前复核）；默认网络 Client / 自定义非网络 transport / 非 Mock mounts
     一律拒绝（fail-closed，不发送、不触达 transport）。禁 `allow_network` 开关。
  9. close 失败安全收口：finally 的 `response.close()` 抛原始异常时——
     无在途异常 ⇒ `InjectedTransportError(True, 固定码)`（`from None` 不泄漏原文）；
     有在途异常（超限/读中错误）⇒ 不覆盖原异常；close 自身抛 KI/SE 按原语义放行。

TOCTOU 边界（如实声明）：`httpx2.Client` 配置可变，本绑定以「构造 + 每次 send 前」双复核
覆盖**顺序性**外部修改；**并发**外部配置修改不在本绑定安全证明内
（生产客户端所有权隔离属未来专单）。
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence

import httpx2

from src.adapters.wps.et_http_policy import TimeoutPolicy
from src.adapters.wps.et_http_transport import (
    EvidenceCode,
    InjectedTransportError,
    RawHttpResponse,
)

__all__ = ("HttpxBindingClient",)


def _require_positive_int(value: object, label: str) -> int:
    """严格正整数：禁 bool（int 子类）/ 非 int（NaN·Inf·float）/ 零 / 负。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须为正整数（禁 bool/NaN/负/零），实际 {value!r}")
    return value


def _require_no_hooks(client: httpx2.Client) -> None:
    """拒绝非空 request/response event hooks（可改写请求 url/headers 或响应事实）。

    缺失/类型异常 ⇒ 拒绝（fail-closed：无法核验为空即不放行）。
    """
    hooks = getattr(client, "event_hooks", None)
    if not isinstance(hooks, Mapping):
        raise ValueError("client.event_hooks 缺失或类型异常（无法核验为空 ⇒ 拒绝）")
    for name in ("request", "response"):
        if hooks.get(name):
            raise ValueError(f"client.event_hooks[{name!r}] 必须为空（非空 hooks 可改写请求/响应）")


def _require_mock_transport(client: httpx2.Client) -> None:
    """段A仅显式 MockTransport：所用 transport 与全部 mounts 必须为 MockTransport。

    经 httpx2 私有属性 `_transport`/`_mounts` 核验（dev-only httpx2 2.13.1，uv.lock 冻结）：
    属性缺失/改名/非 Mock ⇒ 拒绝（fail-closed）。只认显式 MockTransport——
    默认网络 transport 与自定义非网络 transport 均拒（不靠「已知网络类」黑名单）。
    """
    transport = getattr(client, "_transport", None)
    if not isinstance(transport, httpx2.MockTransport):
        raise ValueError("client transport 必须是 httpx2.MockTransport（段A仅显式 MockTransport）")
    mounts = getattr(client, "_mounts", None)
    if not isinstance(mounts, Mapping):
        raise ValueError("client._mounts 缺失或类型异常（无法核验 mounts ⇒ 拒绝）")
    for mounted in mounts.values():
        if not isinstance(mounted, httpx2.MockTransport):
            raise ValueError("client mounts 含非 MockTransport（禁网络路径）")


class HttpxBindingClient:
    """a2 `InjectedHttpClient` 的 httpx2 绑定：显式 MockTransport、无 hooks、流式限长、保守异常。"""

    def __init__(self, *, client: httpx2.Client, max_body_bytes: int) -> None:
        self._client = client
        self._max_body_bytes = _require_positive_int(max_body_bytes, "max_body_bytes")
        # 构造时核验：非空 hooks / 非 Mock transport·mounts 一律拒绝（未发送）。
        _require_no_hooks(client)
        _require_mock_transport(client)

    def send(
        self,
        method: str,
        url: str,
        *,
        query: Sequence[tuple[str, str]],
        headers: Mapping[str, str],
        timeout: TimeoutPolicy,
        follow_redirects: bool,
    ) -> RawHttpResponse:
        if follow_redirects is not False:
            # 绑定只发恒不跟随；未发送 ⇒ possibly_delivered=False + 证据码。
            raise InjectedTransportError(
                possibly_delivered=False, evidence_code=EvidenceCode.TRANSPORT
            )
        # Client 配置可变：每次 send 前复核 hooks/transport
        # （顺序性外部修改；并发边界见模块 docstring）。
        try:
            _require_no_hooks(self._client)
            _require_mock_transport(self._client)
        except ValueError:
            # 发送前拒绝 ⇒ 未发送 ⇒ False + 固定码；不泄校验原文（from None）。
            raise InjectedTransportError(
                possibly_delivered=False, evidence_code=EvidenceCode.TRANSPORT
            ) from None
        # 独立 Request（非 build_request 默认 merge）：精确 method/url/query/headers。
        request = httpx2.Request(method, url, params=list(query), headers=dict(headers))
        # timeout 走 Request.extensions 四项（核实际），不用不存在的 send(timeout=...)。
        request.extensions["timeout"] = httpx2.Timeout(
            connect=timeout.connect, read=timeout.read, write=timeout.write, pool=timeout.pool
        )
        response: httpx2.Response | None = None
        try:
            response = self._client.send(request, stream=True, auth=None, follow_redirects=False)
            body = self._read_limited(response)
            return RawHttpResponse(
                status_code=response.status_code,
                headers={str(k): str(v) for k, v in response.headers.items()},
                body=body,
            )
        except (KeyboardInterrupt, SystemExit):
            raise
        except InjectedTransportError:
            raise  # 流式超限：已是安全异常
        except Exception as exc:
            # 实际 send 异常一律保守 possibly_delivered=True；固定 EvidenceCode；不 str(exc)。
            raise self._to_injected(exc) from None
        finally:
            if response is not None:
                self._close_response(response)

    def _close_response(self, response: httpx2.Response) -> None:
        """关本次 response（不关 client）；close 失败安全收口。

        - 无在途异常（成功路径）：close 失败 ⇒ InjectedTransportError(True, 固定码)，
          `from None` 不泄漏原始异常原文。
        - 有在途异常（超限/读中错误/KI/SE）：close 失败被吞，不覆盖原异常语义。
        - close 自身抛 KI/SE：按 KI/SE 语义放行（不转安全异常、不吞）。

        在途异常必须在**进入本方法的 except 之前**捕获：except 内 `sys.exc_info()`
        只反映正被处理的 close 异常（会遮蔽外层在途异常），不能用于判定。
        """
        in_flight = sys.exc_info()[0]  # close 前的在途异常（finally 传播态；成功路径为 None）
        try:
            response.close()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            if in_flight is None:
                raise InjectedTransportError(
                    possibly_delivered=True, evidence_code=EvidenceCode.TRANSPORT
                ) from None
            # 有在途异常：close 失败被吞，不覆盖原异常语义（不泄漏原文、不改 possibly_delivered）。

    def _read_limited(self, response: httpx2.Response) -> bytes:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > self._max_body_bytes:
                raise InjectedTransportError(
                    possibly_delivered=True, evidence_code=EvidenceCode.TRANSPORT
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _to_injected(self, exc: Exception) -> InjectedTransportError:
        # 按库异常类型映射固定 EvidenceCode；一律保守 possibly_delivered=True（不依名判 False）。
        if isinstance(exc, httpx2.TimeoutException):
            code = EvidenceCode.TIMEOUT
        elif isinstance(exc, httpx2.NetworkError):
            code = EvidenceCode.CONNECTION_REFUSED
        elif isinstance(exc, httpx2.ProtocolError):
            code = EvidenceCode.PROTOCOL
        else:
            code = EvidenceCode.TRANSPORT
        return InjectedTransportError(possibly_delivered=True, evidence_code=code)
