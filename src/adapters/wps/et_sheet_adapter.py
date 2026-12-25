"""M5-b-1 · S1：WPS365 普通表格（et）的**离线只读**适配器。

**它是什么**：`ports.SheetAdapter` 的一个**并列新增**实现，只读两法
（`list_worksheets` / `find_rows`）按 R2 §7bis / §7ter 走完整契约；写两法
**在传输前**拒绝。**它不替换**冻结的 `mock_adapter.py`（UF-6），也**不接**
写编排 `wps_sync_service`（§7bis.0）。

**它不是什么**：不出网（唯一的出网口是注入的 `Transport`）、不读 `Settings` /
`.env`、不需要真实 base URL / 签名配置 / OAuth timeout、不持有任何凭据
（`headers` 是注入的，本件不解析它的值）、不新增表或列。

构造参数（**全部关键字-only、全部必填、无默认兜底**）
------------------------------------------------------
`targets` / `transport` / `range_limits` / `limiter` / `headers`。

与 R2 §8.1 的两处**明示偏差**（请复核裁定）
---------------------------------------------
1. **新增 `headers`**（第 5 个注入项）：R2 §8.1 只列了四项 + `clock`。
   但实施单的边界编辑明写「构造 Request 内存可含测试 Bearer 哨兵，Transport
   『无凭据』应指不管理/保管真实凭据，**不能禁止必要 Header**」⇒ 没有注入头就
   发不出请求，故加 `headers`，性质仍是**注入**、**无默认**、不读 `Settings`。
2. **不接 `clock`**：限流器以**已构造的 `TokenBucket`** 注入，它的 `clock` 与
   必须显式给的 `sleeper` 在**构造它时**就注入了（`ratelimit.py:91-98`）。
   若再把 `clock` 传给适配器而不用，就多一个**死参数**。故本件不接 `clock`。

执行顺序（§7bis.7，本件的实际顺序与理由）
------------------------------------------
1. **标识类型**（`LinkId` / `FileToken` 混入即 `IDENTITY_TYPE_ERROR`）——
   R2 §7bis.7 把白名单写在标识类型**之前**；本件把它提到最前：白名单按
   `file_id` 字符串比对，`LinkId` 的值**可能恰好等于**某个合法 `file_id`
   的字符串，白名单先行会把 M-2 的 `IDENTITY_TYPE_ERROR` 掩盖成 `USAGE_ERROR`。
2. `sheet_id` → `worksheet_id` 的**严格十进制转换**（§7bis.4）——必须排在
   白名单之前，因为白名单的 sheet 级是 `frozenset[int]`，没有整数没法比对。
3. **白名单两级**（文件 + sheet）。
4. `locator` 语法与上限（§7bis.2 / §7bis.6）。
5. **限流 `limiter.acquire()`**。
6. **发送**。

⇒ 1~4 任一失败 ⇒ **不发请求、不取令牌**（M-1 / M-2 / M-10 依赖这条）。

成败判定（§2.4.3）：**只看 `code` 与 HTTP 状态码**，**不用 `msg` 做分支**
--------------------------------------------------------------------------
官方原文明写 `msg` 可能随语言/地区变化。HTTP 200 而 `code != 0` 一律判失败，
**不被 200 掩盖**；官方错误码**前 3 位与 HTTP status 一致**
（`range_data` 页错误表：401→`401000001` access_token 无效或已过期、
403→`403000001` 权限不足、429→`429000001` 请求频率超限、500→`500000004`）。

未取证留白（**不猜**，逐条登记）
--------------------------------
* `max_row` / `max_col`：**不承载、不用于裁剪**。它们是 §2.4.1 的已知字段，但
  "最后业务行"语义未核（v8 `:892`：只作越界校验）⇒ 本件用**注入的上限**做校验，
  真实端点语义待真实验证时补齐。
* 响应条目数上限 / 是否分页 / 是否截断：官方两页均未写 ⇒ 超注入上限即**判失败，
  **不截断、不分页**。
* 响应坐标**是否必须落在请求范围内**：未取证 ⇒ 本件**不判**（不把未核实形态
  判成失败）。请求的"越界"只在 §7bis.6 的注入上限处拒绝。
* `tag` / `num_format` / `pic_content` / `pic_data` / `sha1`：已知但**不承载**
  （§7ter.5）：它们的**存在与缺失都不报错**，也**不校验类型**（值不被使用）。

独立探针回应（施工中反馈，已按反馈修正）
----------------------------------------
* 工作表**九字段**与 `active_area` 四坐标：缺失 / 类型不符一律判失败（§7ter.6）；
  `max_row` / `max_col` 只校验整数类型，**不**解释"最后业务行"端点语义。
* 单元格矩形：**非负 + 两端相等**（单格）⇒ 负坐标 / 逆序 / 跨格都阻断；
  坏项混入正常项时**整次失败**，不返回"只含好项"的部分结果。
* `msg` 不参与成败分支，但**必填字符串结构**与语言无关 ⇒ 缺失 / 非字符串判失败。

仍然**未取证**（不判，只登记）
------------------------------
* 响应坐标是否必须落在**请求范围**内：未取证 ⇒ 本件**不判**，原样返回
  （独立探针 `outside_requested_range` 的 accepted=true 是登记项，不是缺陷）。
  **不得**据此声称"响应落在请求范围内已验证"。
* 五个不承载字段的存在 / 缺失 / 类型**一概不影响**成败：缺失例外不扩大为必填，
  也不反向变成"存在即校验"。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsCapabilityUnverified,
    WpsIdentityError,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.et_transport import EtRequest, EtResponse, Transport
from src.adapters.wps.identity import FileToken, LinkId
from src.adapters.wps.ports import (
    Capability,
    Cell,
    SyncStatus,
    Worksheet,
    WriteReceipt,
    require_capability,
)
from src.adapters.wps.ratelimit import TokenBucket
from src.adapters.wps.retry import new_rejected_response

#: 出示"平台真的回过响应"这件事时用的边界标识（不写 token 原文，§7 硬约束）。
_EVIDENCE = "et-readonly-transport"

#: 严格 ASCII 十进制：不接受 +/-、空白、下划线、非 ASCII 数字、`0x` 前缀。
_DECIMAL_TEXT = re.compile(r"[0-9]+")

_LOCATOR_PREFIX = "range"
_LOCATOR_SEGMENTS = 5

_MISSING = object()

#: 顶层响应已知键（§2.4.3；`more` 是可选且**递归**的，已知）。
_KNOWN_RESPONSE_KEYS = frozenset({"code", "msg", "data", "more"})
#: `list_worksheets` 的 `data` 已知键 / `data.sheets[]` 九个顶层键（§2.4.1）。
_KNOWN_WORKSHEETS_DATA_KEYS = frozenset({"sheets"})
_KNOWN_SHEET_KEYS = frozenset(
    {
        "active_area",
        "empty",
        "hidden",
        "index",
        "max_col",
        "max_row",
        "name",
        "resource_type",
        "sheet_id",
    }
)
#: `find_rows` 的 `data` 已知键 / `data.range_data[]` 十二个键（§2.4.2）。
_KNOWN_RANGE_DATA_KEYS = frozenset({"range_data"})
_KNOWN_CELL_KEYS = frozenset(
    {
        "cell_text",
        "col_from",
        "col_to",
        "is_cell_pic",
        "num_format",
        "original_cell_value",
        "pic_content",
        "pic_data",
        "row_from",
        "row_to",
        "sha1",
        "tag",
    }
)


@dataclass(frozen=True)
class EtRangeLimits:
    """八项上限，**全部注入**（§7bis.6）。

    这些数字**全部是本系统策略**：官方两页均未给出任何上限数字（已检索"上限 /
    最大 / 最多 / 截断 / 分页 / offset / limit"等词，无命中）⇒ **不冒充官方约束**。
    缺任一项即构造失败（与 `TokenBucket` 的 `sleeper` 同款纪律）。
    """

    max_row_index: int
    max_col_index: int
    max_rows_per_read: int
    max_cols_per_read: int
    max_cells_per_read: int
    max_worksheet_id: int
    max_range_data_items: int
    max_worksheet_items: int

    def __post_init__(self) -> None:
        for name, value in self.__dict__.items():
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} 必须为正整数，收到 {value!r}")


@dataclass(frozen=True)
class EtTargets:
    """两级白名单（§7.1）：`file_id` → 该 file 下允许的 `worksheet_id` 集合。

    **空 ⇒ 一律拒绝**，不回退到任何默认值；"列清单"属 §2.2 未确认项（列映射由业务
    给定），本件**不承载** —— `find_rows` 返回的是**该范围内的单元格**，不是业务行
    （§7bis.0）。
    """

    worksheets_by_file: Mapping[str, frozenset[int]]

    def allows_file(self, file_id: str) -> bool:
        return file_id in self.worksheets_by_file

    def allows(self, file_id: str, worksheet_id: int) -> bool:
        return worksheet_id in self.worksheets_by_file.get(file_id, frozenset())


@dataclass(frozen=True)
class UnknownField:
    """③ 类"未知新键"的登记项：**只记键名与类型名，不记值**（§7ter.6）。"""

    path: str
    key: str
    type_name: str


@dataclass(frozen=True)
class _Rect:
    row_from: int
    row_to: int
    col_from: int
    col_to: int


# --------------------------------------------------------------------------- 严格取值助手


def _require_int(container: Mapping[str, object], key: str, path: str) -> int:
    value = container.get(key, _MISSING)
    if value is _MISSING:
        raise WpsSyncError(ErrorCode.SERVER_ERROR, f"{path} 缺少官方必填键 {key!r}")
    if isinstance(value, bool) or not isinstance(value, int):
        raise WpsSyncError(ErrorCode.SERVER_ERROR, f"{path}.{key} 类型不符（应为 integer）")
    return value


def _require_str(container: Mapping[str, object], key: str, path: str) -> str:
    value = container.get(key, _MISSING)
    if value is _MISSING:
        raise WpsSyncError(ErrorCode.SERVER_ERROR, f"{path} 缺少官方必填键 {key!r}")
    if not isinstance(value, str):
        raise WpsSyncError(ErrorCode.SERVER_ERROR, f"{path}.{key} 类型不符（应为 string）")
    return value


def _require_bool(container: Mapping[str, object], key: str, path: str) -> bool:
    value = container.get(key, _MISSING)
    if value is _MISSING:
        raise WpsSyncError(ErrorCode.SERVER_ERROR, f"{path} 缺少官方必填键 {key!r}")
    if not isinstance(value, bool):
        raise WpsSyncError(ErrorCode.SERVER_ERROR, f"{path}.{key} 类型不符（应为 boolean）")
    return value


def _strict_decimal(text: str, label: str) -> int:
    """§7bis.4：`bool` 先挡，只认**无前导零**的 ASCII 十进制；不接受 `+` / 浮点形态。"""
    if isinstance(text, bool) or not isinstance(text, str):
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"{label} 必须是十进制整数文本")
    if _DECIMAL_TEXT.fullmatch(text) is None:
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"{label} 不是严格 ASCII 十进制：{text!r}")
    if len(text) > 1 and text.startswith("0"):
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"{label} 带前导零：{text!r}")
    return int(text)


def _retry_after_seconds(response: EtResponse) -> float | None:
    """取服务端给的等待时长。**取不到 ⇒ None**（交给退避策略），不猜、不补默认。

    官方是否真的返回 `Retry-After` **未取证** ⇒ 这里只是"有就如实取"。
    """
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else 0.0


def _reject_overlap(rects: Sequence[_Rect]) -> None:
    """合并 / 重复坐标 / 部分重叠：**阻断**，不自造"取左上角"（§7ter.4）。

    阻断 = 本次读取失败，**不是**"跳过可疑项继续"——跳过会产出一份看起来正常、
    实际缺格的 `Cell` 元组。
    """
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            first, second = rects[i], rects[j]
            if (
                first.row_from <= second.row_to
                and second.row_from <= first.row_to
                and first.col_from <= second.col_to
                and second.col_from <= first.col_to
            ):
                raise WpsSyncError(
                    ErrorCode.BLOCKED_DUPLICATE_CANDIDATE,
                    "响应含重合坐标（重复 / 合并 / 部分重叠的形态未取证）⇒ 阻断，不得自造语义",
                )


# --------------------------------------------------------------------------- 适配器


class EtSheetAdapter:
    """只读（`list_worksheets` / `find_rows`）+ 写两法**传输前**拒绝。"""

    def __init__(
        self,
        *,
        targets: EtTargets,
        transport: Transport,
        range_limits: EtRangeLimits,
        limiter: TokenBucket,
        headers: Mapping[str, str],
    ) -> None:
        if not targets.worksheets_by_file:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "白名单为空 ⇒ 一律拒绝（不回退默认值）")
        self._targets = targets
        self._transport = transport
        self._limits = range_limits
        self._limiter = limiter
        self._headers = dict(headers)  # 快照：调用方事后改自己的字典改不动已装配的头
        self._unknown: list[UnknownField] = []

    # ---------------------------------------------------------------- 对外：读

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        """列工作表。**只**校验文件级白名单（§7.1），随后才取令牌、才发送。"""
        self._reject_wrong_identifier("file_id", file_id)
        if not self._targets.allows_file(file_id):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "file_id 不在注入的白名单内")
        self._limiter.acquire()
        response = self._transport.send(
            EtRequest(
                method="GET",
                path=f"/v7/sheets/{file_id}/worksheets",
                headers=dict(self._headers),
            )
        )
        return self._parse_worksheets(response)

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        """按矩形**范围**读取。

        返回的是"该区域内当前读到的单元格"，**不是**业务行，**也不提供**任何可稳定
        追溯的行身份（§7bis.0）。
        """
        self._reject_wrong_identifier("file_id", file_id)
        self._reject_wrong_identifier("sheet_id", sheet_id)
        worksheet_id = self._parse_worksheet_id(sheet_id)
        if not self._targets.allows(file_id, worksheet_id):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "file_id / worksheet_id 未同时命中白名单")
        row_from, row_to, col_from, col_to = self._parse_locator(locator)

        self._limiter.acquire()
        response = self._transport.send(
            EtRequest(
                method="GET",
                path=f"/v7/sheets/{file_id}/worksheets/{worksheet_id}/range_data",
                query={
                    "row_from": str(row_from),
                    "row_to": str(row_to),
                    "col_from": str(col_from),
                    "col_to": str(col_to),
                },
                headers=dict(self._headers),
            )
        )
        return self._parse_range_data(response)

    # ---------------------------------------------------------------- 对外：写（拒绝）

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """写方法一概拒绝：**在传输前**（`transport` 一次都没被调用）。"""
        require_capability("wps365", "et", Capability.ROW_APPEND)
        # 能力矩阵里的 et/ROW_APPEND 现在是 UNSUPPORTED，`require_capability` 已抛错；
        # 万一将来矩阵被改判，这里仍必须**显式**阻断 —— 绝不静默返回一个"看起来成功"的回执。
        raise WpsCapabilityUnverified(
            ErrorCode.CAPABILITY_UNVERIFIED,
            "wps365/et 的写入不在 S1 只读范围内",
            disposition=SyncStatus.UNRESOLVED,
        )

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """同上：`UPDATE_BY_ROW_KEY` 对 et 是 UNSUPPORTED，拒绝且不发送。"""
        require_capability("wps365", "et", Capability.UPDATE_BY_ROW_KEY)
        raise WpsCapabilityUnverified(
            ErrorCode.CAPABILITY_UNVERIFIED,
            "wps365/et 的按行键更新不在 S1 只读范围内",
            disposition=SyncStatus.UNRESOLVED,
        )

    # ---------------------------------------------------------------- 诊断

    def take_unknown_fields(self) -> tuple[UnknownField, ...]:
        """取出并**清空**③ 类未知键登记（只记键名与类型名，不记值）。

        登记项**不得**被当作已理解字段使用 —— 取走即清空，避免反复误用。
        """
        taken = tuple(self._unknown)
        self._unknown.clear()
        return taken

    # ---------------------------------------------------------------- 内部：校验

    def _reject_wrong_identifier(self, label: str, value: str) -> None:
        """四标识不混用：`LinkId` / `FileToken` 填进 WPS365 读路径 ⇒ 当场报错。

        比白名单**先**判：白名单按字符串比对，串线的值可能恰好等于某个合法 id。
        """
        if isinstance(value, (LinkId, FileToken)):
            raise WpsIdentityError(
                ErrorCode.IDENTITY_TYPE_ERROR,
                f"{label} 不得是 {type(value).__name__}",
            )

    def _parse_worksheet_id(self, sheet_id: str) -> int:
        worksheet_id = _strict_decimal(sheet_id, "sheet_id")
        if worksheet_id > self._limits.max_worksheet_id:
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR,
                f"worksheet_id {worksheet_id} 超过注入上限 {self._limits.max_worksheet_id}"
                "（不静默截断、不取模）",
            )
        return worksheet_id

    def _parse_locator(self, locator: str) -> tuple[int, int, int, int]:
        """唯一合法形态 `range:<r0>:<r1>:<c0>:<c1>`，四端点**闭区间**、非负。

        缺范围 ⇒ **阻断**，不默认全表、不默认 `0:0:0:0`（§7bis.2）。
        """
        if isinstance(locator, bool) or not isinstance(locator, str):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "locator 必须是 range:r0:r1:c0:c1 文本")
        parts = locator.split(":")
        if len(parts) != _LOCATOR_SEGMENTS or parts[0] != _LOCATOR_PREFIX:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, f"locator 形态不合法：{locator!r}")
        values = [_strict_decimal(part, "locator 段") for part in parts[1:]]
        row_from, row_to, col_from, col_to = values
        if row_to < row_from or col_to < col_from:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, f"locator 端点逆序：{locator!r}")
        if row_to > self._limits.max_row_index or col_to > self._limits.max_col_index:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, f"locator 端点超上限：{locator!r}")
        rows = row_to - row_from + 1
        cols = col_to - col_from + 1
        if rows > self._limits.max_rows_per_read:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, f"单次读行数 {rows} 超上限：{locator!r}")
        if cols > self._limits.max_cols_per_read:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, f"单次读列数 {cols} 超上限：{locator!r}")
        if rows * cols > self._limits.max_cells_per_read:
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR, f"单次读单元格数 {rows * cols} 超上限：{locator!r}"
            )
        return row_from, row_to, col_from, col_to

    def _require_active_area(self, item: Mapping[str, object]) -> None:
        """`active_area` 必须是含**四个整数坐标**的对象（只校验类型，不解释语义）。"""
        value = item.get("active_area", _MISSING)
        if value is _MISSING:
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "data.sheets[] 缺少官方必填键 'active_area'")
        if not isinstance(value, Mapping):
            raise WpsSyncError(
                ErrorCode.SERVER_ERROR, "data.sheets[].active_area 类型不符（应为 object）"
            )
        for key in ("row_from", "row_to", "col_from", "col_to"):
            _require_int(value, key, "data.sheets[].active_area")

    def _require_single_cell(self, row_from: int, row_to: int, col_from: int, col_to: int) -> None:
        """单格承载：四坐标**非负**，且**两端相等**（不是只查『起 ≤ 止』）。

        跨格 / 逆序 / 负坐标都不是"能凑出一个 Cell 就行" —— 那会产出一份看起来
        正常、实际坐标错乱的结果（独立探针 `negative_coordinate` /
        `reverse_rectangle` 两条正是这个形态）。
        """
        if row_from < 0 or row_to < 0 or col_from < 0 or col_to < 0:
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "响应含负坐标 ⇒ 阻断（不产出缺格结果）")
        if row_to != row_from or col_to != col_from:
            raise WpsSyncError(
                ErrorCode.SERVER_ERROR,
                "响应条目不是单格（跨格 / 逆序形态未取证）⇒ 阻断，不自造『取左上角』",
            )

    # ---------------------------------------------------------------- 内部：响应

    def _require_ok(self, response: EtResponse) -> Mapping[str, object]:
        """HTTP 200 且 `code == 0` 才继续；其余一律**判失败**（不被 200 掩盖）。"""
        if response.status_code != 200:
            raise _http_error(response)
        body = response.json_body
        if not isinstance(body, Mapping):
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "响应体不是 JSON 对象 ⇒ 判失败")
        self._register_unknown(body, "", _KNOWN_RESPONSE_KEYS)
        # `msg` **不参与**成败分支（官方原文明写它可能随语言 / 地区变化），
        # 但它的**必填字符串结构**与语言无关 ⇒ 缺失或不是字符串即判失败。
        _require_str(body, "msg", "响应")
        code = body.get("code", _MISSING)
        if isinstance(code, bool) or not isinstance(code, int):
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "响应缺少整数 code ⇒ 判失败")
        if code != 0:
            raise _api_error(code, response)
        return body

    def _parse_worksheets(self, response: EtResponse) -> tuple[Worksheet, ...]:
        body = self._require_ok(response)
        data = body.get("data", _MISSING)
        if not isinstance(data, Mapping):
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "响应缺少 data 对象 ⇒ 判失败")
        self._register_unknown(data, "data", _KNOWN_WORKSHEETS_DATA_KEYS)
        raw = data.get("sheets", _MISSING)
        if not isinstance(raw, list):
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "data.sheets 缺失或不是数组 ⇒ 判失败")
        if len(raw) > self._limits.max_worksheet_items:
            raise WpsSyncError(
                ErrorCode.SERVER_ERROR,
                f"data.sheets 条目数 {len(raw)} 超注入上限 "
                f"{self._limits.max_worksheet_items}（不截断）",
            )
        sheets: list[Worksheet] = []
        for item in raw:
            if not isinstance(item, Mapping):
                raise WpsSyncError(ErrorCode.SERVER_ERROR, "data.sheets[] 元素不是对象 ⇒ 判失败")
            self._register_unknown(item, "data.sheets[]", _KNOWN_SHEET_KEYS)
            sheet_id = _require_int(item, "sheet_id", "data.sheets[]")
            name = _require_str(item, "name", "data.sheets[]")
            # §7ter.6：九字段的**已知类型与缺失**一律严格校验（缺即失败、类型不符即失败）。
            # 其中 `resource_type` / `max_row` / `max_col` 只**校验类型**、**不承载语义**：
            # 不按 resource_type 过滤、不拿 max_row / max_col 做任何裁剪或端点解释。
            _require_str(item, "resource_type", "data.sheets[]")
            _require_int(item, "max_row", "data.sheets[]")
            _require_int(item, "max_col", "data.sheets[]")
            _require_int(item, "index", "data.sheets[]")
            _require_bool(item, "empty", "data.sheets[]")
            _require_bool(item, "hidden", "data.sheets[]")
            self._require_active_area(item)
            sheets.append(Worksheet(sheet_id=str(sheet_id), name=name))
        return tuple(sheets)

    def _parse_range_data(self, response: EtResponse) -> tuple[Cell, ...]:
        body = self._require_ok(response)
        data = body.get("data", _MISSING)
        if not isinstance(data, Mapping):
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "响应缺少 data 对象 ⇒ 判失败")
        self._register_unknown(data, "data", _KNOWN_RANGE_DATA_KEYS)
        raw = data.get("range_data", _MISSING)
        if not isinstance(raw, list):
            raise WpsSyncError(ErrorCode.SERVER_ERROR, "data.range_data 缺失或不是数组 ⇒ 判失败")
        if len(raw) > self._limits.max_range_data_items:
            raise WpsSyncError(
                ErrorCode.SERVER_ERROR,
                f"data.range_data 条目数 {len(raw)} 超注入上限 "
                f"{self._limits.max_range_data_items}（不截断、不分页）",
            )
        cells: list[Cell] = []
        rects: list[_Rect] = []
        for item in raw:
            if not isinstance(item, Mapping):
                raise WpsSyncError(ErrorCode.SERVER_ERROR, "data.range_data[] 元素不是对象")
            self._register_unknown(item, "data.range_data[]", _KNOWN_CELL_KEYS)
            row_from = _require_int(item, "row_from", "data.range_data[]")
            row_to = _require_int(item, "row_to", "data.range_data[]")
            col_from = _require_int(item, "col_from", "data.range_data[]")
            col_to = _require_int(item, "col_to", "data.range_data[]")
            is_cell_pic = _require_bool(item, "is_cell_pic", "data.range_data[]")
            value = _require_str(item, "original_cell_value", "data.range_data[]")
            display = _require_str(item, "cell_text", "data.range_data[]")
            if is_cell_pic:
                raise WpsSyncError(
                    ErrorCode.SERVER_ERROR,
                    "响应含单元格图片形态（本轮不承载）⇒ 阻断，不拿 cell_text 冒充值",
                )
            self._require_single_cell(row_from, row_to, col_from, col_to)
            rects.append(_Rect(row_from, row_to, col_from, col_to))
            cells.append(
                Cell(row=row_from, col=col_from, value=value, display=display, formula=None)
            )
        _reject_overlap(rects)
        return tuple(cells)

    def _register_unknown(
        self, container: Mapping[str, object], path: str, known: frozenset[str]
    ) -> None:
        """③ 类未知新键：**登记**（键名 + 类型名），**不报错**、**不记值**。"""
        for key, value in container.items():
            if key in known:
                continue
            self._unknown.append(UnknownField(path=path, key=key, type_name=type(value).__name__))


def _http_error(response: EtResponse) -> Exception:
    """非 200 的 HTTP 面。401 / 429 走 `new_rejected_response`（出示响应事实）。"""
    status = response.status_code
    if status == 401:
        return new_rejected_response(status_code=401, detail="HTTP 401", evidence=_EVIDENCE)
    if status == 429:
        return new_rejected_response(
            status_code=429,
            detail="HTTP 429",
            retry_after_seconds=_retry_after_seconds(response),
            evidence=_EVIDENCE,
        )
    if status == 403:
        return WpsSyncError(ErrorCode.PERMISSION_DENIED, "HTTP 403")
    if 400 <= status < 500:
        return WpsSyncError(ErrorCode.BAD_REQUEST, f"HTTP {status}")
    if status >= 500:
        return WpsTransportError(
            TransportCode.SERVER_ERROR,
            possibly_delivered=True,
            evidence=f"HTTP {status}",
        )
    return WpsSyncError(ErrorCode.SERVER_ERROR, f"未预期状态码 {status}（不跟随重定向）")


def _api_error(code: int, response: EtResponse) -> Exception:
    """HTTP 200 但 `code != 0`：官方码**前 3 位与 HTTP status 一致**。"""
    status = code // 1_000_000
    if status == 401:
        return new_rejected_response(
            status_code=401, detail=f"响应 code={code}", evidence=_EVIDENCE
        )
    if status == 429:
        return new_rejected_response(
            status_code=429,
            detail=f"响应 code={code}",
            retry_after_seconds=_retry_after_seconds(response),
            evidence=_EVIDENCE,
        )
    if status == 403:
        return WpsSyncError(ErrorCode.PERMISSION_DENIED, f"响应 code={code}")
    if status == 400:
        return WpsSyncError(ErrorCode.BAD_REQUEST, f"响应 code={code}")
    if status >= 500:
        return WpsTransportError(
            TransportCode.SERVER_ERROR,
            possibly_delivered=True,
            evidence=f"响应 code={code}",
        )
    return WpsSyncError(ErrorCode.SERVER_ERROR, f"响应 code={code}")
