"""Explicit offline selector for the registered sheet backends."""

from __future__ import annotations

from typing import Literal

import httpx2

from src.adapters.wps.errors import ErrorCode, WpsUsageError
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtTargets
from src.adapters.wps.et_transport import Transport
from src.adapters.wps.ksheet_adapter import KSheetAdapter, KSheetTargets
from src.adapters.wps.offline_factory import build_wps_offline_factory
from src.adapters.wps.ports import SheetAdapter
from src.adapters.wps.ratelimit import TokenBucket


def build_offline_sheet_adapter(
    *,
    backend: Literal["et", "ksheet"],
    wps_mode: str,
    targets: EtTargets | KSheetTargets,
    limiter: TokenBucket,
    mock_transport: Transport | None = None,
    range_limits: EtRangeLimits | None = None,
    client: httpx2.Client | None = None,
    base_url: str = "",
    headers: dict[str, str] | None = None,
    host_whitelist: frozenset[str] = frozenset({"developer.kdocs.cn"}),
    max_rows_per_call: int = 200,
) -> SheetAdapter:
    """Build an injected mock-only adapter; live mode is always rejected."""
    if wps_mode == "live":
        raise WpsUsageError(ErrorCode.USAGE_ERROR, "offline selector refuses live mode")
    if wps_mode != "mock":
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"unknown wps_mode: {wps_mode!r}")
    if backend == "et":
        if not isinstance(targets, EtTargets) or mock_transport is None or range_limits is None:
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR,
                "et backend requires EtTargets, mock_transport and range_limits",
            )
        return build_wps_offline_factory(
            wps_mode=wps_mode,
            targets=targets,
            mock_transport=mock_transport,
            range_limits=range_limits,
            limiter=limiter,
        )
    if backend == "ksheet":
        if not isinstance(targets, KSheetTargets) or client is None:
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR, "ksheet backend requires KSheetTargets and client"
            )
        return KSheetAdapter(
            targets=targets,
            client=client,
            base_url=base_url,
            limiter=limiter,
            headers={} if headers is None else headers,
            host_whitelist=host_whitelist,
            max_rows_per_call=max_rows_per_call,
        )
    raise WpsUsageError(ErrorCode.USAGE_ERROR, f"unknown sheet backend: {backend!r}")
