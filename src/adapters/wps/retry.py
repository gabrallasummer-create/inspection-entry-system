"""M5-a 阶段 3：退避重试 + 「按阶段 × 按证据」的可重试判定（范围 §5.4、§5.5）。

三条定死的判据（**顺序本身是契约**）
------------------------------------
1. 判据是 `possibly_delivered` **加** `evidence`，**不是**错误名（§5.5 P3）：
   `5xx` 这个名字本身不构成重试依据。
2. `possibly_delivered=True` ⇒ `MUST_RECONCILE` ⇒ **立即原样重抛**，由编排先对账；
   装饰器**绝不**吞掉它、也**绝不**改它的码 —— 阶段 2 的 §5.4 分派与 C7-7 四态
   依赖这一点（跨模块约定 §9.3 第 5 条）。
3. `possibly_delivered=False` 但**没有 evidence** ⇒ 不可重试（`EVIDENCE_MISSING`）。
   「我没证据但它大概没送达」不算证据。

关于「最多 3 次（含首次）」
--------------------------
`BackoffPolicy.max_attempts` 默认 3，首次计为 `attempt=1` ⇒ 最多尝试 3 次、
退避等待 2 次。**这是本系统的选择，不是平台要求**（§5.5 / §13 D2 复核方裁定）。

等待怎么发生（**缺等待策略 ⇒ 拒绝**，复核方裁定 2026-10-10 · T02-2）
--------------------------------------------------------------
`sleeper` **必填、无默认**：没有显式注入等待策略，连对象都**构造不出来**
（`TypeError`），因此不存在"算出 wait_seconds 却不等、调用方照样发送"的第三种
状态 —— 那正是被点名的缺陷形态（limiter 默认返回 wait 但不等待，等于把许可
发给调用方）。生产组合根注入 `PRODUCTION_SLEEPER`（即 `time.sleep`，真等待），
测试注入推进假时钟的记录型替身；两边都**显式**，谁也不靠默认值
（跨模块约定 §9.3 第 1 条仍成立：模块内部不自行 `time.sleep`，只是引用它）。

按**可信错误事实**判阶段（2026-10-10 复核方补齐单定稿；**本段取代上一版口径**）
--------------------------------------------------------------------
**错误名不是事实。** `WpsSyncError(AUTH_FAILED)` 只有 `code` / `detail`，而 `errors.py`
自己抬头就写着那几个传输层码「只是**命名**，不在本单元产生」—— 所以拿 `code` 去推
"平台回过 401"是被**实测否证**的（上一版 `factual_stage` 就是这么错的）。

现在的口径：

* 唯一的事实载体是 `RejectionFact`（status_code / retry_after_seconds / evidence），
  它只能由**接到响应的边界**出示（`new_rejected_response`，或边界自行
  `attach_rejection_fact`）。**不擅改冻结的 `errors.py`**，只在异常实例上挂属性。
* 有事实且 status_code ∈ `REJECTED_RESPONSE_STATUS`（{401, 429}）⇒ 事实阶段 **P3**，
  **不看**调用方自述的 `stage`；
* **但 P1 / P4 不升级**（`NON_ESCALATING_STAGES`）：事实只证明"平台回过响应"，
  **不能**把操作阶段改成它没有发生过的阶段 —— P1 认领时请求**还没发出**、P4 回读确认
  **不是写调用**，在这两个阶段上出示"收到了写调用的拒绝响应"本身就自相矛盾。
  （2026-10-10 复核方《下一步裁定》第 1 条：**禁止**把所有 P1/P4 重标 P3。）
  这是**双判据**：响应事实 ∧ 操作阶段约束，两个都要满足才开放重试；
* **没有事实 ⇒ 只传递自述**（未知不猜）⇒ 裸 401 / 429 在自述 P2 时**被阻断**，
  理由码 `NO_RESPONSE_FACT`（不是笼统的"阶段不允许"）；
* 普通错误码**不得**自动升级 P3；运输层仍按自述阶段收窄到 P2。

回读为什么不套重试
------------------
`find_rows` / `list_worksheets`（回读与列举）**不套**重试：回读失败要如实转
`UNRESOLVED` / `VERIFY_FAILED`，靠重试掩盖会把「未写入」读成「已写入」
（跨模块约定 §9.3 第 6 条）。
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar

from src.adapters.wps.errors import ErrorCode, WpsSyncError, WpsTransportError
from src.adapters.wps.ports import Cell, SheetAdapter, Worksheet, WriteReceipt

_T = TypeVar("_T")

# ---- 默认值（同时作为常量导出，供组合根与测试引用） ------------------------
DEFAULT_MAX_ATTEMPTS = 3  # **含首次**；本系统选择，不冒充平台要求
DEFAULT_BASE_SECONDS = 0.5
DEFAULT_MAX_SECONDS = 8.0
DEFAULT_MULTIPLIER = 2.0

# ---- `RetryDecision.reason_code` 的取值 -----------------------------------
REASON_POSSIBLY_DELIVERED = "POSSIBLY_DELIVERED"
REASON_NOT_DELIVERED_EVIDENCE = "NOT_DELIVERED_EVIDENCE"
REASON_EVIDENCE_MISSING = "EVIDENCE_MISSING"
REASON_STAGE_NOT_RETRYABLE = "STAGE_NOT_RETRYABLE"
REASON_AUTH_FAILED = "AUTH_FAILED"
REASON_RATE_LIMITED = "RATE_LIMITED"
REASON_UNCLASSIFIED = "UNCLASSIFIED"
# 401 / 429 的**名字**不等于"接到过响应"：没有 `RejectionFact` 时，按自述阶段被挡就是
# 这个理由 —— 报告里要能一眼看出"是被'没事实'挡的"，不是笼统的"阶段不允许"。
REASON_NO_RESPONSE_FACT = "NO_RESPONSE_FACT"


class SendStage(StrEnum):
    """§5.4 的发送阶段列。判重试**必须**先看它（§5.4 表头：「不得只按 HTTP
    错误类别判重试，必须先看操作与发送阶段」）。"""

    P0 = "P0"  # 前置校验
    P1 = "P1"  # 认领
    P2 = "P2"  # 发送中
    P3 = "P3"  # 已收到响应
    P4 = "P4"  # 回读确认


class RetryClass(StrEnum):
    """§5.4 × §5.5 的四态判定结果。"""

    RETRYABLE = "RETRYABLE"  # 有证据未执行 ⇒ 可重试
    RETRYABLE_AFTER_REFRESH = "RETRYABLE_AFTER_REFRESH"  # 401：续期成功后仅重试一次
    NOT_RETRYABLE = "NOT_RETRYABLE"  # 400 / 403 / 无证据的 False / 阶段不允许
    MUST_RECONCILE = "MUST_RECONCILE"  # possibly_delivered=True ⇒ 先对账，不重试


# 各判定允许的阶段（§5.4 逐行抄下来的，不自行放宽）。
#
# 2026-10-10 复核方裁定（T02-1）收回了原先「顺手带上 P2」的两处窗口，**P2 不再属于
# 任何一个** yes 窗口：写方法一概自述 P2，把它塞进窗口就等于「仅凭调用方 stage 任意
# 放开重试」，而 §5.4 的 P2 行既没有 AUTH 行也没有 429 行 —— 那是没有事实依据的放宽。
AUTH_REFRESH_STAGES = frozenset({SendStage.P0, SendStage.P3})
# 429：§5.4 **只**在 P3 行了「按 Retry-After 退避重试」。
RATE_LIMIT_STAGES = frozenset({SendStage.P3})
# 传输层「有证据未送达」：§5.4 明写在 P2 行 ⇒ **只** P2 可重试，其余阶段不放开。
EVIDENCED_TRANSPORT_STAGES = frozenset({SendStage.P2})

# 允许按「已收到拒绝响应」处理的**状态码**：§5.4 里只有 401 / 429 这两行有裁定依据。
# 注意它判的是**状态**，不是错误码 —— 错误码只是命名（见 `RejectionFact` 的说明）。
REJECTED_RESPONSE_STATUS = frozenset({401, 429})

#: 事实**抬不动**这两个阶段：P1 认领时请求还没发出、P4 回读确认不是写调用 ——
#: 在这两个阶段上出示"收到写调用的拒绝响应"本身就自相矛盾 ⇒ 一律不升级。
#: （复核方《下一步裁定》第 1 条：保留**操作阶段约束与响应事实双判据**，
#: 禁止把所有 P1/P4 重标 P3。）事实只回答"平台回过响应吗"，回答不了"现在在哪个阶段"。
NON_ESCALATING_STAGES = frozenset({SendStage.P1, SendStage.P4})


@dataclass(frozen=True)
class RejectionFact:
    """「确实收到了平台的拒绝响应」这件事的**唯一**事实载体。

    为什么另立它、而不是看 `ErrorCode`（2026-10-10 复核方否证后的定案）
    --------------------------------------------------------------
    `errors.py` 自己的抬头写着 `RATE_LIMITED` / `SERVER_ERROR` / `BAD_REQUEST` 那几个
    传输层码「只是**命名**，不在本单元产生」。也就是说 `WpsSyncError(AUTH_FAILED)` 这个
    **名字证明不了**平台真的回过 401：`code` 只是分类，`status_code` 才是响应事实。
    上一版 `factual_stage` 仅凭 `code` 就恒转 P3，等于把名字当事实 —— 已被实测否证。

    所以：事实只能由**接到响应的边界**（真实 HTTP 边界 / mock 边界）出示，本模块只负责
    挂载与读取，**不猜**。
    """

    status_code: int
    retry_after_seconds: float | None = None
    evidence: str = ""  # 谁看到的（边界标识）；**不得**写 token 原文（§7 硬约束）


#: 事实挂在异常实例上的属性名。刻意**不改** `errors.py` 的类定义（它在冻结清单里），
#: 只在实例上挂属性 —— 与既有 `_retry_after_of` 的 `getattr` 取法是同一口径。
REJECTION_FACT_ATTR = "_wps_rejection_fact"


def attach_rejection_fact(exc: WpsSyncError, fact: RejectionFact) -> WpsSyncError:
    """由**边界**把拒绝响应事实挂到异常上；返回同一个异常（便于 `raise attach(...)`）。"""
    setattr(exc, REJECTION_FACT_ATTR, fact)
    return exc


def rejection_fact_of(exc: BaseException) -> RejectionFact | None:
    """读事实：不是 `RejectionFact` 一律 `None`（挂了个别的类型 ⇒ 当没有）。"""
    fact = getattr(exc, REJECTION_FACT_ATTR, None)
    return fact if isinstance(fact, RejectionFact) else None


def new_rejected_response(
    *,
    status_code: int,
    detail: str = "",
    retry_after_seconds: float | None = None,
    evidence: str = "",
) -> WpsSyncError:
    """**边界工厂**：把「平台真的回了 401 / 429」变成**带事实**的异常。

    401 ⇒ `AUTH_FAILED`；429 ⇒ `RATE_LIMITED`；其余 status_code 一律 `ValueError`
    （未知不猜：没有裁定依据的状态码不许冒充事实）。
    """
    if status_code not in REJECTED_RESPONSE_STATUS:
        raise ValueError(
            f"只有 {sorted(REJECTED_RESPONSE_STATUS)} 有裁定依据，收到 status_code={status_code}"
        )
    code = ErrorCode.AUTH_FAILED if status_code == 401 else ErrorCode.RATE_LIMITED
    exc = WpsSyncError(code, detail)
    return attach_rejection_fact(
        exc,
        RejectionFact(
            status_code=status_code,
            retry_after_seconds=retry_after_seconds,
            evidence=evidence,
        ),
    )


def factual_stage(exc: WpsSyncError, stage: SendStage) -> SendStage:
    """按「**响应事实** × **操作阶段约束**」这**双判据**认定阶段。

    `stage` 只是调用方自述，**不能**拿来放宽判定；反过来，事实**也不能**拿来改阶段：

    * 挂有 `RejectionFact` 且 status_code ∈ `REJECTED_RESPONSE_STATUS` ⇒ 事实证明
      「平台**真的回过响应**」 ⇒ 可认定事实阶段 **P3**（§5.4 的「已收到响应」列），
      自述 P2 也改不动它 —— **但下面这条除外**。
    * **P1 / P4 不升级**：`stage ∈ NON_ESCALATING_STAGES` ⇒ **原样返回自述**。
      P1 认领时请求**还没发出**、P4 回读确认**不是写调用** —— 这两个阶段上根本不存在
      "收到写调用的拒绝响应"这回事，出示它本身就自相矛盾 ⇒ 事实抬不动它们
      （复核方《下一步裁定》第 1 条：**禁止**把所有 P1/P4 重标 P3）。
    * **没有事实 ⇒ 只传递自述**（未知不猜）。裸 `WpsSyncError(AUTH_FAILED)` 就落在
      这一支：它可能只是本地分类 ⇒ **不得**因此升到 P3 ⇒ 自述 P2 时被阻断。
    """
    fact = rejection_fact_of(exc)
    if fact is None or fact.status_code not in REJECTED_RESPONSE_STATUS:
        return stage  # 无事实 ⇒ 只传递自述（未知不猜）
    if stage in NON_ESCALATING_STAGES:
        return stage  # P1/P4：事实抬不动，保留操作阶段约束
    return SendStage.P3  # P0/P2/P3：写调用真的收到拒绝响应 ⇒ 已收到响应


@dataclass(frozen=True)
class RetryDecision:
    """一次判定。`reason_code` 供报告与人工复核，`evidence` 记「凭什么这么判」."""

    klass: RetryClass
    reason_code: str
    evidence: str
    retry_after_seconds: float | None = None


@dataclass(frozen=True)
class BackoffPolicy:
    """指数退避策略。全部可注入（§5.5「退避基数、上限、重试窗口全部可注入」）。"""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS  # **含首次**；本系统选择，不冒充平台要求
    base_seconds: float = DEFAULT_BASE_SECONDS
    max_seconds: float = DEFAULT_MAX_SECONDS  # 上限封顶
    multiplier: float = DEFAULT_MULTIPLIER
    jitter: bool = False  # 默认关闭：确定性优先，测试可复算
    rng: Callable[[], float] = random.random  # 仅 `jitter=True` 时使用

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError(f"max_attempts 至少为 1，收到 {self.max_attempts}")
        if self.base_seconds <= 0:
            raise ValueError(f"base_seconds 必须为正，收到 {self.base_seconds}")
        if self.max_seconds <= 0:
            raise ValueError(f"max_seconds 必须为正，收到 {self.max_seconds}")
        if self.multiplier < 1:
            raise ValueError(f"multiplier 至少为 1，收到 {self.multiplier}")
        if self.max_seconds < self.base_seconds:
            # 无效组合**不许**静默 clamp：`min(raw, max)` 会把上限反过来变成下限，
            # 第一次就按 max 睡、后续也按 max 睡 ⇒ 退避曲线畸形且**没人看得见**。
            raise ValueError(
                f"max_seconds 不得小于 base_seconds，收到 max={self.max_seconds} "
                f"< base={self.base_seconds}"
            )

    def delay_for(self, attempt: int) -> float:
        """第 `attempt` 次尝试**之后**该等多久：`min(base * multiplier ** (attempt-1), max)`。

        `attempt` 从 1 起算；`attempt >= max_attempts` ⇒ `0.0`（已用尽，不再等待）。
        """
        if attempt < 1:
            raise ValueError(f"attempt 从 1 起算，收到 {attempt}")
        if attempt >= self.max_attempts:
            return 0.0
        raw = self.base_seconds * (self.multiplier ** (attempt - 1))
        delay = min(raw, self.max_seconds)
        if self.jitter:
            # 半随机抖动：落在 [0.5·delay, delay] 区间，不会比退避本身更长。
            delay = delay * (0.5 + 0.5 * self.rng())
        return max(delay, 0.0)


DEFAULT_BACKOFF_POLICY = BackoffPolicy()


#: **生产组合根**要注入的等待策略：真等待 `time.sleep`。
#: 这里的 `time.sleep` 只被**引用**、不在导入时调用 —— 跨模块约定 §9.3 第 1 条
#: 「三个新模块内部不得直接调用 `time.sleep`」这条赞的就是"内部不偷偷睡"。
PRODUCTION_SLEEPER: Callable[[float], None] = time.sleep


def new_production_retrying_adapter(
    inner: SheetAdapter,
    *,
    policy: BackoffPolicy = DEFAULT_BACKOFF_POLICY,
    on_auth_failed: Callable[[], bool] | None = None,
    on_exhausted: Callable[[RetryDecision], None] | None = None,
    stage: SendStage = SendStage.P2,
) -> RetryingSheetAdapter:
    """生产组合根：**显式**注入 `PRODUCTION_SLEEPER`（真等待），不使用任何默认返回值。

    把它做成一个函数而不是"默认值"是有意的：默认值会让"忘了注入"这种错误**静默通过**，
    而裁定要求缺等待策略应当**被拒绝**。两个回调同样只是**透传**，不在这里替调用方选。
    """
    return RetryingSheetAdapter(
        inner,
        policy=policy,
        sleeper=PRODUCTION_SLEEPER,
        on_auth_failed=on_auth_failed,
        on_exhausted=on_exhausted,
        stage=stage,
    )


def classify(exc: Exception, stage: SendStage) -> RetryDecision:
    """§5.4 × §5.5 的**唯一**判定入口。判据顺序（顺序即契约）：

    1) `WpsTransportError` 且 `possibly_delivered=True` ⇒ `MUST_RECONCILE`；
    2) `WpsTransportError` 且 `False` 且 `evidence` 为空 ⇒ `NOT_RETRYABLE` / `EVIDENCE_MISSING`；
    3) `WpsTransportError` 且 `False` 且 `evidence` 非空 ⇒ `RETRYABLE`（仅 P2）；
    4) `WpsSyncError(AUTH_FAILED)` + **有 401 响应事实** ⇒ `RETRYABLE_AFTER_REFRESH`
       （事实阶段 P3 ∈ {P0,P3}）；**但 P1/P4 不升级** ⇒ 落
       `REASON_STAGE_NOT_RETRYABLE`；没事实 ⇒ 按自述阶段判，P2 被挡（`NO_RESPONSE_FACT`）；
    5) `WpsSyncError(RATE_LIMITED)` + **有 429 响应事实** ⇒ `RETRYABLE` + `retry_after`
       （事实阶段 P3 ∈ {P3}）；**P1/P4 不升级** ⇒ 同上；没事实 ⇒ 同上，P2 被挡
       （`NO_RESPONSE_FACT`）；
    6) 其余 `WpsSyncError` ⇒ `NOT_RETRYABLE`，`reason_code` 取错误码本身（如 `BAD_REQUEST`）；
    7) 其余异常 ⇒ `NOT_RETRYABLE` / `UNCLASSIFIED`（保守：不认识的一律不重试）。
    """
    if isinstance(exc, WpsTransportError):
        if exc.possibly_delivered:
            return RetryDecision(RetryClass.MUST_RECONCILE, REASON_POSSIBLY_DELIVERED, exc.evidence)
        if not exc.evidence.strip():
            return RetryDecision(RetryClass.NOT_RETRYABLE, REASON_EVIDENCE_MISSING, "")
        if stage in EVIDENCED_TRANSPORT_STAGES:
            return RetryDecision(RetryClass.RETRYABLE, REASON_NOT_DELIVERED_EVIDENCE, exc.evidence)
        return RetryDecision(RetryClass.NOT_RETRYABLE, REASON_STAGE_NOT_RETRYABLE, exc.evidence)

    if isinstance(exc, WpsSyncError):
        code = exc.code
        if code is ErrorCode.AUTH_FAILED:
            if factual_stage(exc, stage) in AUTH_REFRESH_STAGES:
                return RetryDecision(
                    RetryClass.RETRYABLE_AFTER_REFRESH, REASON_AUTH_FAILED, exc.detail
                )
            return RetryDecision(RetryClass.NOT_RETRYABLE, _blocked_reason(exc), exc.detail)
        if code is ErrorCode.RATE_LIMITED:
            if factual_stage(exc, stage) in RATE_LIMIT_STAGES:
                return RetryDecision(
                    RetryClass.RETRYABLE,
                    REASON_RATE_LIMITED,
                    exc.detail,
                    _retry_after_of(exc),
                )
            return RetryDecision(RetryClass.NOT_RETRYABLE, _blocked_reason(exc), exc.detail)
        return RetryDecision(RetryClass.NOT_RETRYABLE, code.value, exc.detail)

    # 不认识的异常一律不重试。此处**只**取类名，不取 `str(exc)`：
    # 陌生异常的 `str()` 可能夹带凭据原文，与 §7 的日志硬冲突。
    return RetryDecision(RetryClass.NOT_RETRYABLE, REASON_UNCLASSIFIED, type(exc).__name__)


def _blocked_reason(exc: WpsSyncError) -> str:
    """401 / 429 被挡时的理由码：**没事实** ⇒ `NO_RESPONSE_FACT`，否则才算阶段不允许。"""
    if rejection_fact_of(exc) is None:
        return REASON_NO_RESPONSE_FACT
    return REASON_STAGE_NOT_RETRYABLE


def _retry_after_of(exc: Exception) -> float | None:
    """取服务端给的等待时长。**先**看 `RejectionFact`（事实是唯一来源），再退回
    调用方挂在异常上的 `retry_after_seconds` 属性（既有口径，不改变）。

    取不到 ⇒ `None`（由退避策略决定等待）；取到负值 ⇒ `0.0`。服务端给的
    Retry-After **不擅自改写**，也不擅自加抖动。
    """
    fact = rejection_fact_of(exc)
    if fact is not None and fact.retry_after_seconds is not None:
        return float(fact.retry_after_seconds) if fact.retry_after_seconds >= 0 else 0.0
    raw = getattr(exc, "retry_after_seconds", None)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if raw >= 0 else 0.0


def run_with_retry(
    fn: Callable[[], _T],
    *,
    stage: SendStage,
    sleeper: Callable[[float], None],
    policy: BackoffPolicy = DEFAULT_BACKOFF_POLICY,
    on_auth_failed: Callable[[], bool] | None = None,
    on_exhausted: Callable[[RetryDecision], None] | None = None,
) -> _T:
    """按 `policy` 最多尝试 `policy.max_attempts` 次（**含首次**）执行 `fn`。

    * `MUST_RECONCILE` / `NOT_RETRYABLE` ⇒ **立即原样重抛**，不消耗后续尝试；
    * 用尽 ⇒ 最后一次异常**原样**抛给编排（编排据此走 §5.4 分派，装饰器不得吞）；
    * `RETRYABLE_AFTER_REFRESH` ⇒ 调 `on_auth_failed()`；返回 `True` 才再试，
      且**只允许一次**（§5.4：「续期后重试一次；续期失败 ⇒ 不重试」）；
    * 等待时长：异常自带 `retry_after_seconds` 时用它，否则用 `policy.delay_for`。

    `sleeper` **必填**：缺等待策略 ⇒ `TypeError`（构造签名层拒绝），绝不存在
    "算出了延时但没等待就继续发送"的分支（复核方裁定 T02-2）。
    """
    attempts = 0
    refreshed = False
    while True:
        attempts += 1
        try:
            return fn()
        # 故意兜住 Exception：能不能重试由 classify 判定，不在这里挑错误名。
        except Exception as exc:
            decision = classify(exc, stage)

            if decision.klass is RetryClass.RETRYABLE_AFTER_REFRESH:
                if refreshed or on_auth_failed is None:
                    raise
                try:
                    ok = on_auth_failed()
                except Exception:  # 续期自己炸了 ⇒ 等同续期失败
                    ok = False
                if not ok:
                    raise
                refreshed = True
                # 续期已经花掉一次往返，不再叠加退避等待，直接再试一次。
                continue

            if decision.klass is not RetryClass.RETRYABLE:
                raise

            if attempts >= policy.max_attempts:
                if on_exhausted is not None:
                    on_exhausted(decision)
                raise

            delay = decision.retry_after_seconds
            if delay is None:
                delay = policy.delay_for(attempts)
            sleeper(max(delay, 0.0))


class RetryingSheetAdapter:
    """`SheetAdapter` 装饰器：**只对写方法**套重试（§5.4 只定义发送阶段）。

    `find_rows` / `list_worksheets` **不套**重试：回读失败要如实转 `UNRESOLVED` /
    `VERIFY_FAILED`，靠重试掩盖会把「未写入」读成「已写入」。
    """

    def __init__(
        self,
        inner: SheetAdapter,
        *,
        sleeper: Callable[[float], None],
        policy: BackoffPolicy = DEFAULT_BACKOFF_POLICY,
        # 两个回调都**必须显式透传**：写方法走的是装饰器路径，透传漏一个 ⇒
        # `run_with_retry` 里那个回调在真实接线上就是死代码（C-2）。
        on_auth_failed: Callable[[], bool] | None = None,
        on_exhausted: Callable[[RetryDecision], None] | None = None,
        # 默认 `P2` 只对**运输层**错误有效（`EVIDENCED_TRANSPORT_STAGES` 只放行 P2）：
        # 写请求确实处在"发送中" ⇒ 「有证据未送达」这一判定用得上。
        # 对 401 / 429：自述阶段在 P0 / P2 / P3 之间**不影响**判定（`factual_stage`
        # 一律把挂了事实的抬到 P3）；**但自述 P1 / P4 会挡住它们**
        # （`NON_ESCALATING_STAGES`，事实抬不动这两个阶段）。
        # 所以本默认值的准确含义是「运输层自述阶段」+「P1/P4 闸门」，
        # 不是「重试窗口开关」。
        stage: SendStage = SendStage.P2,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._sleeper = sleeper
        self._on_auth_failed = on_auth_failed
        self._on_exhausted = on_exhausted
        self._stage = stage

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        """列举：**不**套重试（它不是 §5.4 的发送阶段）。"""
        return self._inner.list_worksheets(file_id)

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        """回读：**不**套重试 —— 靠重试掩盖会把「未写入」读成「已写入」。"""
        return self._inner.find_rows(file_id, sheet_id, locator)

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """追加：套重试（阶段取 `self._stage`，默认 `P2` 发送中）。"""
        return run_with_retry(
            lambda: self._inner.append_rows(file_id, sheet_id, rows),
            stage=self._stage,
            policy=self._policy,
            sleeper=self._sleeper,
            on_auth_failed=self._on_auth_failed,
            on_exhausted=self._on_exhausted,
        )

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        """按稳定行键更新：套重试（阶段取 `self._stage`，默认 `P2` 发送中）。"""
        return run_with_retry(
            lambda: self._inner.update_rows(file_id, sheet_id, row_key, rows),
            stage=self._stage,
            policy=self._policy,
            sleeper=self._sleeper,
            on_auth_failed=self._on_auth_failed,
            on_exhausted=self._on_exhausted,
        )
