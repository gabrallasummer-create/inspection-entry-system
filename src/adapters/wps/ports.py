"""M5-a 适配层端口与值对象（范围 §3、§4、§5.2、§9）。

三条写死的边界（改这里等于改契约）：

1. **协议方法集就是这四个**（§3.2 第 1 条）：`list_worksheets` / `find_rows` /
   `append_rows` / `update_rows`。**不提供** `overwrite` / `clear` / `delete_rows`
   —— 写入边界见 §6，适配层不得出现"清空后重写"的路径。
2. **`via` 必须落进 `WriteReceipt`**（§3.2 第 2 条）：`et` 无原生 append，
   走 `range_write`；`airsheet` / `ksheet_v1` 有原生 append，走 `native_append`。
   **不得**把两者混写为"都没有原生追加"——调用方据此判断回执可信度。
3. **能力 ≠ 稳定性**（§3.2 第 3 条）：能追加**不等于**能按稳定行键更新。
   能力矩阵标 ⚠️ 的格子，本单元的 mock **不得**给出肯定响应。

**本单元不发任何真实请求**：所有方法在 M5-a 只由测试双件 / 生产 mock 实现。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from src.adapters.wps.errors import ErrorCode, WpsCapabilityUnverified, WpsUsageError

Platform = Literal["wps365", "kdocs"]
SheetKind = Literal["et", "airsheet", "dbsheet", "ksheet_v1"]

# 追加路径（§3.2 第 2 条）。
VIA_RANGE_WRITE = "range_write"
VIA_NATIVE_APPEND = "native_append"


class SyncStatus(StrEnum):
    """认领状态机（§5.2）与失败报告状态（§9）共用的取值集合。

    `SENT` 的准确含义（X3 定稿）：**发送前标记已提交**，外部调用**可能尚未发出，
    也可能已生效**。它**不等于**"肯定已发出"，也不等于"肯定没发出"。
    """

    NOT_SENT = "NOT_SENT"
    CLAIMED = "CLAIMED"
    SENT = "SENT"
    SENT_RESULT_UNKNOWN = "SENT_RESULT_UNKNOWN"
    CONFIRMED_WRITTEN = "CONFIRMED_WRITTEN"
    VERIFY_FAILED = "VERIFY_FAILED"
    UNRESOLVED = "UNRESOLVED"
    PAYLOAD_CONFLICT = "PAYLOAD_CONFLICT"
    CONFLICTED_IN_FLIGHT = "CONFLICTED_IN_FLIGHT"
    STALE_CLAIM_TOKEN = "STALE_CLAIM_TOKEN"
    REPLAY_REFUSED = "REPLAY_REFUSED"
    BLOCKED_DUPLICATE_CANDIDATE = "BLOCKED_DUPLICATE_CANDIDATE"
    BLOCKED_CANDIDATE_CHECK_UNAVAILABLE = "BLOCKED_CANDIDATE_CHECK_UNAVAILABLE"
    BLOCKED_NOT_CONFIRMED = "BLOCKED_NOT_CONFIRMED"


class Capability(StrEnum):
    """能力矩阵的行（§3.1）。**追加**与**按稳定行键定位并更新**是两件事，分列。"""

    ROW_APPEND = "row_append"
    STABLE_ROW_LOCATE = "stable_row_locate"
    UPDATE_BY_ROW_KEY = "update_by_row_key"
    # 「外部条件写／幂等写」：三格全未核实 ⇒ §5.7 不得选"依赖外部幂等"方案。
    EXTERNAL_CONDITIONAL_WRITE = "external_conditional_write"


class CapabilityState(StrEnum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Worksheet:
    sheet_id: str
    name: str


@dataclass(frozen=True)
class Cell:
    row: int
    col: int
    value: str
    formula: str | None = None
    display: str | None = None


@dataclass(frozen=True)
class WriteReceipt:
    """写入回执。`via` 是必填项：调用方据此判断"这次是怎么写进去的"。"""

    via: str
    sheet_id: str
    target_locator: str
    written_values: tuple[str, ...]
    payload_digest: str
    row_key: str | None = None


@runtime_checkable
class SheetAdapter(Protocol):
    """只声明两套后端都真能做的方法；做不到的进能力矩阵，不进协议（§3）。"""

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        """列出工作表；同时也是"该 file_id 对本 token 可读"的回读校验（§4.2）。"""

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        """按矩形选区读取。"""

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """追加行。回执的 `via` 必须如实标注走了哪条路径（§3.2 第 2 条）。"""

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """按**该后端可核实的稳定行键**更新指定行；没有稳定行键 ⇒ 不得调用。"""


@runtime_checkable
class LinkMetaResolver(Protocol):
    """分享链接 → 文件 id 的解析口（§4.2）。

    它**不是** `SheetAdapter` 的方法：`/v7/links/{link_id}/meta` 不在 §3.2 的
    协议方法集里，单独成口，避免为"顺手好用"污染 `SheetAdapter`。
    """

    def resolve_link(self, link_id: str) -> LinkMeta:
        """返回 meta；**取 `data.file_id`，绝不可取 `data.link_id`**（§4.2）。"""


@dataclass(frozen=True)
class LinkMeta:
    """`/v7/links/{link_id}/meta` 的 `data` 里与本单元相关的三个字段。"""

    file_id: str
    link_id: str
    drive_id: str


def protocol_method_names(protocol: type) -> frozenset[str]:
    """协议体里声明的方法名集合（供 C1-1 做静态断言）。"""
    return frozenset(
        name
        for name in vars(protocol)
        if not name.startswith("_") and callable(getattr(protocol, name, None))
    )


# 能力矩阵（§3.1）。**逐格标注核实状态**，未核实的格子一律 UNVERIFIED。
CAPABILITY_MATRIX: dict[tuple[str, str], dict[Capability, CapabilityState]] = {
    ("wps365", "et"): {
        Capability.ROW_APPEND: CapabilityState.UNSUPPORTED,
        Capability.STABLE_ROW_LOCATE: CapabilityState.UNSUPPORTED,
        Capability.UPDATE_BY_ROW_KEY: CapabilityState.UNSUPPORTED,
        Capability.EXTERNAL_CONDITIONAL_WRITE: CapabilityState.UNVERIFIED,
    },
    ("wps365", "airsheet"): {
        Capability.ROW_APPEND: CapabilityState.SUPPORTED,
        Capability.STABLE_ROW_LOCATE: CapabilityState.UNVERIFIED,
        Capability.UPDATE_BY_ROW_KEY: CapabilityState.UNVERIFIED,
        Capability.EXTERNAL_CONDITIONAL_WRITE: CapabilityState.UNVERIFIED,
    },
    ("kdocs", "ksheet_v1"): {
        Capability.ROW_APPEND: CapabilityState.SUPPORTED,
        Capability.STABLE_ROW_LOCATE: CapabilityState.SUPPORTED,
        Capability.UPDATE_BY_ROW_KEY: CapabilityState.SUPPORTED,
        Capability.EXTERNAL_CONDITIONAL_WRITE: CapabilityState.UNVERIFIED,
    },
}


def capability_state(platform: str, sheet_kind: str, capability: Capability) -> CapabilityState:
    matrix = CAPABILITY_MATRIX.get((platform, sheet_kind))
    if matrix is None:
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"未登记的表类型组合：{platform}/{sheet_kind}")
    state = matrix.get(capability)
    if state is None:  # pragma: no cover — 矩阵对每行都填满了四项
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"未登记的能力：{capability}")
    return state


def require_capability(platform: str, sheet_kind: str, capability: Capability) -> None:
    """能力未 `SUPPORTED` 一律抛错（§3.2 第 3 条：不得给出肯定响应）。"""
    state = capability_state(platform, sheet_kind, capability)
    if state is CapabilityState.SUPPORTED:
        return
    raise WpsCapabilityUnverified(
        ErrorCode.CAPABILITY_UNVERIFIED,
        f"{platform}/{sheet_kind} 的 {capability.value} 状态为 {state.value}",
        disposition=SyncStatus.UNRESOLVED,
    )


def append_via(platform: str, sheet_kind: str) -> str:
    """该后端走哪条追加路径（§3.2 第 2 条）。未核实的组合不得凭空给答案。"""
    if (platform, sheet_kind) == ("wps365", "et"):
        return VIA_RANGE_WRITE
    if (platform, sheet_kind) in {("wps365", "airsheet"), ("kdocs", "ksheet_v1")}:
        return VIA_NATIVE_APPEND
    raise WpsCapabilityUnverified(
        ErrorCode.CAPABILITY_UNVERIFIED,
        f"{platform}/{sheet_kind} 的追加路径未核实",
        disposition=SyncStatus.UNRESOLVED,
    )
