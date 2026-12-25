"""C1a HTTP 工厂：仅离线 HTTP 组合，零配置解冻。

仅组合既有冻结 HttpxBindingClient + HttpTransport，不修改任何既有文件。
调用方注入 httpx2.Client（MockTransport）；工厂不创建、不 close（失败也不 close）。
"""

from __future__ import annotations

import httpx2

from src.adapters.wps.errors import ErrorCode, WpsUsageError
from src.adapters.wps.et_http_client import HttpxBindingClient
from src.adapters.wps.et_http_policy import TimeoutPolicy
from src.adapters.wps.et_http_transport import HttpTransport, QueryLimits


def build_wps_http_factory(
    *,
    wps_mode: str,
    client: httpx2.Client,
    base_url: str,
    host_whitelist: frozenset[str],
    allowed_ports: frozenset[int],
    timeout: TimeoutPolicy,
    query_limits: QueryLimits,
    max_body_bytes: int,
    signature_state: object,
    has_signer_capability: object,
) -> HttpTransport:
    """构建离线 HttpTransport。

    - `wps_mode == "mock"` 且 base_url 合法 → 装配返回
    - `wps_mode == "live"` → 直接拒绝（send0，不装配真实 client）
    - 其他 → 拒绝
    - 禁止 mock 回退 C0；调用方拥有 client，工厂不创建不 close
    """
    if wps_mode == "live":
        raise WpsUsageError(ErrorCode.USAGE_ERROR, "C1a 离线工厂不接受 live 模式")
    if wps_mode != "mock":
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"未知 wps_mode: {wps_mode!r}")
    binding = HttpxBindingClient(client=client, max_body_bytes=max_body_bytes)
    return HttpTransport(
        binding,
        base_url=base_url,
        host_whitelist=host_whitelist,
        allowed_ports=allowed_ports,
        signature_state=signature_state,
        has_signer_capability=has_signer_capability,
        timeout=timeout,
        query_limits=query_limits,
        max_body_bytes=max_body_bytes,
    )
