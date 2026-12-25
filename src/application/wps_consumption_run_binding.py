"""M4-a 消费时运行身份检查：按实例显式注入的 `RunPointerSource` 包装器。

本单元只做一件事：在**读取运行指针的那一刻**，把「消费方期望的那次运行身份」与指针**本次**返回的
current 行比较。身份不符 ⇒ 返回空元组，让既有服务落进它本来就有的 `RUN_NO_CURRENT` 分支；身份相符
⇒ 原样透传。**不改** `wps_sync_service.py`，**不新增**枚举成员，**不**创建任何业务调用方。

三条定位（越界即误读）：

1. **按实例、显式、可选**。每个包装器实例钉死一个 `BoundRunIdentity`，不得跨不同期望复用；注入点在
   调用方的组合根，本仓库**没有**任何生产入口注入它（组合根示例只出现在契约件与本 docstring）。
   它不是 `new_sync` / `replay` 的统一入口，也不声称当前业务入口已经受其保护。
2. **只保护读指针那一刻**。服务在 P0（`wps_sync_service.py:284-307`）与 P1.5（`:443-452` 经
   `:1234-1239`）各读一次，本包装器对**每次**读取独立比较、每次都只向 `inner` 调用一次、不缓存首次
   结果。P1.5 之后到 CAS／外部写之间**仍有竞争窗口**：本单元不构成原子围栏，不承诺跨调用全程一致、
   不承诺跨进程授权，M4／M5 不因此闭合。若 `inner` 自身带缓存，其新鲜性本模块**无法自证**。
3. **不是沙箱**。协议形状（`current_runs` 返回 `tuple[RunPointer, ...]`）是 `inner` 的前提，本单元
   不防御恶意对象、`object.__setattr__` 原地改写或调用方绕过注入，也不验证 `inner` 是否真的只读。

决策顺序（合同第 2 条；与服务的既有优先级对齐）::

    batch_id 形状守卫 → invocations+1 → inner 调用一次并存下 rows
    → 以 row.is_current 计数：≠1 ⇒ 原样返回 rows（含非 current 行，保序、不折叠、不合成、不重选）
    → 恰 1 且 status=="blocked" 或 record_count==0 ⇒ 原样返回 rows
      （让 P0 先给 RUN_BLOCKED／RUN_EMPTY，即使身份同时不符）
    → 其余单 current 才比较 judgment_run_id 与 input_digest：全等 ⇒ 原样返回；任一不符 ⇒ ()

语义代价（用户批准单已列明，不接受则本模块不该被注入）：在**显式注入本包装器**的入口上，
「原 P0 健康的单 current，但期望身份不符」会在 P0（`:284-307`）先拒，因此**先于** L1（`:330-368`）。
同 `judgment_run_id` 而 `input_digest` 变更时，即使库里已有同键终态／进行中／载荷冲突行，本入口也不
返回历史回执／`CONFLICTED_IN_FLIGHT`／`PAYLOAD_CONFLICT`，而给 `RUN_NO_CURRENT`。所以
`RUN_NO_CURRENT` 在**本特选入口**的含义明确加宽为「没有符合本期望身份的可用 current」；未注入包装器
的旧入口行为不变，身份匹配时 L1 仍按原优先级先于 M1／L2，`replay` 不调用本包装器。

运行副作用上界：本模块不建 DB／文件／网络／时钟／子进程，不直接或间接调用服务、认领或适配器；
导入 `RunPointer`／`RunPointerSource` 只是取类型，不等于运行这些组件。观测计数按**单线程、单实例**
定义，不保证共享实例的并发计数原子性。
"""

from __future__ import annotations

from dataclasses import dataclass

from src.application.wps_sync_service import RunPointer, RunPointerSource

__all__ = ["BoundRunIdentity", "ConsumptionRunPinnedPointer", "PinObservation"]

#: 以下固定文本是本单元唯一的对外可读面：不回显任何入参值、行值、SQL 或凭据。
_RUN_ID_TYPE_TEXT = "invalid judgment_run_id: expected a str"
_RUN_ID_EMPTY_TEXT = "invalid judgment_run_id: expected a non-empty str"
_DIGEST_TYPE_TEXT = "invalid input_digest: expected a str"
_DIGEST_FORMAT_TEXT = "invalid input_digest: expected exactly 64 lowercase hex characters"
_EXPECTED_TYPE_TEXT = "invalid expected: expected a BoundRunIdentity"
_INNER_CALLABLE_TEXT = "invalid inner: current_runs is not callable"
_BATCH_ID_TYPE_TEXT = "invalid batch_id: expected a str"
_BATCH_ID_EMPTY_TEXT = "invalid batch_id: expected a non-empty str"

#: `input_digest` 的形状口径：64 位小写十六进制（与 `build_payload_digest` 的 hex 编码一致）。
_DIGEST_LENGTH = 64
_HEX_LOWER_DIGITS = "0123456789abcdef"

#: 指针侧「业务不可写」的状态字面值，与服务 `:296` 的判据同源；本模块不自建第二套取值。
_RUN_BLOCKED_STATUS = "blocked"

#: `last_reason` 的六个取值（固定集合）。公开面只有 `PinObservation.last_reason: str`，
#: 不设公开枚举成员。
_NOT_READ = "PIN_NOT_READ"
_PASS = "PIN_PASS"
_SHAPE_NOT_SINGLE = "PIN_POINTER_SHAPE_NOT_SINGLE"
_BUSINESS_PASSTHROUGH = "PIN_BUSINESS_PASSTHROUGH"
_IDENTITY_NOT_CURRENT = "RUN_IDENTITY_NOT_CURRENT"
_INNER_ERROR = "PIN_INNER_ERROR"


def _validate_run_id(value: object) -> None:
    """`judgment_run_id`：非 `str` ⇒ `TypeError`；空 `str` ⇒ `ValueError`。先本项后摘要。"""
    if not isinstance(value, str):
        raise TypeError(_RUN_ID_TYPE_TEXT)
    if not value:
        raise ValueError(_RUN_ID_EMPTY_TEXT)


def _validate_digest(value: object) -> None:
    """`input_digest`：非 `str` ⇒ `TypeError`；非「恰 64 位小写十六进制」⇒ `ValueError`。"""
    if not isinstance(value, str):
        raise TypeError(_DIGEST_TYPE_TEXT)
    if len(value) != _DIGEST_LENGTH or any(char not in _HEX_LOWER_DIGITS for char in value):
        raise ValueError(_DIGEST_FORMAT_TEXT)


@dataclass(frozen=True, slots=True)
class BoundRunIdentity:
    """消费方钉死的那一次运行身份：`judgment_run_id` + `input_digest`，两者**都要**比。

    只比 id 会放过「同 id 换摘要」，只比摘要会放过「换 id 同摘要」（`C8-5` 证的是后者：两条 run
    摘要相同仍须按 `judgment_run_id` 定位）。构造期只做形状检查，不查库、不验摘要是否真实存在。
    """

    judgment_run_id: str
    input_digest: str

    def __post_init__(self) -> None:
        _validate_run_id(self.judgment_run_id)
        _validate_digest(self.input_digest)


@dataclass(frozen=True, slots=True)
class PinObservation:
    """一次读取的累计计数快照；无行值、无批号、无 SQL、无凭据文本。"""

    invocations: int
    pass_through: int
    mismatch: int
    last_reason: str


class ConsumptionRunPinnedPointer:
    """`RunPointerSource` 的装饰器：按实例期望身份筛选 current，不符 ⇒ 空元组。

    构造期检查序（合同第 5 条）：先 `expected` 实例类型，再 `inner.current_runs`
    可调用性（**不**调用它）；违例 ⇒ `TypeError`。`current_runs` 的 `batch_id` 先做
    形状守卫：非法入参**不**调用 `inner`、**不**改变任何计数。
    """

    def __init__(self, inner: RunPointerSource, *, expected: BoundRunIdentity) -> None:
        if not isinstance(expected, BoundRunIdentity):
            raise TypeError(_EXPECTED_TYPE_TEXT)
        if not callable(getattr(inner, "current_runs", None)):
            raise TypeError(_INNER_CALLABLE_TEXT)
        self._inner = inner
        self._expected = expected
        self._invocations = 0
        self._pass_through = 0
        self._mismatch = 0
        self._last_reason = _NOT_READ

    @property
    def observation(self) -> PinObservation:
        """每次读取都新建一份冻结快照；两份快照之间互不影响（值可比、对象不同）。"""
        return PinObservation(
            invocations=self._invocations,
            pass_through=self._pass_through,
            mismatch=self._mismatch,
            last_reason=self._last_reason,
        )

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        if not isinstance(batch_id, str):
            raise TypeError(_BATCH_ID_TYPE_TEXT)
        if not batch_id:
            raise ValueError(_BATCH_ID_EMPTY_TEXT)
        self._invocations += 1
        try:
            rows = self._inner.current_runs(batch_id)
        except BaseException:
            self._last_reason = _INNER_ERROR
            raise
        current = [row for row in rows if row.is_current]
        if len(current) != 1:
            self._pass_through += 1
            self._last_reason = _SHAPE_NOT_SINGLE
            return rows
        row = current[0]
        if row.status == _RUN_BLOCKED_STATUS or row.record_count == 0:
            self._pass_through += 1
            self._last_reason = _BUSINESS_PASSTHROUGH
            return rows
        if (
            row.judgment_run_id == self._expected.judgment_run_id
            and row.input_digest == self._expected.input_digest
        ):
            self._pass_through += 1
            self._last_reason = _PASS
            return rows
        self._mismatch += 1
        self._last_reason = _IDENTITY_NOT_CURRENT
        return ()
