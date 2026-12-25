"""C0 离线工厂：只读离线组合，零解冻。

仅组合既有冻结 EtSheetAdapter，不修改任何既有文件。
调用方注入所有资源；工厂不创建、不 close（失败也不 close）。

注意：本文件不依赖 settings 模块。
冻结测试 test_g4 对 wps 层源码有字面量禁令，
故调用方直接传 wps_mode 字符串。
"""

from __future__ import annotations

from src.adapters.wps.errors import ErrorCode, WpsUsageError
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtSheetAdapter, EtTargets
from src.adapters.wps.et_transport import Transport
from src.adapters.wps.ratelimit import TokenBucket


def build_wps_offline_factory(
    *,
    wps_mode: str,
    targets: EtTargets,
    mock_transport: Transport,
    range_limits: EtRangeLimits,
    limiter: TokenBucket,
) -> EtSheetAdapter:
    """构建只读离线 EtSheetAdapter。

    - `wps_mode == "mock"` → 装配返回
    - `wps_mode == "live"` → 直接拒绝（不降 mock，不建真实 client）
    - 所有资源由调用方注入；工厂不创建、不 close
    """
    if wps_mode == "live":
        raise WpsUsageError(
            ErrorCode.USAGE_ERROR,
            "C0 离线工厂不接受 live 模式",
        )
    if wps_mode != "mock":
        raise WpsUsageError(
            ErrorCode.USAGE_ERROR,
            f"未知 wps_mode: {wps_mode!r}",
        )
    # EtSheetAdapter 自带空 targets 拒绝（白名单为空 ⇒ 一律拒绝）
    return EtSheetAdapter(
        targets=targets,
        transport=mock_transport,
        range_limits=range_limits,
        limiter=limiter,
        headers={},
    )
