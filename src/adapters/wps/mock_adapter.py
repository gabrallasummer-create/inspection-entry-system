"""M5-a 阶段 2：**可持久化**的 mock 目标、调用记录与故障注入（范围 §11.1 #9）。

为什么状态必须落在文件里
------------------------
§11.6 写死：**只用进程内 dict 或 `:memory:` 数据库，不能算"重启恢复"通过。**
本单元要验的是"进程死了以后，另一个进程接手，外部写调用数与目标行数**没有增加**" ——
这两件事**必须**能被第二个进程读到，所以：

* 目标表的行、每次外部调用的记录、写调用计数，全部落在一个 **JSON 状态文件**里；
* 每次调用先 `_load()` 再操作再 `_flush()`；**崩溃类故障在 `os._exit` 之前就已落盘**；
* 第二个进程用**同一个路径**构造 `MockSheetAdapter` 即可读到同一份事实。

不做的事（逐条写清，避免被当成真实能力）
----------------------------------------
* **不发任何真实请求**；没有 HTTP 客户端（§13 D7：依赖归 M5-b）；
* 目标列结构与字段映射**不内置**（§13 D8）：列清单、模拟键列、批号/包号列名
  **全部由夹具显式注入**；
* **不提供** `overwrite` / `clear` / `delete_rows`（§3.2 第 1 条）：
  追加与"按稳定行键更新"之外没有第三条写路径；
* 能力矩阵标 ⚠️ 的格子**不给肯定响应**：`et` / `airsheet` 的 `append_rows` /
  `update_rows` 一律抛 `WpsCapabilityUnverified`（disposition = `UNRESOLVED`）。

locator 语法（**mock 专用**；真实目标契约未核实，见 §13 D8）
-----------------------------------------------------------
`all`                     —— 全部行；
`rowkey:<row_key>`        —— 按稳定行键取该行（只有该后端有稳定定位能力时才有值）；
`index:<n>`               —— 按**写入当时的落点坐标**取（他人插行后**会失效**）；
`key:<column>:<value>`    —— 按注入的模拟键列做等值匹配（候选检测用）。
不认识的格式一律抛 `USAGE_ERROR`，**不猜**（§4.2）。
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.idempotency import build_payload_digest, build_payload_snapshot
from src.adapters.wps.ports import (
    Capability,
    Cell,
    Worksheet,
    WriteReceipt,
    append_via,
    require_capability,
)

STATE_VERSION = 1

# 崩溃退出码：与 pytest 的任何退出码都不同，便于探针区分"被注入崩溃"与"真失败"。
CRASH_EXIT_CODE = 137

# 只有这个后端有**已核实**的稳定行键（§4.4 表）；`et` / `airsheet` 一律没有。
STABLE_ROW_KEY_SHEET_KINDS = frozenset({"ksheet_v1"})


# 传输层故障码与异常**不在本文件定义**：它们住在 `src/adapters/wps/errors.py`
# （阶段 2 限定解冻追加的 `TransportCode` / `WpsTransportError`）。
# 原先这里有一份 `MockTransportCode` / `MockTransportError`，那会让**生产编排
# 不得不 import 一个 mock 模块**（分层倒挂）；已按方案 B 迁走，本文件只**使用**它们。
# 类型与语义以 `errors.py` 为准，本文件不复制、不重导出（重导出会让"到底以谁为准"
# 再次含糊）。


@dataclass(frozen=True)
class MockTargetConfig:
    """目标形态（**全部显式注入**，不内置任何业务列名，§13 D8）。"""

    platform: str
    sheet_kind: str
    file_id: str
    sheet_id: str
    columns: tuple[str, ...]
    mapping_version: str


@dataclass(frozen=True)
class MockFault:
    """一次性故障注入。命中后自动清空，避免污染后续调用。"""

    kind: str


@dataclass(frozen=True)
class MockCall:
    """调用记录（落盘，跨进程可读）。"""

    seq: int
    method: str
    detail: str


class MockSheetAdapter:
    """`SheetAdapter` 协议的 mock 实现：状态与调用记录**落盘**，跨进程共享。"""

    def __init__(self, config: MockTargetConfig, state_path: Path) -> None:
        self._config = config
        self._state_path = state_path
        self._fault: MockFault | None = None
        if not state_path.exists():
            self._flush(self._empty_state())

    # ------------------------------------------------------------ 故障注入

    def inject(self, fault: MockFault) -> None:
        """注入下一次写调用要触发的故障（进程内有效，**不落盘**）。"""
        self._fault = fault

    def pending_fault(self) -> str | None:
        return None if self._fault is None else self._fault.kind

    # -------------------------------------------------------------- 协议方法

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        self._assert_file(file_id)
        return (Worksheet(sheet_id=self._config.sheet_id, name="目标工作表"),)

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        self._assert_file(file_id)
        self._assert_sheet(sheet_id)
        state = self._load()
        state["read_calls"] = int(state.get("read_calls", 0)) + 1
        self._flush(state)
        cells: list[Cell] = []
        for row in self._select(state, locator):
            values: dict[str, str] = dict(row["values"])
            index = int(row["index"])
            for col_idx, column in enumerate(self._config.columns):
                cells.append(Cell(row=index, col=col_idx, value=values.get(column, "")))
        return tuple(cells)

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """追加行。三条硬规则：能力未核实⇒抛错；崩溃前落盘；故障形态如实分类。"""
        self._assert_file(file_id)
        self._assert_sheet(sheet_id)
        require_capability(self._config.platform, self._config.sheet_kind, Capability.ROW_APPEND)
        via = append_via(self._config.platform, self._config.sheet_kind)

        state = self._load()
        state["write_calls"] = int(state.get("write_calls", 0)) + 1
        self._log(state, "append_rows", f"rows={len(rows)} via={via}")

        fault_kind = None if self._fault is None else self._fault.kind
        self._fault = None

        if fault_kind == "connection_refused":
            # 有明确证据未送达：连接未建立 ⇒ 目标行未变，但"尝试过"已计入写调用。
            self._flush(state)
            raise WpsTransportError(
                TransportCode.CONNECTION_REFUSED,
                possibly_delivered=False,
                evidence="连接在建立阶段被拒，请求体未发出",
            )

        indices: list[int] = []
        next_seq = int(state.get("next_row_seq", 1))
        for raw in rows:
            values = [str(item) for item in raw]
            if len(values) != len(self._config.columns):
                raise WpsUsageError(
                    ErrorCode.USAGE_ERROR,
                    f"行长度 {len(values)} 与注入列数 {len(self._config.columns)} 不符",
                )
            if fault_kind == "verify_mismatch" and values:
                # 服务端写入了与请求不同的值 ⇒ 回读必然不一致 ⇒ VERIFY_FAILED。
                values = [values[0] + "#MUT", *values[1:]]
            # `strict=True`：上面已校验 `len(values) == len(columns)`，
            # 长度不等不该被静默截断 —— 截断就是一种"猜"（§4.2）。
            mapping = dict(zip(self._config.columns, values, strict=True))
            state["rows"].append(
                {
                    "key": self._row_key(next_seq),
                    "index": next_seq - 1,
                    "values": mapping,
                    "moved": False,
                }
            )
            indices.append(next_seq - 1)
            next_seq += 1
        state["next_row_seq"] = next_seq

        if fault_kind == "row_moved":
            # 他人在目标行之前插入一行 ⇒ 写入当时的坐标不再指向它。
            for row in state["rows"]:
                row["moved"] = True

        if fault_kind == "crash":
            # 崩溃前**必须**已经落盘（下面这一行就是证据）。
            self._flush(state)
            os._exit(CRASH_EXIT_CODE)

        if fault_kind in {"timeout", "server_error"}:
            self._flush(state)
            code = TransportCode.TIMEOUT if fault_kind == "timeout" else TransportCode.SERVER_ERROR
            raise WpsTransportError(
                code,
                possibly_delivered=True,
                evidence="请求已送达、响应阶段失败：服务端可能已写入",
            )

        self._flush(state)
        flat = tuple(str(item) for item in rows[0]) if rows else ()
        # 没写任何行时 `flat` 为空 ⇒ 显式给空映射，不用 `strict=True` 去抛
        # （"调用方一行都没写"不是错误形态，不该在这里炸）。
        mapping = dict(zip(self._config.columns, flat, strict=True)) if flat else {}
        return WriteReceipt(
            via=via,
            sheet_id=sheet_id,
            target_locator=f"index:{indices[0]}" if indices else "index:0",
            written_values=flat,
            payload_digest=build_payload_digest(
                build_payload_snapshot(mapping).encode("utf-8"), self._config.mapping_version
            ),
            row_key=self._row_key(int(state["next_row_seq"]) - len(rows)),
        )

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """按**稳定行键**更新。`row_key` 为空或未命中 ⇒ 报错，**不**退化为坐标覆盖。"""
        self._assert_file(file_id)
        self._assert_sheet(sheet_id)
        require_capability(
            self._config.platform, self._config.sheet_kind, Capability.STABLE_ROW_LOCATE
        )
        require_capability(
            self._config.platform, self._config.sheet_kind, Capability.UPDATE_BY_ROW_KEY
        )
        if not row_key:
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR, "row_key 为空：无稳定行键 ⇒ 不得按坐标覆盖（§4.4）"
            )
        state = self._load()
        state["write_calls"] = int(state.get("write_calls", 0)) + 1
        target: dict[str, Any] | None = None
        for row in state["rows"]:
            if row.get("key") == row_key:
                target = row
                break
        if target is None:
            raise WpsUsageError(
                ErrorCode.WORKSHEET_NOT_FOUND,
                f"稳定行键 {row_key!r} 未命中：不得改为按坐标覆盖（§4.4）",
            )
        values = [str(item) for item in rows[0]]
        # `strict=False` 是**现状**的显式化：本方法没有做行长度校验（不像
        # `append_rows` 会抛 `USAGE_ERROR`）。收紧成 `True` 会让"长度不符"从
        # 静默截断变成 `ValueError` —— 那是**行为变更**，应另开一条动，不在这里夹带。
        updated = dict(zip(self._config.columns, values, strict=False))
        target["values"] = updated
        self._log(state, "update_rows", f"row_key={row_key}")
        self._flush(state)
        return WriteReceipt(
            via="update_by_row_key",
            sheet_id=sheet_id,
            target_locator=f"rowkey:{row_key}",
            written_values=tuple(values),
            payload_digest=build_payload_digest(
                build_payload_snapshot(updated).encode("utf-8"),
                self._config.mapping_version,
            ),
            row_key=row_key,
        )

    # ---------------------------------------------------------- 计数与快照

    def write_call_count(self) -> int:
        return int(self._load().get("write_calls", 0))

    def read_call_count(self) -> int:
        return int(self._load().get("read_calls", 0))

    def row_count(self) -> int:
        return len(self._load().get("rows", []))

    def call_log(self) -> tuple[MockCall, ...]:
        return tuple(
            MockCall(seq=int(item["seq"]), method=str(item["method"]), detail=str(item["detail"]))
            for item in self._load().get("calls", [])
        )

    def rows_snapshot(self) -> tuple[dict[str, str], ...]:
        return tuple(dict(row["values"]) for row in self._load().get("rows", []))

    # ---------------------------------------------------------------- 内部

    def _row_key(self, seq: int) -> str | None:
        """稳定行键：**只有** `ksheet_v1` 有（§4.4）；其余后端返回 `None`。"""
        if self._config.sheet_kind not in STABLE_ROW_KEY_SHEET_KINDS:
            return None
        return f"row-{seq}"

    def _select(self, state: dict[str, Any], locator: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = list(state.get("rows", []))
        if locator == "all":
            return rows
        if locator.startswith("rowkey:"):
            wanted = locator.split(":", 1)[1]
            return [row for row in rows if row.get("key") == wanted]
        if locator.startswith("index:"):
            wanted_index = int(locator.split(":", 1)[1])
            # 他人插行 / 排序后坐标不再指向目标行 ⇒ 命不中就是命不中，不猜。
            return [row for row in rows if int(row["index"]) == wanted_index and not row["moved"]]
        if locator.startswith("key:"):
            rest = locator.split(":", 1)[1]
            column, _, value = rest.partition(":")
            if column not in self._config.columns:
                raise WpsUsageError(ErrorCode.USAGE_ERROR, f"未注入的键列：{column}")
            return [row for row in rows if dict(row["values"]).get(column) == value]
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"mock 不认识的 locator：{locator!r}")

    def _assert_file(self, file_id: str) -> None:
        if file_id != self._config.file_id:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, f"file_id 不匹配：{file_id!r}")

    def _assert_sheet(self, sheet_id: str) -> None:
        if sheet_id != self._config.sheet_id:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, f"sheet_id 不匹配：{sheet_id!r}")

    # 落盘状态是 **JSON**，值的静态类型天然是 `Any`。
    # 先前写的是 `dict[str, object]`，结果 `int(state[...])` / `state["rows"].append(...)`
    # 全都要靠 `# type: ignore` 压掉 —— mypy 实测 30 条错，**全部**来自这一处。
    # 用 `Any` 表示"JSON 反序列化出来的东西"是**如实**的，不是偷懒。
    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "rows": [],
            "calls": [],
            "next_row_seq": 1,
            "write_calls": 0,
            "read_calls": 0,
        }

    def _load(self) -> dict[str, Any]:
        return dict(json.loads(self._state_path.read_text(encoding="utf-8")))

    def _flush(self, state: dict[str, Any]) -> None:
        self._state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8"
        )

    def _log(self, state: dict[str, Any], method: str, detail: str) -> None:
        calls: list[dict[str, Any]] = list(state.get("calls", []))
        calls.append({"seq": len(calls) + 1, "method": method, "detail": detail})
        state["calls"] = calls
