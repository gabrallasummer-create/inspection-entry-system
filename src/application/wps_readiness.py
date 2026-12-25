"""应用层只读预检入口（mock）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

import httpx2

from src.adapters.wps.errors import (
    WpsIdentityError,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.et_http_policy import SignatureState, TimeoutPolicy, WpsHttpPolicyError
from src.adapters.wps.et_http_transport import QueryLimits
from src.adapters.wps.et_sheet_adapter import (
    EtRangeLimits,
    EtTargets,
)
from src.adapters.wps.http_factory import build_wps_http_factory
from src.adapters.wps.offline_factory import build_wps_offline_factory
from src.adapters.wps.ratelimit import TokenBucket


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    skipped: bool
    detail: str


@dataclass(frozen=True)
class ReadinessReport:
    ok: bool
    checks: tuple[CheckResult, CheckResult]
    error_code: str
    orig_code: str
    close_failed: bool


def _map_error(e: WpsSyncError) -> tuple[str, str]:
    code_val = e.code.value if hasattr(e, "code") else "UNKNOWN"
    if isinstance(e, WpsUsageError):
        return "E_USAGE", code_val
    if isinstance(e, WpsIdentityError):
        return "E_TARGET", code_val
    if isinstance(e, WpsTransportError):
        return "E_READ", code_val
    return "E_READ", code_val


def _do_close(client: httpx2.Client | None) -> bool:
    if client is None:
        return False
    try:
        client.close()
        return False
    except Exception:
        return True


def check_readiness(
    *,
    handler: Callable[[httpx2.Request], httpx2.Response],
    targets: EtTargets,
    range_limits: EtRangeLimits,
    limiter: TokenBucket,
    base_url: str,
    host_whitelist: frozenset[str],
    allowed_ports: frozenset[int],
    timeout: TimeoutPolicy,
    query_limits: QueryLimits,
    max_body_bytes: int,
    file_id: str,
    sheet_id: str,
    locator: str,
) -> ReadinessReport:
    """只读预检：自建MockTransport，冻结工厂装配，两读取。"""
    checks: list[CheckResult] = [
        CheckResult("list", False, True, "not executed"),
        CheckResult("range", False, True, "not executed"),
    ]
    if not isinstance(locator, str) or not locator.startswith("range:"):
        return ReadinessReport(
            False,
            cast(tuple[CheckResult, CheckResult], tuple(checks)),
            "E_USAGE",
            "USAGE_ERROR",
            False,
        )
    # 解析并校验范围超限
    try:
        parts = locator[6:].split(":")
        r1, c1, r2, c2 = (int(x) for x in parts)
        if not (1 <= r1 <= r2 <= 1000 and 1 <= c1 <= c2 <= 100):
            raise ValueError("overlimit")
        # 跨度校验
        if (r2 - r1 + 1) > 100 or (c2 - c1 + 1) > 26:
            raise ValueError("span overlimit")
        if (r2 - r1 + 1) * (c2 - c1 + 1) > 2600:
            raise ValueError("cells overlimit")
    except (ValueError, IndexError):
        return ReadinessReport(
            False,
            cast(tuple[CheckResult, CheckResult], tuple(checks)),
            "E_USAGE",
            "USAGE_ERROR",
            False,
        )

    try:
        client = httpx2.Client(transport=httpx2.MockTransport(handler))
    except Exception:
        return ReadinessReport(
            False,
            cast(tuple[CheckResult, CheckResult], tuple(checks)),
            "E_READ",
            "CLIENT_CREATE_FAILED",
            False,
        )

    # 主流程
    result: ReadinessReport | None = None
    try:
        transport = build_wps_http_factory(
            wps_mode="mock",
            client=client,
            base_url=base_url,
            host_whitelist=host_whitelist,
            allowed_ports=allowed_ports,
            timeout=timeout,
            query_limits=query_limits,
            max_body_bytes=max_body_bytes,
            signature_state=SignatureState.OFF,
            has_signer_capability=False,
        )
        adapter = build_wps_offline_factory(
            wps_mode="mock",
            targets=targets,
            mock_transport=transport,
            range_limits=range_limits,
            limiter=limiter,
        )
        try:
            sheets = adapter.list_worksheets(file_id)
        except WpsSyncError as e:
            ec, oc = _map_error(e)
            checks[0] = CheckResult("list", False, False, "read failed")
            result = ReadinessReport(
                False, cast(tuple[CheckResult, CheckResult], tuple(checks)), ec, oc, False
            )
        except Exception:
            checks[0] = CheckResult("list", False, False, "read failed")
            result = ReadinessReport(
                False,
                cast(tuple[CheckResult, CheckResult], tuple(checks)),
                "E_UNKNOWN",
                "UNKNOWN",
                False,
            )

        if result is None:
            checks[0] = CheckResult("list", True, False, "ok")
            ids = [s.sheet_id for s in sheets]
            if sheet_id not in ids:
                result = ReadinessReport(
                    False,
                    cast(tuple[CheckResult, CheckResult], tuple(checks)),
                    "E_TARGET",
                    "WORKSHEET_NOT_FOUND",
                    False,
                )
            else:
                try:
                    _cells = adapter.find_rows(file_id, sheet_id, locator)
                except WpsSyncError as e:
                    ec, oc = _map_error(e)
                    checks[1] = CheckResult("range", False, False, "read failed")
                    result = ReadinessReport(
                        False, cast(tuple[CheckResult, CheckResult], tuple(checks)), ec, oc, False
                    )
                except Exception:
                    checks[1] = CheckResult("range", False, False, "read failed")
                    result = ReadinessReport(
                        False,
                        cast(tuple[CheckResult, CheckResult], tuple(checks)),
                        "E_UNKNOWN",
                        "UNKNOWN",
                        False,
                    )
                else:
                    checks[1] = CheckResult("range", True, False, "ok")
                    result = ReadinessReport(
                        True, cast(tuple[CheckResult, CheckResult], tuple(checks)), "", "", False
                    )
    except WpsHttpPolicyError:
        result = ReadinessReport(
            False,
            cast("tuple[CheckResult, CheckResult]", tuple(checks)),
            "E_POLICY",
            "HTTP_POLICY_ERROR",
            False,
        )
    except WpsSyncError as e:
        ec, oc = _map_error(e)
        result = ReadinessReport(
            False, cast(tuple[CheckResult, CheckResult], tuple(checks)), ec, oc, False
        )
    except Exception:
        result = ReadinessReport(
            False,
            cast(tuple[CheckResult, CheckResult], tuple(checks)),
            "E_UNKNOWN",
            "UNKNOWN",
            False,
        )

    # 关闭
    cf = _do_close(client)
    if cf:
        # close失败：原成功变失败，原失败保留主码
        if result.ok:
            return ReadinessReport(False, result.checks, "E_READ", "CLOSE_FAILED", True)
        return ReadinessReport(result.ok, result.checks, result.error_code, result.orig_code, True)
    return result
