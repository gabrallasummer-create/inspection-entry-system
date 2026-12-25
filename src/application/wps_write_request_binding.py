"""M-3 离线只读预检 / 写回请求装配：在**装配时刻**证明四份读数当场一致，然后产一份保守请求。

本单元是**纯读装配单元**：无凭据入参、无写侧副作用、无时钟、不联网。它要补的裂缝只有一条 ——
`SyncRequest`（`wps_sync_service.py:195-209`）**没有** `judgment_run_id` 字段，运行由服务自己在
P0 重选（`:284-307`），`operation_key` 用的是**服务选中行**的 run id（`:312-323`）。所以「调用方
声明的那次运行」与「服务将来用的那次运行」之间没有任何持久关系。本单元能在**一次调用之内**把
四份读数放在一起比：① 调用方声明、② 当前指针、③ G1 读出的运行行、④ M-2 主体与上下文；任何一份
对不上就当场拒。它**不能**、也不声称能证明「请求被 `new_sync` 消费时库里仍然是这一次运行」。

三条边界写在这里，免得被误读：

1. **产物不是绑定**。`BindingRequest` 不携带跨调用授权；出厂之后指针翻到 B（窗口 **W2**）时服务
   会改选 B，本单元无法事后撤回。窗口 **W1**（步 2 与步 3 是同一 `Session` 上的两条独立只读语句、
   之间不保证原子快照）里 `is_current` 翻转可被步 4 当场拒 —— 那是**机制上可达**：本单元既没设
   任何隔离保证，也**没有**实测真实并发提交下的该形态（契约件靠假指针夹具复现）。
2. **只保证「本次调用观察到的那一个时点」**，且 **`SQL ≤ 2` 与零副作用上界只对缺省自带指针
   （`DatabaseRunPointer(session)`）与受控夹具成立**。`RunPointerSource` 是只含 `current_runs`
   一个方法的 `Protocol`，不约束实现是否访问 DB、是否 flush；显式注入任意实现时上述上界**不成立**，
   本接口**不是**已验证的沙箱。显式注入只供夹具使用。
3. **不是调用方接线，也不是统一入口**。本模块不调用 `WpsSyncService`、不认领、不写目标、不建
   `wps_sync_operation` 行；`new_sync` / `replay` 对直接调用方的既有合同保持不变。预检的拒绝发生
   在调用服务**之前**，因此它会**截断** L1 的原回执路径 —— 这正是「二者不能同时冒称优先」的口径。
   本单元交付的是「离线只读预检 / 请求装配」，不是「写回可用」，M5 未因此关闭。

步骤序（唯一顺序；每步的失败出口与该步之前的 SQL 上界见 `bind_write_request` docstring）::

    0a bind 自身洁净守卫 → 0b 入参形状/类型守卫 + 会话同源 → 0c 复制 values / 规范化 file_ref /
    算快照与摘要 → 1 十二段主体 → 2 指针唯一性与身份 → 3 G1 读出处 → 4 is_current 复核 →
    5 指针行与 G1 行四列比较 → 6 M-2 分析 → 7 取确认字段 + 候选列结构检查 + 构造请求

返回类型与出口**一一对应**：`BindingRequest` 只在「0a–7 全部通过 ∧ 步 6 返回 `ConfirmationContext`
（`CLEAN` 或 `RISK_PRESENT`）」时产出；步 6 返回 `ContextUnavailable` 一律**早拒**为
`BindingBlocked(CONTEXT_UNAVAILABLE)`，**不**调用 `to_sync_request_fields`、**不**构造 `SyncRequest`
（M-2 的出口自身接受 `ContextUnavailable` 只说明它支持该转换，不说明本预检会调用它）。其余形状 /
类型 / 编程错误一律显式上抛，不降级成业务拒绝。

确认字段只有唯一取值路径：只有步 6 返回 `ConfirmationContext` 时才调用 `to_sync_request_fields`，
三个实参只能是 `fields.*`；函数体内不出现布尔或字符串字面量覆盖，也不接受同名入参。因此出厂恒
`(requires_human_confirmation=True, human_confirmed=False, confirmation_ref="")`，**CLEAN 也不关闭
M-1 门禁**。这是设计层约束（装配方无法顺手自证确认），不是运行时防篡改证明。
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.adapters.wps.idempotency import build_payload_digest, build_payload_snapshot
from src.application.wps_confirmation_context import (
    SUBJECT_SEGMENTS,
    ConfirmationContext,
    ConfirmationPolicy,
    ConfirmationSubject,
    ContextUnavailable,
    UnavailableReason,
    build_confirmation_context,
    build_confirmation_subject,
    to_sync_request_fields,
)
from src.application.wps_run_source import (
    RunSourceFacts,
    RunSourceRejection,
    RunSourceRejectionReason,
    RunSourceUsageError,
    load_run_for_confirmation,
)
from src.application.wps_sync_service import (
    CandidateSpec,
    RunPointer,
    RunPointerSource,
    SyncRequest,
)
from src.infrastructure.db.judgment_tables import JudgmentRun

__all__ = [
    "BindingRejectionReason",
    "PointerReadError",
    "BindingInputs",
    "BindingBlocked",
    "BindingRequest",
    "DatabaseRunPointer",
    "bind_write_request",
]

#: 指针读数失败的对外固定文本：**只有这一句**。SQL、绑定参数、行值一律不回显。
_POINTER_READ_ERROR_TEXT = "POINTER_READ_FAILED"

#: `BindingBlocked` 字段组合合同被违反时的固定文本（编程错误，不是业务拒绝）。
_BLOCKED_CONTRACT_TEXT = "BINDING_BLOCKED_CONTRACT_VIOLATION"

#: 步 7「出厂字段与进入字段不同源」的固定文本。用显式 `raise` 而不是 `assert` 语句 ——
#: 后者在 `python -O` 下被解释器整条移除，会让必须生效的不变量在生产形态消失。
_BINDING_INVARIANT_TEXT = "BINDING_SAME_SOURCE_INVARIANT_VIOLATION"

#: 拒绝详情里单个值的安全阈值：沿用 G1 现规则（`wps_run_source.py:64`、`:131-132`）。
#: 截断后的最终值**可能**是 163 字符（160 前缀 + 三个点的省略号），不声称「最终 ≤ 160」。
_DETAIL_VALUE_LIMIT = 160


class BindingRejectionReason(enum.StrEnum):
    """本单元拒绝原因；声明序即文档序，7 个值各对应固定行。"""

    SUBJECT_UNAVAILABLE = "SUBJECT_UNAVAILABLE"
    POINTER_NOT_SINGLE_CURRENT = "POINTER_NOT_SINGLE_CURRENT"
    SOURCE_ROW_NOT_CURRENT = "SOURCE_ROW_NOT_CURRENT"
    SOURCE_POINTER_DISAGREE = "SOURCE_POINTER_DISAGREE"
    SOURCE_REJECTED = "SOURCE_REJECTED"
    CONTEXT_UNAVAILABLE = "CONTEXT_UNAVAILABLE"
    CANDIDATE_COLUMN_UNREACHABLE = "CANDIDATE_COLUMN_UNREACHABLE"


class PointerReadError(Exception):
    """指针读数失败：底层 `SQLAlchemyError` ⇒ **fail-closed**，消息恒为固定文本。

    与 G1 `RunSourceReadError`（`wps_run_source.py:121-130`）同口径：**普通异常类**，不是
    dataclass，不接收 SQL 文本、行值或绑定参数；构造器就是 `Exception.__init__`，只收一条
    消息，因此 `PointerReadError("POINTER_READ_FAILED")` 可构造（零字段 frozen dataclass
    会 `TypeError`）。

    抛出点统一用 ``raise PointerReadError(_POINTER_READ_ERROR_TEXT) from None``：`from None`
    只抑制默认打印链并使 ``__cause__ is None``，**不**抹除解释器记录的底层异常对象
    （``__context__`` 仍可能是 `SQLAlchemyError`）。因此脱敏承诺只到「对外可读面（`str(exc)`、
    默认 traceback 打印）不含 SQL 文本、绑定参数与行值」，不声称底层对象被销毁，也不约束
    调用方自定义格式化器的打印行为。

    抛出后**不复用该实例重试**：本模块不重发语句，恢复由调用方拥有（换一个同 session 的指针实例
    也不被声称能修好已失效的事务）。
    """


@dataclass(frozen=True, slots=True)
class BindingInputs:
    """一次写回装配需要的 15 个入参：与 `SyncRequest` 字段一一对应，另加 G1 所需的摘要声明。

    `values` 声明为 `Mapping` 而不是 `dict`：步 0c 立即复制一份，此后调用方改动原容器不影响出厂值。
    `file_id` / `file_token` 允许 `None`，且 `None` **不**在装配层折成空串 —— 空串、`None`、缺失
    三种形态在下游是三种不同事实（`None` 由既有编码器抛 `WpsDigestFieldNone` 并原样上抛）。
    `expected_input_digest` 的唯一合法来源是调用方持有的主体声明摘要；本单元不从快照或记录行
    反推它（反推即把「主体声明一致」折成「行内自洽」）。
    """

    batch_id: str
    judgment_run_id: str
    record_key: str
    expected_input_digest: str
    platform: str
    principal_id: str
    file_id: str | None
    file_token: str | None
    sheet_id: str
    op_kind: str
    operation_discriminator: str
    mapping_version: str
    values: Mapping[str, str]
    candidate: CandidateSpec
    policy: ConfirmationPolicy


@dataclass(frozen=True, slots=True)
class BindingBlocked:
    """拒绝结论：原因码 + 两份可选来源 + 固定键序的短字段。**没有** `request` 属性。

    字段组合在构造期由 `_validate_blocked` 强制，因此不存在「半成品拒绝对象」：`source_reason`
    只允许空串或 G1 的 7 个值，`context_reasons` 只允许空元组或 `UnavailableReason` 的小写值且按
    声明序严格递增，`detail` 的键序与长度按 `reason` 逐条形如白名单。`detail` 的值一律经 `_clip`；
    不出现 SQL 文本、绑定参数、`input_snapshot` 全文或目标单元格值。
    """

    reason: BindingRejectionReason
    source_reason: str
    context_reasons: tuple[str, ...]
    detail: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        _validate_blocked(self)


@dataclass(frozen=True, slots=True)
class BindingRequest:
    """通过结论：装配出来的保守请求 + 参与比较的那几份读数。

    构造期复核「出厂字段与进入字段同源」（步 7 不变量，见 `__post_init__`）。这一道是**设计层
    约束**，不是运行时防篡改证明：`request.values` 本身仍是可变 `dict`，返回之后被调用方原地改写
    不在本单元保证之内，也不声称「跨调用不可变」。
    """

    request: SyncRequest
    subject: ConfirmationSubject
    facts: RunSourceFacts
    pointer_run_id: str
    pointer_input_digest: str

    def __post_init__(self) -> None:
        # 每一项都是「步 0c/1 算出来的那个值」与「出厂请求里的那个值」的直接比较；任一不等 ⇒
        # 装配方编程错误（不是业务拒绝），显式抛 AssertionError 而不是返回半成品。
        # 摘要用「按出厂 values 重算」而不是「透传进来的值」，这样不同源的取值必然露出来。
        recomputed_digest = build_payload_digest(
            build_payload_snapshot(dict(self.request.values)).encode("utf-8"),
            self.request.mapping_version,
        )
        same_source = (
            self.subject.batch_id == self.request.batch_id
            and self.subject.platform == self.request.platform
            and self.subject.principal_id == self.request.principal_id
            and self.subject.file_ref == self.request.file_id
            and self.request.file_token == ""
            and self.subject.sheet_id == self.request.sheet_id
            and self.subject.record_key == self.request.record_key
            and self.subject.op_kind == self.request.op_kind
            and self.subject.operation_discriminator == self.request.operation_discriminator
            and self.subject.mapping_version == self.request.mapping_version
            and self.subject.payload_digest == recomputed_digest
            and self.subject.input_digest == self.facts.input_digest
            and self.subject.judgment_run_id == self.facts.judgment_run_id
            and self.subject.judgment_run_id == self.pointer_run_id
            and self.facts.input_digest == self.pointer_input_digest
            and self.facts.batch_id == self.request.batch_id
            and self.facts.record_in_run is True
        )
        if not same_source:
            raise AssertionError(_BINDING_INVARIANT_TEXT)


#: 声明序 = 比较序 = detail 输出序：步 5 的四列固定白名单。
_DISAGREE_COLUMNS: tuple[str, ...] = ("judgment_run_id", "input_digest", "status", "record_count")

#: 每个原因的 detail 固定键序（前缀式：只允许从第 1 个键起连续给出，不许跳键）。
_FIXED_DETAIL_KEYS: dict[BindingRejectionReason, tuple[str, ...]] = {
    BindingRejectionReason.SUBJECT_UNAVAILABLE: ("segment_names", "declared_judgment_run_id"),
    BindingRejectionReason.POINTER_NOT_SINGLE_CURRENT: (
        "batch_id",
        "declared_judgment_run_id",
        "observed_count",
    ),
    BindingRejectionReason.SOURCE_ROW_NOT_CURRENT: ("judgment_run_id",),
    BindingRejectionReason.CONTEXT_UNAVAILABLE: ("declared_judgment_run_id", "policy_version"),
    BindingRejectionReason.CANDIDATE_COLUMN_UNREACHABLE: ("column_name", "violation"),
}

#: 分组式原因（步 5）的组键序、组数上限：键的重复**只**发生在组间，列名按白名单序且不重复。
_GROUP_DETAIL_KEYS: tuple[str, ...] = ("column", "pointer_value", "row_value")
_GROUP_DETAIL_MAX_GROUPS = 4

#: `SOURCE_REJECTED` 的 detail 键白名单：全部是 G1 自己用过的键，装配层**不新增**键。
_G1_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "judgment_run_id",
        "request_batch_id",
        "row_batch_id",
        "status",
        "blocked_code",
        "row_digest_nonempty",
        "row_digest",
        "expected_digest",
        "record_key",
    }
)
_SOURCE_REJECTED_MAX_DETAIL = 4

_ALLOWED_VIOLATIONS: frozenset[str] = frozenset({"not_str", "empty"})

#: `context_reasons` 只允许这两类原因携带，且携带时非空；其余原因必须为空元组。
_CONTEXT_BEARING_REASONS: frozenset[BindingRejectionReason] = frozenset(
    {BindingRejectionReason.SUBJECT_UNAVAILABLE, BindingRejectionReason.CONTEXT_UNAVAILABLE}
)

#: G1 的 7 个拒绝值；`source_reason` 只允许空串或其中之一。
_G1_REJECTION_VALUES: frozenset[str] = frozenset(str(item) for item in RunSourceRejectionReason)

#: `UnavailableReason` 的取值域与声明序（声明序即返回序，与 M-2 `_REASON_ORDER` 同源）。
_UNAVAILABLE_VALUES: frozenset[str] = frozenset(str(item) for item in UnavailableReason)
_UNAVAILABLE_ORDER: tuple[str, ...] = tuple(str(item) for item in UnavailableReason)


def _clip(value: str) -> str:
    return value if len(value) <= _DETAIL_VALUE_LIMIT else value[:_DETAIL_VALUE_LIMIT] + "..."


def _is_detail(detail: tuple[tuple[str, str], ...]) -> bool:
    return isinstance(detail, tuple) and all(
        isinstance(pair, tuple)
        and len(pair) == 2
        and isinstance(pair[0], str)
        and isinstance(pair[1], str)
        and len(pair[1]) <= _DETAIL_VALUE_LIMIT + 3
        for pair in detail
    )


def _validate_blocked(blocked: BindingBlocked) -> None:
    """`BindingBlocked` 的字段组合合同：每个返回出口都过这一道，不返回未校验对象。

    校验的是**组合**而非文案：`source_reason` / `context_reasons` / `detail` 三列与 `reason` 的
    配对关系、键序、长度上限与取值域。任何一条不成立都是装配方编程错误 ⇒ 显式
    `AssertionError(_BLOCKED_CONTRACT_TEXT)`，不返回半成品。
    """
    reason = blocked.reason
    if not isinstance(reason, BindingRejectionReason):
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)
    source_reason = blocked.source_reason
    items = blocked.context_reasons
    if not isinstance(source_reason, str) or not isinstance(items, tuple):
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)

    if reason is BindingRejectionReason.SOURCE_REJECTED:
        if source_reason not in _G1_REJECTION_VALUES:
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
    elif source_reason != "":
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)

    if any(not isinstance(item, str) or item not in _UNAVAILABLE_VALUES for item in items):
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)
    indexes = [_UNAVAILABLE_ORDER.index(item) for item in items]
    if len(set(indexes)) != len(indexes) or indexes != sorted(indexes):
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)
    if reason not in _CONTEXT_BEARING_REASONS:
        if items:
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
    elif not items:
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)

    detail = blocked.detail
    if not _is_detail(detail):
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)
    keys = [key for key, _value in detail]

    if reason is BindingRejectionReason.SOURCE_POINTER_DISAGREE:
        groups = len(detail) // 3
        if not detail or len(detail) % 3 != 0 or groups > _GROUP_DETAIL_MAX_GROUPS:
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
        if any(key != _GROUP_DETAIL_KEYS[offset % 3] for offset, key in enumerate(keys)):
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
        columns = [detail[offset][1] for offset in range(0, len(detail), 3)]
        if any(column not in _DISAGREE_COLUMNS for column in columns):
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
        if columns != sorted(set(columns), key=_DISAGREE_COLUMNS.index):
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
        return

    if reason is BindingRejectionReason.SOURCE_REJECTED:
        if not detail or len(detail) > _SOURCE_REJECTED_MAX_DETAIL:
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
        if keys[0] != "judgment_run_id":
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
        if any(key not in _G1_DETAIL_KEYS for key in keys) or len(set(keys)) != len(keys):
            raise AssertionError(_BLOCKED_CONTRACT_TEXT)
        return

    spec = _FIXED_DETAIL_KEYS.get(reason)
    if spec is None or not keys or keys != list(spec[: len(keys)]):
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)
    if reason is BindingRejectionReason.CANDIDATE_COLUMN_UNREACHABLE and (
        len(detail) != 2 or detail[1][1] not in _ALLOWED_VIOLATIONS
    ):
        raise AssertionError(_BLOCKED_CONTRACT_TEXT)


class DatabaseRunPointer:
    """`RunPointerSource` 的库侧实现：一条显式列 SELECT，如实返回**全部** current。

    构造只存 session 引用、零 SQL。**借用**调用方的 `Session`：不 commit、不 rollback、不 close、
    不 flush、不 expire、不 expire_all、不 refresh，也不 `populate_existing`。允许借入会话由
    「无事务」变为 autobegin 只读事务（那是 SQLAlchemy 自身的状态变化，不是本模块调用了任何事务
    方法的结果）。选择列表是**列**而不是实体，因此不进身份缓存、不加载实体、不改写已加载实体的属性。

    本层守卫与 `bind_write_request` 步 0a 的守卫**各自独立**：后者保护公开入口（无论注入什么指针，
    脏会话都在调用 pointer **之前**被拒），本层保护单独调用该适配器的用法。两层不互为替代。
    本层子序是「洁净检查先于 `batch_id` 格式检查」，与 G1 自身（格式检查 `wps_run_source.py:179-182`
    先于洁净检查 `:183-184`）**相反**，两层顺序不同必须分列，不合并成「脏会话一律先拒」。

    **不折叠**：0 条返回 `()`、多条原样全返回。`judgment_query_service._current_run`（`:360-372`
    的 `order_by(finished_at, id).limit(1)`）会把两条 True 折成一条，与协议
    （`wps_sync_service.py:165-167`）冲突，故**不复用**它；本语句也**不带** `order_by` / `limit`。
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    @property
    def session(self) -> Session:
        """只读借入引用；供 `bind_write_request` 的会话同源检查，不复制引用之外的事实。"""
        return self._session

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        if self._session.new or self._session.dirty or self._session.deleted:
            raise RunSourceUsageError("borrowed session is not clean")
        if not isinstance(batch_id, str) or not batch_id:
            raise RunSourceUsageError("invalid batch_id: expected a non-empty str")
        statement = select(
            JudgmentRun.id,
            JudgmentRun.input_digest,
            JudgmentRun.status,
            JudgmentRun.record_count,
            JudgmentRun.is_current,
        ).where(JudgmentRun.batch_id == batch_id, JudgmentRun.is_current.is_(True))
        try:
            with self._session.no_autoflush:
                rows = self._session.execute(statement).all()
        except SQLAlchemyError:
            raise PointerReadError(_POINTER_READ_ERROR_TEXT) from None
        return tuple(
            RunPointer(
                judgment_run_id=str(row.id),
                input_digest=str(row.input_digest),
                status=str(row.status),
                record_count=int(row.record_count),
                is_current=bool(row.is_current),
            )
            for row in rows
        )


def _segment_names(segments: Mapping[str, object]) -> str:
    """空段 / `None` 段的**段名**清单（按 `SUBJECT_SEGMENTS` 声明序）；不含任何段内容。

    没有空段时返回空串 —— 这只可能发生在「段都非空、但摘要段形状不对」的形态下，
    该事实由 `context_reasons` 里的 `subject_segment_shape_invalid` 表达。
    """
    return ", ".join(
        name for name in SUBJECT_SEGMENTS if not str(segments.get(name, "") or "").strip()
    )


def _require_str_or_none(name: str, value: object) -> str | None:
    """步 0b：段值的**类型**检查（不是取值检查）。

    `None` 一律放行给既有编码器 —— 那里抛 `WpsDigestFieldNone` 并原样上抛；把 `None` 在本层折成
    空串会绕过规则 6（`None` ≠ 空串 ≠ 缺失）。其它非 `str` 形态是编程错误，显式 `TypeError`。

    **适用范围**：只有「下游对 `None` 有专门语义」的身份段才走本函数。候选列名不是这种段，
    它走 `_require_str`（R1）；把本函数整体改严会误伤 `file_id=None` / `mapping_version=None`
    这些已批准合同。
    """
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"invalid {name}: expected str or None")


def _require_str(name: str, value: object) -> str:
    """步 0b：**候选列名**的形状守卫 —— 严格 `str`，`None` 也是类型错误。

    列名没有「交给下游编码器的 `None` 语义」：`CandidateSpec.batch_column` / `package_column`
    声明为 `str`，非 `str`（含 `None`、`bool`、容器）只能是调用方的编程错误，必须在任何 SQL、
    任何业务拒绝之前显式 `TypeError`（审核 v1 第三节 / 审核 v3 合同 ④）。
    空 `str` 不在本层判：它是**取值**问题，形状合法后仍由步 7 给
    `CANDIDATE_COLUMN_UNREACHABLE`（`violation="empty"`）。
    """
    if isinstance(value, str):
        return value
    raise TypeError(f"invalid {name}: expected a str")


def _require_non_empty_str(name: str, value: object) -> str:
    """步 0b：三键（同时是 G1 入参）必须是非空 `str`，违例 ⇒ `ValueError`。

    只在这三键上自建判据：它们若不在这里判，就变成「调用 G1 之后才拒」，与 0b「零 SQL」矛盾。
    其余身份段的空值判定权威留在步 1（M-2），本单元不建第二套。
    """
    if isinstance(value, str) and value:
        return value
    raise ValueError(f"invalid {name}: expected a non-empty str")


def bind_write_request(
    session: Session,
    inputs: BindingInputs,
    *,
    pointer: RunPointerSource | None = None,
) -> BindingRequest | BindingBlocked:
    """装配时只读一致性预检；通过 ⇒ 保守 `BindingRequest`，否则 ⇒ `BindingBlocked` 或显式上抛。

    步骤与每步「该步之前的 SQL 上界」（上界只对缺省自带指针与受控夹具成立）::

        0a 借入会话洁净守卫（先于任何指针调用）       SQL ≤0 ⇒ RunSourceUsageError
        0b 形状 / 类型守卫 + 会话同源检查             SQL ≤0 ⇒ TypeError / ValueError
        0c 复制 values、file_ref 规范化、算摘要       SQL ≤0 ⇒ WpsPayloadInvalid
                                                      段值 None ⇒ WpsDigestFieldNone
        1  十二段主体                                 SQL ≤0 ⇒ SUBJECT_UNAVAILABLE
        2  指针唯一性与身份                           SQL ≤1 ⇒ POINTER_NOT_SINGLE_CURRENT
                                                      指针读失败 ⇒ PointerReadError
        3  G1 读出处                                  SQL ≤2 ⇒ SOURCE_REJECTED
                                                      Usage / Read 上抛
        4  facts.is_current 复核                      SQL ≤2 ⇒ SOURCE_ROW_NOT_CURRENT
        5  四列比较                                   SQL ≤2 ⇒ SOURCE_POINTER_DISAGREE
        6  M-2 分析                                   SQL ≤2 ⇒ CONTEXT_UNAVAILABLE（早拒不调出口）
        7  取字段 + 候选列结构 + 构造请求              SQL ≤2 ⇒ CANDIDATE_COLUMN_UNREACHABLE
                                                      不同源 ⇒ AssertionError

    **0b 的固定检查序**（多项同时非法时按此序给出，契约件钉住；不让属性访问先泄漏
    `AttributeError`）：① 显式注入的 `DatabaseRunPointer` 会话同源；② `values` 是 `Mapping`；
    ③ `candidate` 是 `CandidateSpec`；④ 两个候选列名是**严格** `str`（序：`batch_column`、
    `package_column`；`None` 与任何非 `str` 一律 `TypeError`，空 `str` 留给步 7 的值拒绝，
    R1 修复点）；⑤ `policy` 是 `ConfirmationPolicy`；⑥ 三键 `batch_id` /
    `judgment_run_id` / `record_key` 是非空 `str`（`ValueError`）；⑦ 其余各段是 `str` 或 `None`
    （序：`platform`、`principal_id`、`file_id`、`file_token`、`sheet_id`、
    `expected_input_digest`、`op_kind`、`operation_discriminator`、`mapping_version`）。

    **依赖前提**：`pointer` 缺省 ⇒ 内部构造 `DatabaseRunPointer(session)`，与借入会话同一
    `Session` 对象，这是唯一受保证形态。显式注入仅供受控夹具：`RunPointerSource` 协议不约束实现
    是否访问 DB、是否 flush，注入任意实现时 `SQL ≤ 2` 与零副作用上界不成立。显式注入
    `DatabaseRunPointer` 时步 0b 检查 `pointer.session is session` —— 步 5 的四列比较只有同一
    `Session` 的两条只读语句之间才构成「当场一致性」，跨会话是两个连接的两个时刻。

    **空判别键的适用限制**：`operation_discriminator=""` 在服务侧合法（直接进 `operation_key`
    计算），但在 M-2 主体是一段，空段 ⇒ `subject_incomplete` ⇒ 本预检必然拒绝。处置是登记为
    「本预检只支持判别键非空的写回操作」，不改 M-2、不暗造非空判别键、不开豁免口。
    """
    if not isinstance(session, Session):
        raise TypeError("invalid session: expected a sqlalchemy.orm.Session")

    # ---- 0a bind 自身的洁净守卫：先于任何指针调用，也先于任何业务返回 ----
    if session.new or session.dirty or session.deleted:
        raise RunSourceUsageError("borrowed session is not clean")

    # ---- 0b 形状 / 类型守卫（类型，不是取值）----
    if not isinstance(inputs, BindingInputs):
        raise TypeError("invalid inputs: expected BindingInputs")
    if isinstance(pointer, DatabaseRunPointer) and pointer.session is not session:
        raise TypeError("pointer must share the borrowed session")
    if not isinstance(inputs.values, Mapping):
        raise TypeError("invalid values: expected a Mapping[str, str]")
    if not isinstance(inputs.candidate, CandidateSpec):
        raise TypeError("invalid candidate: expected CandidateSpec")
    _require_str("candidate.batch_column", inputs.candidate.batch_column)
    _require_str("candidate.package_column", inputs.candidate.package_column)
    if not isinstance(inputs.policy, ConfirmationPolicy):
        raise TypeError("invalid policy: expected ConfirmationPolicy")
    batch_id = _require_non_empty_str("batch_id", inputs.batch_id)
    judgment_run_id = _require_non_empty_str("judgment_run_id", inputs.judgment_run_id)
    record_key = _require_non_empty_str("record_key", inputs.record_key)
    platform = _require_str_or_none("platform", inputs.platform)
    principal_id = _require_str_or_none("principal_id", inputs.principal_id)
    file_id = _require_str_or_none("file_id", inputs.file_id)
    file_token = _require_str_or_none("file_token", inputs.file_token)
    sheet_id = _require_str_or_none("sheet_id", inputs.sheet_id)
    expected_input_digest = _require_str_or_none(
        "expected_input_digest", inputs.expected_input_digest
    )
    op_kind = _require_str_or_none("op_kind", inputs.op_kind)
    operation_discriminator = _require_str_or_none(
        "operation_discriminator", inputs.operation_discriminator
    )
    mapping_version = _require_str_or_none("mapping_version", inputs.mapping_version)

    resolved: RunPointerSource = pointer if pointer is not None else DatabaseRunPointer(session)

    # ---- 0c 复制与规范化：此后调用方改动原容器不影响出厂值 ----
    values = dict(inputs.values)
    snapshot = build_payload_snapshot(values)
    payload_digest = build_payload_digest(snapshot.encode("utf-8"), cast("str", mapping_version))
    # `file_ref = file_id or file_token`：与服务 `:273` 同一取值规则。`None` **不**在这里折叠。
    file_ref = file_id or file_token

    segments: dict[str, object] = {
        "platform": platform,
        "principal_id": principal_id,
        "batch_id": batch_id,
        "file_ref": file_ref,
        "sheet_id": sheet_id,
        "judgment_run_id": judgment_run_id,
        "input_digest": expected_input_digest,
        "record_key": record_key,
        "op_kind": op_kind,
        "operation_discriminator": operation_discriminator,
        "mapping_version": mapping_version,
        "payload_digest": payload_digest,
    }

    # ---- 1 十二段主体（keyword-only）----
    subject_outcome = build_confirmation_subject(
        platform=cast("str", platform),
        principal_id=cast("str", principal_id),
        batch_id=batch_id,
        file_ref=cast("str", file_ref),
        sheet_id=cast("str", sheet_id),
        judgment_run_id=judgment_run_id,
        input_digest=cast("str", expected_input_digest),
        record_key=record_key,
        op_kind=cast("str", op_kind),
        operation_discriminator=cast("str", operation_discriminator),
        mapping_version=cast("str", mapping_version),
        payload_digest=payload_digest,
    )
    if isinstance(subject_outcome, ContextUnavailable):
        return BindingBlocked(
            reason=BindingRejectionReason.SUBJECT_UNAVAILABLE,
            source_reason="",
            context_reasons=tuple(str(item) for item in subject_outcome.reasons),
            detail=(
                ("segment_names", _clip(_segment_names(segments))),
                ("declared_judgment_run_id", _clip(judgment_run_id)),
            ),
        )

    # ---- 2 指针：唯一 current 且身份就是声明的那一次（不折叠、不挑选）----
    observed = resolved.current_runs(batch_id)
    if len(observed) != 1 or observed[0].judgment_run_id != judgment_run_id:
        return BindingBlocked(
            reason=BindingRejectionReason.POINTER_NOT_SINGLE_CURRENT,
            source_reason="",
            context_reasons=(),
            detail=(
                ("batch_id", _clip(batch_id)),
                ("declared_judgment_run_id", _clip(judgment_run_id)),
                ("observed_count", str(len(observed))),
            ),
        )
    pointer_row = observed[0]

    # ---- 3 G1 读出处 ----
    source_outcome = load_run_for_confirmation(
        session,
        batch_id=batch_id,
        judgment_run_id=judgment_run_id,
        record_key=record_key,
        expected_input_digest=cast("str", expected_input_digest),
    )
    if isinstance(source_outcome, RunSourceRejection):
        # 转抄 G1 自己的 detail：`judgment_run_id` 去重（本行第一键已给），不新增键，上限 4。
        pairs: list[tuple[str, str]] = [("judgment_run_id", _clip(judgment_run_id))]
        for key, value in source_outcome.detail:
            if key != "judgment_run_id":
                pairs.append((key, _clip(value)))
        return BindingBlocked(
            reason=BindingRejectionReason.SOURCE_REJECTED,
            source_reason=str(source_outcome.reason),
            context_reasons=(),
            detail=tuple(pairs[:_SOURCE_REJECTED_MAX_DETAIL]),
        )
    facts = source_outcome

    # ---- 4 is_current 复核（先于四列比较；W1 窗口的首拒落这一行）----
    if facts.is_current is False:
        return BindingBlocked(
            reason=BindingRejectionReason.SOURCE_ROW_NOT_CURRENT,
            source_reason="",
            context_reasons=(),
            detail=(("judgment_run_id", _clip(facts.judgment_run_id)),),
        )

    # ---- 5 指针行与 G1 行四列比较（同一 Session 两条只读语句之间的当场一致性）----
    pointer_cells = {
        "judgment_run_id": pointer_row.judgment_run_id,
        "input_digest": pointer_row.input_digest,
        "status": pointer_row.status,
        "record_count": str(pointer_row.record_count),
    }
    row_cells = {
        "judgment_run_id": facts.judgment_run_id,
        "input_digest": facts.input_digest,
        "status": facts.status,
        "record_count": str(facts.record_count),
    }
    disagree = [
        column for column in _DISAGREE_COLUMNS if pointer_cells[column] != row_cells[column]
    ]
    if disagree:
        return BindingBlocked(
            reason=BindingRejectionReason.SOURCE_POINTER_DISAGREE,
            source_reason="",
            context_reasons=(),
            detail=tuple(
                pair
                for column in disagree
                for pair in (
                    ("column", column),
                    ("pointer_value", _clip(pointer_cells[column])),
                    ("row_value", _clip(row_cells[column])),
                )
            ),
        )

    # ---- 6 M-2 分析（C1：不可用即早拒，不调出口、不构造请求）----
    context_outcome = build_confirmation_context(
        subject=subject_outcome,
        input_snapshot=facts.input_snapshot,
        policy=inputs.policy,
    )
    if isinstance(context_outcome, ContextUnavailable):
        return BindingBlocked(
            reason=BindingRejectionReason.CONTEXT_UNAVAILABLE,
            source_reason="",
            context_reasons=tuple(str(item) for item in context_outcome.reasons),
            detail=(
                ("declared_judgment_run_id", _clip(judgment_run_id)),
                ("policy_version", _clip(inputs.policy.version)),
            ),
        )
    context: ConfirmationContext = context_outcome

    # ---- 7 取确认字段 + 候选列结构检查 + 构造请求 ----
    fields = to_sync_request_fields(context)
    # R1 之后 `not_str` 分支对正常调用不可达（非 `str` 已在 0b `TypeError`）；保留它是纵深防御，
    # 也保持 `CANDIDATE_COLUMN_UNREACHABLE` 的 detail 值域（`not_str` / `empty`）不变。
    # 本层真正还会命中的只有空 `str` ⇒ `violation="empty"`（契约件 test_r1_empty_… 钉住）。
    for column_name, column_value in (
        ("batch_column", inputs.candidate.batch_column),
        ("package_column", inputs.candidate.package_column),
    ):
        if not isinstance(column_value, str):
            violation = "not_str"
        elif column_value == "":
            violation = "empty"
        else:
            continue
        return BindingBlocked(
            reason=BindingRejectionReason.CANDIDATE_COLUMN_UNREACHABLE,
            source_reason="",
            context_reasons=(),
            detail=(("column_name", column_name), ("violation", violation)),
        )

    request = SyncRequest(
        batch_id=batch_id,
        platform=cast("str", platform),
        principal_id=cast("str", principal_id),
        file_id=cast("str", file_ref),
        file_token="",
        sheet_id=cast("str", sheet_id),
        record_key=record_key,
        op_kind=cast("str", op_kind),
        operation_discriminator=cast("str", operation_discriminator),
        values=values,
        mapping_version=cast("str", mapping_version),
        candidate=inputs.candidate,
        requires_human_confirmation=fields.requires_human_confirmation,
        human_confirmed=fields.human_confirmed,
        confirmation_ref=fields.confirmation_ref,
    )
    return BindingRequest(
        request=request,
        subject=subject_outcome,
        facts=facts,
        pointer_run_id=pointer_row.judgment_run_id,
        pointer_input_digest=pointer_row.input_digest,
    )
