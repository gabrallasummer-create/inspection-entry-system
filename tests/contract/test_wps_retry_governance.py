"""M5-a 阶段 3 / T02：重试判定的**治理**用例（范围 §5.4、§5.5；设计稿 §3.3 / §9.3）。

为什么不放在既有的 `tests/contract/test_wps_retry_and_errors.py`
-------------------------------------------------------------
那份文件是**阶段 2** 的产物，它的口径是「本段无重试」：断言"没有第二次写请求"。
阶段 3 把重试做了出来，两条口径**相反**的结论若写在同一个文件里会互相遮蔽 ⇒ 本文件
独立承载"有证据才重试 / possibly_delivered 一律先对账 / 装饰器不得吞异常"。

命中 §12 的这些条目：

* `C3-12` 有明确证据未执行 ⇒ 可重试（同一 `operation_key`）
* `C3-13` `5xx` **不得**靠错误名触发三次发送
* `C3-11`（部分）/ `C3-15` 阶段 3 才谈得上：退避序列可注入、可复算
* `§5.4` 「461/429/未知异常」的阶段窗口（**原先的偏离已按裁定收回**，见下）

偏离已经收敛，不再是「待裁定」
--------------------------
2026-10-10 复核方裁定 T02-1 / T02-2 已经下达，本文件按**裁定口径**重写：

* 放弃了无事实依据的 P2 放宽 ⇒ `AUTH_REFRESH_STAGES = {P0,P3}`、
  `RATE_LIMIT_STAGES = {P3}`（就是 §5.4 逐行抄下来的那两行）；
* 401 / 429 的判定改用**可信错误事实**（`factual_stage`）：拿到这两个码就意味着
  **确实收到了拒绝响应** ⇒ 事实阶段恒为 P3，**不看**调用方自述的 `stage`；
* `sleeper` **必填**：缺等待策略 ⇒ 构造即 `TypeError`，不存在"算出了延时却没等
  就继续发送"的分支（原 `_no_sleep` 默认已删除）；
* `BackoffPolicy` 新增 `max_seconds >= base_seconds`：无效组合**抛错**，不许静默 clamp。

既有用例转红一律**按裁定改断言**，不得反过来削弱实现去迁就断言。
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Sequence

import pytest

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsSyncError,
    WpsTransportError,
)
from src.adapters.wps.ports import WriteReceipt
from src.adapters.wps.retry import (
    AUTH_REFRESH_STAGES,
    EVIDENCED_TRANSPORT_STAGES,
    NON_ESCALATING_STAGES,
    PRODUCTION_SLEEPER,
    RATE_LIMIT_STAGES,
    REASON_AUTH_FAILED,
    REASON_EVIDENCE_MISSING,
    REASON_NO_RESPONSE_FACT,
    REASON_NOT_DELIVERED_EVIDENCE,
    REASON_POSSIBLY_DELIVERED,
    REASON_RATE_LIMITED,
    REASON_STAGE_NOT_RETRYABLE,
    REASON_UNCLASSIFIED,
    REJECTED_RESPONSE_STATUS,
    REJECTION_FACT_ATTR,
    BackoffPolicy,
    RejectionFact,
    RetryClass,
    RetryDecision,
    RetryingSheetAdapter,
    SendStage,
    attach_rejection_fact,
    classify,
    factual_stage,
    new_production_retrying_adapter,
    new_rejected_response,
    rejection_fact_of,
    run_with_retry,
)

FILE_ID = "file-aaa"
SHEET_ID = "sheet-1"
# 一条**凭据原文**：特意让它出现在陌生异常的 str() 里，用来证明 reason/evidence 不取它。
SECRET_IN_MESSAGE = "AppSecret-super-secret-inside-exception"


def _explicit_no_wait(_seconds: float) -> None:
    """测试**显式**选择的「不等待」替身。

    它与被删掉的 `_no_sleep` 默认值不是一回事：这里是**调用方自己的决定**（写在这里、
    一眼可见、可随时换成记录型序列），而实现侧不再提供"不写就有了"的默认等待策略 ——
    裁定 T02-2 禁的正是后者。
    """


class _SecretLeakingError(RuntimeError):
    """`str()` 里夹带凭据的陌生异常（用来验证第 7 条判据只取类名）。"""

    def __str__(self) -> str:
        return f"connect failed for {SECRET_IN_MESSAGE}"


class _CountingAdapter:
    """最小的 `SheetAdapter` 替身：记录调用次数，按脚本抛错。

    不接真实服务、不用 socket，也不读任何状态文件 —— 断言只看调用计数与异常 identity。
    """

    def __init__(self, failures: Sequence[Exception] = ()) -> None:
        self._failures = list(failures)
        self.append_calls = 0
        self.update_calls = 0
        self.find_calls = 0
        self.list_calls = 0

    def _maybe_raise(self) -> None:
        if self._failures:
            raise self._failures.pop(0)

    def list_worksheets(self, file_id: str) -> tuple:
        self.list_calls += 1
        self._maybe_raise()
        return ()

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple:
        self.find_calls += 1
        self._maybe_raise()
        return ()

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self.append_calls += 1
        self._maybe_raise()
        return WriteReceipt(
            via="mock",
            sheet_id=sheet_id,
            target_locator="A2:B2",
            written_values=("v",),
            payload_digest="d",
        )

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self.update_calls += 1
        self._maybe_raise()
        return WriteReceipt(
            via="mock",
            sheet_id=sheet_id,
            target_locator="A2:B2",
            written_values=("v",),
            payload_digest="d",
            row_key=row_key,
        )


def _transport(*, delivered: bool, evidence: str) -> WpsTransportError:
    return WpsTransportError(TransportCode.TIMEOUT, possibly_delivered=delivered, evidence=evidence)


# ------------------------------------------------------------------ 判据 1


@pytest.mark.parametrize("stage", list(SendStage))
def test_classify_possibly_delivered_is_must_reconcile_at_every_stage(stage: SendStage) -> None:
    """判据 1：`possibly_delivered=True` 在**任何阶段**都 ⇒ `MUST_RECONCILE`。

    它的 `evidence` 要原样带着（对账要用），且**不带** `retry_after`。
    """
    decision = classify(_transport(delivered=True, evidence="请求体已发出"), stage)

    assert decision.klass is RetryClass.MUST_RECONCILE
    assert decision.reason_code == REASON_POSSIBLY_DELIVERED
    assert decision.evidence == "请求体已发出"
    assert decision.retry_after_seconds is None


def test_run_with_retry_does_not_retry_when_it_must_reconcile() -> None:
    """`5xx` / 超时的名字**不构成**重试依据：一次就抛出，sleeper 一次都不许被调用。"""
    boom = _transport(delivered=True, evidence="请求体已发出但结果未知")
    calls: list[float] = []
    attempts = 0

    def fn() -> int:
        nonlocal attempts
        attempts += 1
        raise boom

    with pytest.raises(WpsTransportError) as caught:
        run_with_retry(fn, stage=SendStage.P2, sleeper=calls.append)

    assert caught.value is boom, "MUST_RECONCILE 必须**原样**重抛（§9.3 第 5 条）"
    assert attempts == 1, f"possibly_delivered=True 的一次尝试后不得再试，实际 {attempts}"
    assert calls == [], f"不得发生退避等待，实际 {calls}"


# ------------------------------------------------------------------ 判据 2


def test_classify_false_without_evidence_is_not_retryable() -> None:
    """判据 2：`False` 但**没有证据** ⇒ 不可重试（「大概没送达」不算证据）。"""
    decision = classify(_transport(delivered=False, evidence="   "), SendStage.P2)

    assert decision.klass is RetryClass.NOT_RETRYABLE
    assert decision.reason_code == REASON_EVIDENCE_MISSING
    assert decision.evidence == "", "缺证据时不得把空串以外的东西塞进 evidence"


# ------------------------------------------------------------------ 判据 3


def test_classify_evidenced_transport_is_retryable_only_at_p2() -> None:
    """判据 3：有证据未送达 ⇒ 可重试，**且只**在 P2（§5.4 明写在 P2 行）。"""
    evidenced = _transport(delivered=False, evidence="connect refused: ECONNREFUSED")

    assert classify(evidenced, SendStage.P2).klass is RetryClass.RETRYABLE
    assert classify(evidenced, SendStage.P2).reason_code == REASON_NOT_DELIVERED_EVIDENCE
    assert frozenset({SendStage.P2}) == EVIDENCED_TRANSPORT_STAGES

    for stage in (SendStage.P0, SendStage.P1, SendStage.P3, SendStage.P4):
        decision = classify(evidenced, stage)
        assert decision.klass is RetryClass.NOT_RETRYABLE, f"{stage} 不该允许重试"
        assert decision.reason_code == REASON_STAGE_NOT_RETRYABLE, f"{stage} 的理由码也不许含糊"


# -------------------------------------------- 判据 4 / 5（**已按裁定 T02-1 落地**）


def test_classify_auth_failed_window_is_p0_p3_after_the_ruling() -> None:
    """裁定 T02-1 落地：401 窗口 = `{P0,P3}`，**不含 P2**（§5.4 授权的就是这两行）。

    P2 原先是靠"写方法自述 P2 ⇒ 顺手带上"混进窗口的，那是没有事实依据的放宽，已收回。

    **复核方补齐单追加**：窗口收窄之后，P2 想拿到「401 续期后重试」**必须出示 401 事实**；
    只有 `AUTH_FAILED` 这个名字的裸异常拿不到（`errors.py` 自己写着那只是命名）。
    """
    bare_auth = WpsSyncError(ErrorCode.AUTH_FAILED, "token expired")
    rejected_401 = new_rejected_response(status_code=401, evidence="boundary:HTTP 401")

    assert frozenset({SendStage.P0, SendStage.P3}) == AUTH_REFRESH_STAGES
    assert SendStage.P2 not in AUTH_REFRESH_STAGES, "P2 行没有 §5.4 的 AUTH 授权，不得放开"

    # 反向：只有名字、没有拒绝响应事实 ⇒ 只传递自述 ⇒ 自述 P2 落在窗口外。
    bare = classify(bare_auth, SendStage.P2)
    assert bare.klass is RetryClass.NOT_RETRYABLE
    assert bare.reason_code == REASON_NO_RESPONSE_FACT

    # 正向：边界出示 401 事实 ⇒ 事实阶段 P3 ⇒ 落在 `{P0,P3}` 窗口内。
    assert factual_stage(rejected_401, SendStage.P2) is SendStage.P3
    assert classify(rejected_401, SendStage.P2).reason_code == REASON_AUTH_FAILED


def test_classify_rate_limited_window_is_p3_after_the_ruling() -> None:
    """裁定 T02-1 落地：429 窗口 = `{P3}` —— §5.4 **只**在 P3 行了「按 Retry-After 退避」。

    **复核方补齐单追加**：同理，P2 想拿到「按 Retry-After 退避」必须出示 429 事实。
    """
    bare_rate = WpsSyncError(ErrorCode.RATE_LIMITED, "slow down")
    rejected_429 = new_rejected_response(status_code=429, evidence="boundary:HTTP 429")

    assert frozenset({SendStage.P3}) == RATE_LIMIT_STAGES
    assert SendStage.P2 not in RATE_LIMIT_STAGES, "P2 行没有 §5.4 的 429 授权，不得放开"

    bare = classify(bare_rate, SendStage.P2)
    assert bare.klass is RetryClass.NOT_RETRYABLE
    assert bare.reason_code == REASON_NO_RESPONSE_FACT

    assert factual_stage(rejected_429, SendStage.P2) is SendStage.P3
    assert classify(rejected_429, SendStage.P2).reason_code == REASON_RATE_LIMITED


def test_rejection_fact_not_the_error_name_decides_the_stage() -> None:
    """**按可信错误事实判阶段**：决定阶段的是 `RejectionFact`，**不是**错误码的名字。

    正向：边界出示 401 / 429 事实 ⇒ 事实阶段 P3，自述什么都改不动（P2 也不影响）
    —— **P1 / P4 除外**：这是**双判据**的第二半（操作阶段约束）压住事实，不升级。
    反向：同样是 `AUTH_FAILED` / `RATE_LIMITED`，**裸**异常（只有名字）⇒ 只传递自述 ⇒
    P2 落空。运输层错误没有这层事实 ⇒ 同样只传递自述。
    """
    rejected_401 = new_rejected_response(status_code=401, evidence="boundary:HTTP 401")
    rejected_429 = new_rejected_response(status_code=429, evidence="boundary:HTTP 429")
    bare_auth = WpsSyncError(ErrorCode.AUTH_FAILED, "token expired")
    bare_rate = WpsSyncError(ErrorCode.RATE_LIMITED, "slow down")
    evidenced = _transport(delivered=False, evidence="connect refused: ECONNREFUSED")

    assert frozenset({401, 429}) == REJECTED_RESPONSE_STATUS

    for exc, expected_reason in (
        (rejected_401, REASON_AUTH_FAILED),
        (rejected_429, REASON_RATE_LIMITED),
    ):
        for stage in SendStage:
            if stage in NON_ESCALATING_STAGES:
                # 双判据第二半：P1/P4 上"收到写调用的拒绝响应"自相矛盾 ⇒ 事实抬不动
                assert factual_stage(exc, stage) is stage, f"{stage} 竟被事实抬成 P3"
                blocked = classify(exc, stage)
                assert blocked.klass is RetryClass.NOT_RETRYABLE
                assert blocked.reason_code == REASON_STAGE_NOT_RETRYABLE
                continue
            assert factual_stage(exc, stage) is SendStage.P3, f"{stage} 也改不动事实"
            decision = classify(exc, stage)
            assert decision.klass in {
                RetryClass.RETRYABLE_AFTER_REFRESH,
                RetryClass.RETRYABLE,
            }, f"{stage} 竟按自述阶段判了 {decision.reason_code}"
            assert decision.reason_code == expected_reason

    for exc in (bare_auth, bare_rate, evidenced):
        for stage in SendStage:
            assert factual_stage(exc, stage) is stage, "没有事实 ⇒ 只传递自述（未知不猜）"
    assert classify(bare_auth, SendStage.P2).reason_code == REASON_NO_RESPONSE_FACT
    assert classify(bare_rate, SendStage.P2).reason_code == REASON_NO_RESPONSE_FACT


def test_rejection_fact_round_trip_and_type_safety() -> None:
    """事实的挂/读：挂上去读回来是**同一个**对象；挂了别的东西 ⇒ 当没有。"""
    exc = WpsSyncError(ErrorCode.AUTH_FAILED, "token expired")

    assert rejection_fact_of(exc) is None, "裸异常没有事实"

    fact = RejectionFact(status_code=401, retry_after_seconds=2.0, evidence="boundary:HTTP 401")
    assert attach_rejection_fact(exc, fact) is exc, "返回同一个异常（便于 raise attach(...)）"
    assert rejection_fact_of(exc) is fact

    exc.__dict__[REJECTION_FACT_ATTR] = "not-a-fact"
    assert rejection_fact_of(exc) is None, "挂了别的类型 ⇒ 当没有（不许猜）"


def test_classify_rate_limited_honours_the_server_provided_retry_after() -> None:
    """服务端给的 `Retry-After` **不擅自改写**：取到就用，负值归零，非数值取不到。"""
    positive = WpsSyncError(ErrorCode.RATE_LIMITED, "slow down")
    positive.retry_after_seconds = 3.5
    assert classify(positive, SendStage.P3).retry_after_seconds == 3.5

    negative = WpsSyncError(ErrorCode.RATE_LIMITED, "slow down")
    negative.retry_after_seconds = -1
    assert classify(negative, SendStage.P3).retry_after_seconds == 0.0

    unreadable = WpsSyncError(ErrorCode.RATE_LIMITED, "slow down")
    unreadable.retry_after_seconds = "soon"
    assert classify(unreadable, SendStage.P3).retry_after_seconds is None

    truthy = WpsSyncError(ErrorCode.RATE_LIMITED, "slow down")
    truthy.retry_after_seconds = True
    assert classify(truthy, SendStage.P3).retry_after_seconds is None, "bool 不是数值，不许当秒数用"


# ------------------------------------------------------------------ 判据 6 / 判据 7


def test_classify_other_sync_errors_carry_their_own_code() -> None:
    """判据 6：`400` / `403` 等 ⇒ 不可重试，且 `reason_code` 就是错误码本身。"""
    for code in (ErrorCode.BAD_REQUEST, ErrorCode.PERMISSION_DENIED, ErrorCode.WORKSHEET_NOT_FOUND):
        decision = classify(WpsSyncError(code, "被拒绝"), SendStage.P3)
        assert decision.klass is RetryClass.NOT_RETRYABLE
        assert decision.reason_code == code.value, "理由码严禁改写，否则编排分派会认错"


def test_classify_unknown_exception_uses_only_the_type_name() -> None:
    """判据 7：陌生异常只取 `type(exc).__name__`，**不**取 `str(exc)`。

    理由写在实现里也写在§7：陌生异常的 `str()` 可能夹带凭据原文。
    """
    decision = classify(_SecretLeakingError(), SendStage.P2)

    assert decision.klass is RetryClass.NOT_RETRYABLE
    assert decision.reason_code == REASON_UNCLASSIFIED
    assert decision.evidence == "_SecretLeakingError"
    assert SECRET_IN_MESSAGE not in decision.evidence, "取了 str(exc) ⇒ 凭据进了 evidence"
    assert SECRET_IN_MESSAGE not in str(decision), "凭据经 RetryDecision 泄漏（§7 硬约束）"


# ------------------------------------------------------------------ 退避序列


def test_backoff_policy_is_deterministic_and_validated() -> None:
    """退避：第一次含在内里 ⇒ 最多 3 次、退避 2 次；越界入参当场 `ValueError`。"""
    policy = BackoffPolicy(max_attempts=3, base_seconds=0.5, max_seconds=8.0, multiplier=2.0)

    assert (policy.delay_for(1), policy.delay_for(2)) == (0.5, 1.0)
    assert policy.delay_for(3) == 0.0, "attempt >= max_attempts ⇒ 不再等待（本系统选择）"

    capped = BackoffPolicy(max_attempts=9, base_seconds=1.0, max_seconds=4.0, multiplier=8.0)
    assert capped.delay_for(5) == 4.0, "上限必须封顶"

    with pytest.raises(ValueError):
        BackoffPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        BackoffPolicy(base_seconds=0)
    with pytest.raises(ValueError):
        BackoffPolicy(max_seconds=0)
    with pytest.raises(ValueError):
        BackoffPolicy(multiplier=0.5)
    with pytest.raises(ValueError):
        policy.delay_for(0)


def test_backoff_policy_rejects_max_smaller_than_base_without_clamping() -> None:
    """`max_seconds < base_seconds` 是**无效组合**，必须**抛错**，不许静默 clamp。

    静默 clamp 的样子是：这种组合被 `min(raw, max)` 悄悄改写 ⇒ 第一次就按上限睡、
    之后也不增长，退避曲线畸形且**没人看得见**（T01 裁定同样要求"不让无效组合默默运行"）。
    """
    with pytest.raises(ValueError, match="max_seconds 不得小于 base_seconds"):
        BackoffPolicy(base_seconds=8.0, max_seconds=0.5)

    # 边界：相等是合法组合（第一次就按上限睡，这是显式选择而不是畸形组合）。
    equal = BackoffPolicy(max_attempts=3, base_seconds=2.0, max_seconds=2.0, multiplier=4.0)
    assert (equal.delay_for(1), equal.delay_for(2)) == (2.0, 2.0)

    # 有了这条校验 ⇒ 上限**永远** ≥ 基数 ⇒ delay 至少不小于第一次的值不会反向变小。
    policy = BackoffPolicy(max_attempts=5, base_seconds=0.5, max_seconds=8.0, multiplier=2.0)
    delays = [policy.delay_for(i) for i in range(1, 5)]
    assert delays == [0.5, 1.0, 2.0, 4.0], f"退避序列必须单调不降直到封顶，实际 {delays}"


def test_backoff_jitter_is_injectable_and_bounded() -> None:
    """抖动只在显式开启时生效，且落在 `[0.5·delay, delay]` —— 注入 `rng` 即可复算。"""
    policy = BackoffPolicy(base_seconds=2.0, jitter=True, rng=lambda: 0.25)
    assert policy.delay_for(1) == pytest.approx(2.0 * (0.5 + 0.5 * 0.25))
    assert policy.delay_for(1) <= 2.0, "抖动不得让等待比退避本身更长"


def test_run_with_retry_backoff_sequence_is_assertable() -> None:
    """有证据的假 adjacency ⇒ 退避序列可被记录型 sleeper 逐项断言。**不真睡**。"""
    sleeps: list[float] = []
    attempts = 0
    boom = _transport(delivered=False, evidence="connect refused: ECONNREFUSED")

    def fn() -> None:
        nonlocal attempts
        attempts += 1
        raise boom

    with pytest.raises(WpsTransportError):
        run_with_retry(
            fn,
            stage=SendStage.P2,
            policy=BackoffPolicy(max_attempts=4),
            sleeper=sleeps.append,
        )

    assert attempts == 4, "最多 4 次**含首次**（本系统选择，不是平台要求）"
    assert sleeps == [0.5, 1.0, 2.0], f"退避序列应可复算，实际 {sleeps}"


def test_run_with_retry_prefers_retry_after_over_policy_delay() -> None:
    """边界出示的 `Retry-After` 优先于策略退避（服务端说多久就多久）。

    **复核方补齐单**：429 事实由边界（`new_rejected_response`）出示，事实上的
    `retry_after_seconds` 是唯一来源；自述 P2 靠 429 事实升到事实阶段 P3 才进得来。
    """
    sleeps: list[float] = []
    attempts = 0
    limited = new_rejected_response(
        status_code=429,
        detail="slow down",
        retry_after_seconds=1.25,
        evidence="boundary:HTTP 429 + Retry-After",
    )

    def fn() -> None:
        nonlocal attempts
        attempts += 1
        raise limited

    with pytest.raises(WpsSyncError):
        run_with_retry(
            fn,
            stage=SendStage.P2,
            policy=BackoffPolicy(max_attempts=3, base_seconds=0.5),
            sleeper=sleeps.append,
        )

    assert attempts == 3
    assert sleeps == [1.25, 1.25], f"应当用服务端的 Retry-After，实际 {sleeps}"


def test_run_with_retry_reports_exhaustion_once() -> None:
    """用尽 ⇒ 回调只一次，最后一次异常**原样**抛给编排（装饰器不得吞、不得改码）。"""
    seen: list[RetryDecision] = []
    sleeps: list[float] = []
    boom = _transport(delivered=False, evidence="connect refused")

    def fn() -> None:
        raise boom

    with pytest.raises(WpsTransportError) as caught:
        run_with_retry(
            fn,
            stage=SendStage.P2,
            policy=BackoffPolicy(max_attempts=2),
            sleeper=sleeps.append,
            on_exhausted=seen.append,
        )

    assert caught.value is boom
    assert len(seen) == 1, f"on_exhausted 只应被调用一次，实际 {len(seen)}"
    assert seen[0].klass is RetryClass.RETRYABLE
    assert seen[0].reason_code == REASON_NOT_DELIVERED_EVIDENCE
    assert sleeps == [0.5], f"两次尝试之间确实等了一次（不是算出来就丢掉），实际 {sleeps}"


def test_wrapper_reports_exhaustion_once_on_the_write_path() -> None:
    """装饰器必须把 `on_exhausted` **透传**给写路径。

    `RetryDecision` 在裸函数路径上会被回调（前一条用例），但真实接线走的是装饰器；
    装饰器透传漏了 ⇒ `run_with_retry` 里那个回调就是**死代码**（编排收不到用尽信号）。
    """
    seen: list[RetryDecision] = []
    sleeps: list[float] = []
    boom = _transport(delivered=False, evidence="connect refused: ECONNREFUSED")
    inner = _CountingAdapter([boom, boom])

    wrapper = RetryingSheetAdapter(
        inner,
        policy=BackoffPolicy(max_attempts=2),
        sleeper=sleeps.append,
        on_exhausted=seen.append,
    )

    with pytest.raises(WpsTransportError) as caught:
        wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])

    assert caught.value is boom, "用尽 ⇒ 最后一次异常原样抛给编排"
    assert inner.append_calls == 2, f"用尽前只应有 2 次真实写请求，实际 {inner.append_calls}"
    assert len(seen) == 1, f"装饰器路径的 on_exhausted 只应一次，实际 {len(seen)}"
    assert seen[0].klass is RetryClass.RETRYABLE
    assert seen[0].reason_code == REASON_NOT_DELIVERED_EVIDENCE
    assert sleeps == [0.5], f"两次真实尝试之间确实等了一次，实际 {sleeps}"


# ------------------------------------------------------------------ 401：续期后仅一次


def test_run_with_retry_refreshes_once_then_stops() -> None:
    """401 ⇒ 调一次续期；续期成功 ⇒ **仅**再试一次；第二次还是 401 ⇒ 抛出。

    **复核方补齐单**：401 必须由边界出示（`new_rejected_response`）。只有
    `AUTH_FAILED` 名字的裸异常在自述 P2 上直接被拦（`NO_RESPONSE_FACT`），
    根本走不到续期路径。
    """
    auth = new_rejected_response(status_code=401, detail="token expired")
    attempts = 0
    refreshes = 0

    def fn() -> None:
        nonlocal attempts
        attempts += 1
        raise auth

    def refresh() -> bool:
        nonlocal refreshes
        refreshes += 1
        return True

    with pytest.raises(WpsSyncError) as caught:
        run_with_retry(
            fn,
            stage=SendStage.P2,
            sleeper=lambda _s: pytest.fail("续期路径不该叠加退避等待"),
            on_auth_failed=refresh,
        )

    assert caught.value is auth
    assert attempts == 2, f"续期后只重试一次 ⇒ 共 2 次尝试，实际 {attempts}"
    assert refreshes == 1, f"续期回调只应一次，实际 {refreshes}"


def test_run_with_retry_returns_the_value_of_the_retry_after_refresh() -> None:
    """401 ⇒ 续期 ⇒ **再试一次**；这一次成功了就得把结果原样返回（§5.4 P3 行的正向）。

    只测「第二次仍失败就抛出」是不够的：把 `continue` 摘掉之后，第二次**根本不会发起**，
    而那条负向用例照样是绿的（它只关心抛没抛）。这条用例把正向结果钉住。

    **复核方补齐单**：同样要求边界出示 401 事实（理由见上一条）。
    """
    auth = new_rejected_response(status_code=401, detail="token expired")
    attempts = 0
    refreshes = 0
    sent = object()

    def fn() -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise auth
        return sent

    def refresh() -> bool:
        nonlocal refreshes
        refreshes += 1
        return True

    got = run_with_retry(
        fn,
        stage=SendStage.P2,
        sleeper=lambda _s: pytest.fail("续期路径不该叠加退避等待"),
        on_auth_failed=refresh,
    )

    assert got is sent, "续期后的那次重试成功 ⇒  receipts 原样返回，不得吞掉"
    assert attempts == 2, f"续期后只重试一次 ⇒ 共 2 次尝试，实际 {attempts}"
    assert refreshes == 1, f"续期回调只应一次，实际 {refreshes}"


def test_run_with_retry_does_not_retry_when_refresh_fails() -> None:
    """续期失败 ⇒ 不重试（§5.4 P3 行）；续期回调自己炸了同理。

    **复核方补齐单**：必须出示 401 事实。用裸 `AUTH_FAILED` 的话，自述 P2 会被
    `NO_RESPONSE_FACT` 直接拦下 ⇒ `attempts == 1` **恒绿**，这条用例就变成假绿——
    它压根没走到续期分支，测不出"续期失败不重试"。
    """
    auth = new_rejected_response(status_code=401, detail="token expired")

    attempts = 0
    sleeps: list[float] = []

    def counting() -> None:
        nonlocal attempts
        attempts += 1
        raise auth

    with pytest.raises(WpsSyncError):
        run_with_retry(
            counting,
            stage=SendStage.P2,
            sleeper=sleeps.append,
            on_auth_failed=lambda: False,
        )
    assert attempts == 1, "续期失败 ⇒ 立刻抛出，不得再试"

    attempts = 0
    with pytest.raises(WpsSyncError):
        run_with_retry(
            counting,
            stage=SendStage.P2,
            sleeper=sleeps.append,
            on_auth_failed=lambda: (_ for _ in ()).throw(RuntimeError("refresh blew up")),
        )
    assert attempts == 1, "续期自己炸了 ⇒ 等同续期失败"

    attempts = 0
    with pytest.raises(WpsSyncError):
        run_with_retry(counting, stage=SendStage.P2, sleeper=sleeps.append, on_auth_failed=None)
    assert attempts == 1, "没接续期回调 ⇒ 一次就抛，不得假装重试"

    assert sleeps == [], f"续期失败路径不得发生任何退避等待，实际 {sleeps}"


# ------------------------------------------------------------------ 装饰器：不得绕过 / 不得吞


def test_wrapper_does_not_retry_reads() -> None:
    """回读/列举**不**套重试：靠重试掩盖会把「未写入」读成「已写入」（§9.3 第 6 条）。"""
    inner = _CountingAdapter(())
    wrapper = RetryingSheetAdapter(
        inner, policy=BackoffPolicy(max_attempts=5), sleeper=_explicit_no_wait
    )

    inner._failures = [_transport(delivered=False, evidence="connect refused")]
    with pytest.raises(WpsTransportError):
        wrapper.find_rows(FILE_ID, SHEET_ID, "A1:B2")
    assert inner.find_calls == 1, f"回读失败不得重试，实际调用 {inner.find_calls} 次"

    inner._failures = [_transport(delivered=False, evidence="connect refused")]
    with pytest.raises(WpsTransportError):
        wrapper.list_worksheets(FILE_ID)
    assert inner.list_calls == 1, f"列举失败不得重试，实际调用 {inner.list_calls} 次"


def test_wrapper_retries_only_writes_and_reuses_evidenced_transport() -> None:
    """写方法才套重试：两次失败后第三次成功 ⇒ 共 3 次**真实**写请求。"""
    boom = _transport(delivered=False, evidence="connect refused: ECONNREFUSED")
    inner = _CountingAdapter([boom, boom])
    wrapper = RetryingSheetAdapter(
        inner,
        policy=BackoffPolicy(max_attempts=3),
        sleeper=lambda _s: None,
    )

    receipt = wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])
    assert receipt.via == "mock"
    assert inner.append_calls == 3, f"最多 3 次含首次，实际 {inner.append_calls}"


def test_wrapper_never_resends_when_the_claim_was_taken_over() -> None:
    """接管/陈旧凭据 ⇒ `NOT_RETRYABLE` ⇒ **一次尝试**，绝不补发。

    装饰器层能钉住的性质是"这类错误不得触发第二次写请求"；真正"谁有权发送"的硬依据是
    阶段 2 的认领 CAS 与 `mark_sent` 的 `claim_kind` WHERE，本用例**不替代**它们。
    """
    for code in (ErrorCode.CONFLICTED_IN_FLIGHT, ErrorCode.STALE_CLAIM_TOKEN):
        inner = _CountingAdapter([WpsSyncError(code, "已被接管")])
        wrapper = RetryingSheetAdapter(
            inner, policy=BackoffPolicy(max_attempts=5), sleeper=_explicit_no_wait
        )
        with pytest.raises(WpsSyncError) as caught:
            wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])
        assert caught.value.code is code
        assert inner.append_calls == 1, f"{code} 触发了第二次写请求：{inner.append_calls}"


def test_wrapper_propagates_possibly_delivered_unchanged() -> None:
    """`possibly_delivered=True` ⇒ 装饰器**不得**吞掉它、也不得改它的码（§9.3 第 5 条）。"""
    boom = _transport(delivered=True, evidence="请求体已发出")
    inner = _CountingAdapter([boom])
    wrapper = RetryingSheetAdapter(
        inner, policy=BackoffPolicy(max_attempts=5), sleeper=_explicit_no_wait
    )

    with pytest.raises(WpsTransportError) as caught:
        wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])

    assert caught.value is boom
    assert caught.value.transport_code is TransportCode.TIMEOUT
    assert caught.value.possibly_delivered is True
    assert inner.append_calls == 1, "possibly_delivered=True ⇒ 一次也不得多发"


def test_wrapper_update_rows_reuses_the_same_governance() -> None:
    """`update_rows` 与 `append_rows` 走同一套治理（不是只治理了一半）。"""
    boom = _transport(delivered=False, evidence="connect refused")
    inner = _CountingAdapter([boom])
    wrapper = RetryingSheetAdapter(
        inner, policy=BackoffPolicy(max_attempts=3), sleeper=_explicit_no_wait
    )

    receipt = wrapper.update_rows(FILE_ID, SHEET_ID, "row-key-1", [["a"]])
    assert receipt.row_key == "row-key-1"
    assert inner.update_calls == 2


# ------------------------------------------------- 等待策略：缺失即拒绝（裁定 T02-2）


def test_sleeper_has_no_default_at_every_injection_point() -> None:
    """`sleeper` 在两个注入点上**都没有默认值** ⇒ 缺策略时构造不成立（不是悄悄跑）。"""
    for target in (run_with_retry, RetryingSheetAdapter.__init__):
        param = inspect.signature(target).parameters["sleeper"]
        assert param.default is inspect.Parameter.empty, f"{target} 的 sleeper 竟有默认值"
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, "必须是显式具名注入"


def test_wait_happens_before_the_next_external_call() -> None:
    """裁定点名第 ① 条：等待**先于**下一次外部调用，顺序必须**可观测**。

    把两者写进同一个事件列表 ⇒ "先记了调用才去睡"这种顺序错乱会立刻红。
    """
    events: list[str] = []
    attempts = 0
    boom = _transport(delivered=False, evidence="connect refused: ECONNREFUSED")

    def fn() -> None:
        nonlocal attempts
        attempts += 1
        events.append(f"call:{attempts}")
        raise boom

    def sleeper(seconds: float) -> None:
        events.append(f"sleep:{seconds:g}")

    with pytest.raises(WpsTransportError):
        run_with_retry(
            fn,
            stage=SendStage.P2,
            policy=BackoffPolicy(max_attempts=3),
            sleeper=sleeper,
        )

    assert events == ["call:1", "sleep:0.5", "call:2", "sleep:1", "call:3"], f"顺序错乱：{events}"


def test_without_a_sleeper_nothing_is_built_and_nothing_is_sent() -> None:
    """裁定点名第 ② 条：**没有等待器不发送**（且确实没发出请求）。

    `sleeper` 缺失 ⇒ 连对象都构造不出来 ⇒ 外部写请求计数必须是 0 —— "构造失败但请求
    照发"这种形态在这里没有立足点。
    """
    inner = _CountingAdapter()

    with pytest.raises(TypeError):
        RetryingSheetAdapter(inner)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        run_with_retry(lambda: None, stage=SendStage.P2)  # type: ignore[call-arg]

    assert (inner.append_calls, inner.update_calls) == (0, 0), "一个请求都不许发出"
    assert (inner.find_calls, inner.list_calls) == (0, 0), "读路径也不许被顺手发出"


def test_production_composition_root_injects_the_real_sleep() -> None:
    """生产组合根注入的是**真等待** `time.sleep`，不是 noop 替身（裁定 T02-2）。"""
    inner = _CountingAdapter()

    wrapper = new_production_retrying_adapter(inner)

    assert wrapper._sleeper is time.sleep, "生产接线必须是真等待"  # type: ignore[attr-defined]
    assert PRODUCTION_SLEEPER is time.sleep, "导出的常量本身就是 time.sleep，不许再包一层 noop"


# ------------------------------------------- 「拒绝响应事实」常驻反例（先红，后修实现）
#
# 复核方补齐单（2026-10-10）实测否证了上一版：裸 `WpsSyncError(AUTH_FAILED)` 只有
# code/detail，**没有**"平台真的回过 401"这份事实，而 `factual_stage` 仅凭 `code` 就恒转
# P3 ⇒ 错误名被当成了事实。`errors.py` 自己抬头也写着那几个传输层码「只是**命名**，
# 不在本单元产生」。下面的用例按"事实必须由边界出示"重钉，写完**先跑红**再改实现。


def test_bare_auth_failed_at_p2_is_blocked_without_a_response_fact() -> None:
    """负向：裸 401（只有名字、无响应事实）+ 自述 P2 ⇒ **不得重发**。

    未知不猜：名字证明不了平台回过 401 ⇒ 没有事实 ⇒ 不自动升级 P3 ⇒ P2 不在窗口内。
    """
    bare = WpsSyncError(ErrorCode.AUTH_FAILED, "token expired")
    decision = classify(bare, SendStage.P2)

    assert decision.klass is RetryClass.NOT_RETRYABLE, f"裸 401 竟判成 {decision.klass}"
    assert decision.reason_code == REASON_NO_RESPONSE_FACT, "被挡的原因要一眼可查"


def test_bare_rate_limited_at_p2_is_blocked_without_a_response_fact() -> None:
    """负向：裸 429（只有名字）+ 自述 P2 ⇒ **不得重发**（§5.4 的 P2 行没有 429）。"""
    bare = WpsSyncError(ErrorCode.RATE_LIMITED, "slow down")
    decision = classify(bare, SendStage.P2)

    assert decision.klass is RetryClass.NOT_RETRYABLE, f"裸 429 竟判成 {decision.klass}"
    assert decision.reason_code == REASON_NO_RESPONSE_FACT


def test_bare_auth_failed_at_p0_stays_retryable_after_refresh() -> None:
    """对照：P0 本来就在 AUTH 窗口内，与有没有响应事实无关（§5.4 P0 行）。"""
    bare = WpsSyncError(ErrorCode.AUTH_FAILED, "token expired")

    assert classify(bare, SendStage.P0).klass is RetryClass.RETRYABLE_AFTER_REFRESH


def test_rejected_response_401_is_read_as_p3_even_when_self_reported_p2() -> None:
    """正向：边界出示了**可信 401 响应事实** ⇒ 按 P3 处理，自述 P2 不影响事实。"""
    rejected = new_rejected_response(status_code=401, evidence="mock-boundary:HTTP/1.1 401")

    decision = classify(rejected, SendStage.P2)
    assert decision.klass is RetryClass.RETRYABLE_AFTER_REFRESH, f"有事实却被挡：{decision}"
    assert decision.reason_code == "AUTH_FAILED"


def test_rejected_response_429_carries_retry_after_and_is_retryable() -> None:
    """正向：边界出示**可信 429 事实** ⇒ 可重试，且服务端给的 Retry-After 原样带出。"""
    rejected = new_rejected_response(
        status_code=429, retry_after_seconds=1.5, evidence="mock-boundary:HTTP/1.1 429"
    )

    decision = classify(rejected, SendStage.P2)
    assert decision.klass is RetryClass.RETRYABLE
    assert decision.retry_after_seconds == 1.5, "服务端说多久就多久，不擅自改写"


def test_possibly_delivered_transport_outranks_an_attached_rejection_fact() -> None:
    """对照：`possibly_delivered=True` 是**第一顺位**，哪怕它身上也挂了事实 ⇒ 先对账。"""
    boom = _transport(delivered=True, evidence="请求体已发出")
    attach_rejection_fact(boom, new_rejected_response(status_code=429))

    decision = classify(boom, SendStage.P2)

    assert decision.klass is RetryClass.MUST_RECONCILE, "对账优先于任何重试判定"
    assert decision.reason_code == REASON_POSSIBLY_DELIVERED


def test_rejected_response_rejects_unknown_status_codes() -> None:
    """未知不猜：只有 401 / 429 有裁定依据，其余 status_code 一律**不许挂事实**。"""
    with pytest.raises(ValueError):
        new_rejected_response(status_code=500)
    with pytest.raises(ValueError):
        new_rejected_response(status_code=403)


def test_wrapper_does_not_resend_a_bare_auth_failure_without_a_response_fact() -> None:
    """装饰器层（真实接线）：裸 401 + 默认 P2 ⇒ 不得触发第二次写请求。

    裸函数层的负向不够 —— 真实调用方走的是装饰器，且它默认自述 P2。
    """
    bare = WpsSyncError(ErrorCode.AUTH_FAILED, "token expired")
    inner = _CountingAdapter([bare])
    wrapper = RetryingSheetAdapter(
        inner,
        policy=BackoffPolicy(max_attempts=5),
        sleeper=_explicit_no_wait,
        on_auth_failed=lambda: True,  # 续期"成功"也不许补发：没有响应事实
    )

    with pytest.raises(WpsSyncError):
        wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])

    assert inner.append_calls == 1, f"裸 401 触发了第二次写请求：{inner.append_calls}"


# ------------------------------------- 双判据：操作阶段约束 **与** 响应事实（下一步裁定 1）
#
# 复核方《T02响应事实修复-下一步裁定》第 1 条：**P1 认领 / P4 回读不因异常挂了响应事实
# 就自动开放重试**；保留「操作阶段约束 + 响应事实」**双判据**，禁止把所有 P1 / P4 重标 P3。
# P0 认证预检、P2 写调用**真收到**拒绝响应 ⇒ 按 P3 处理（有事实才开放）。
# 403 / 5xx **不扩大**（由既有 `test_rejected_response_rejects_unknown_status_codes` 钉住）。


def test_non_escalating_stages_are_exactly_p1_and_p4() -> None:
    """双判据的**第二半**：被点名"事实抬不动"的**只有** P1 / P4，不许悄悄扩大或缩小。

    扩到 P2 ⇒ 把裁定点名要放行的"P2 写调用真收到拒绝响应"又堵死；
    缩掉 P1 / P4 ⇒ 负向守卫失效。所以这个集合本身要钉住。
    """
    assert frozenset({SendStage.P1, SendStage.P4}) == NON_ESCALATING_STAGES
    assert SendStage.P2 not in NON_ESCALATING_STAGES, "P2 正是裁定点名要放行的那一支"
    assert SendStage.P0 not in NON_ESCALATING_STAGES, "P0 认证预检被裁定点名可开放"


def test_rejected_response_401_is_retryable_after_refresh_at_p0_p2_p3() -> None:
    """正向（裁定点名含 **P2**）：401 事实在 P0 / P2 / P3 上都 ⇒ 续期后重试。"""
    rejected = new_rejected_response(status_code=401, evidence="test-boundary:HTTP 401")

    for stage in (SendStage.P0, SendStage.P2, SendStage.P3):
        decision = classify(rejected, stage)
        assert decision.klass is RetryClass.RETRYABLE_AFTER_REFRESH, f"{stage} 被挡：{decision}"
        assert decision.reason_code == REASON_AUTH_FAILED


def test_rejected_response_429_is_retryable_at_p2_and_p3() -> None:
    """正向（裁定点名含 **P2**）：429 事实在 P2 / P3 ⇒ 按 Retry-After 退避重试。"""
    rejected = new_rejected_response(
        status_code=429, retry_after_seconds=1.5, evidence="test-boundary:HTTP 429"
    )

    for stage in (SendStage.P2, SendStage.P3):
        decision = classify(rejected, stage)
        assert decision.klass is RetryClass.RETRYABLE, f"{stage} 被挡：{decision}"
        assert decision.retry_after_seconds == 1.5, "服务端说多久就多久"


def test_rejected_response_401_does_not_escalate_p1_or_p4() -> None:
    """**负向守卫**：401 事实**抬不动** P1 / P4 —— 禁止把所有 P1/P4 重标 P3。

    P1 认领时请求**还没发出**、P4 回读确认**不是写调用** ⇒ 在这两个阶段上出示
    「收到了写调用的拒绝响应」本身就自相矛盾。事实只能证明"收到过响应"，
    **不能**反过来把操作阶段改成它没有发生过的阶段。
    """
    rejected = new_rejected_response(status_code=401, evidence="test-boundary:HTTP 401")

    for stage in (SendStage.P1, SendStage.P4):
        decision = classify(rejected, stage)
        assert decision.klass is RetryClass.NOT_RETRYABLE, f"{stage} 竟被事实抬成 {decision.klass}"
        assert decision.reason_code == REASON_STAGE_NOT_RETRYABLE, f"{stage} 的理由码含糊"


def test_rejected_response_429_does_not_escalate_p1_or_p4() -> None:
    """**负向守卫**：429 事实同样抬不动 P1 / P4。"""
    rejected = new_rejected_response(
        status_code=429, retry_after_seconds=1.5, evidence="test-boundary:HTTP 429"
    )

    for stage in (SendStage.P1, SendStage.P4):
        decision = classify(rejected, stage)
        assert decision.klass is RetryClass.NOT_RETRYABLE, f"{stage} 竟被事实抬成 {decision.klass}"
        assert decision.reason_code == REASON_STAGE_NOT_RETRYABLE


# ---------------------------------------- 裁定 2：边界接线（**走真实装饰器**）
#
# 复核方原文：「mock 既有六故障没有响应对象**不意味着无法测试边界**」「工厂直接调用是
# 单测证据，**不能取代边界接线测试**」。
# 所以下面这个替身**自己就是接到响应的那一侧**：按夹具"收到"明确的状态码，并在**抛出点**
# 用 `new_rejected_response(...)` 挂上事实 —— 不是伪造来源，是如实转写"平台回了什么"。
# **不改** `mock_adapter.py`（裁定明确不动），**不接**真实 WPS。


_BOUNDARY_RECEIPT = WriteReceipt(
    via="test-boundary",
    sheet_id=SHEET_ID,
    target_locator="A2:B2",
    written_values=("v",),
    payload_digest="d",
)


class _RejectionBoundaryAdapter:
    """阶段 3 **测试专用**的「拒绝响应边界」替身。

    与 `_CountingAdapter` 的分工：`_CountingAdapter` 抛的是**调用方预先造好的**异常
    （用来测判定本身）；本替身是**边界自己**按夹具"收到"响应、再由**边界工厂**产生事实 ——
    这才是"事实只能由接到响应的边界出示"这条纪律在测试里的真实形态。
    """

    def __init__(
        self,
        responses: Sequence[int] = (),
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        self._responses: list[int] = list(responses)
        self._retry_after = retry_after_seconds
        self.write_calls = 0
        self.list_calls = 0
        self.find_calls = 0

    def _received_response(self) -> None:
        """边界在这一侧"收到"响应：取夹具里的状态码并挂事实后抛出；夹具取完 ⇒ 这次成功。"""
        self.write_calls += 1
        if not self._responses:
            return
        status = self._responses.pop(0)
        raise new_rejected_response(
            status_code=status,
            detail=f"HTTP {status}",
            retry_after_seconds=self._retry_after,
            evidence=f"test-boundary:HTTP {status}",
        )

    def list_worksheets(self, file_id: str) -> tuple:
        self.list_calls += 1
        return ()

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple:
        self.find_calls += 1
        return ()

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self._received_response()
        return _BOUNDARY_RECEIPT

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self._received_response()
        return _BOUNDARY_RECEIPT


def test_boundary_wiring_401_refreshes_once_and_sends_two_real_writes() -> None:
    """边界接线：适配器真回 401 ⇒ 续期 1 次、真实写请求 2 次，第二次仍 401 ⇒ 抛出。

    断言的是**边界行为**（写调用数 / 续期次数 / 等待顺序），
    不是 `classify` 的返回值 —— 后者是单测证据，取代不了这条。
    """
    inner = _RejectionBoundaryAdapter([401, 401, 401, 401])
    refreshes: list[int] = []
    sleeps: list[float] = []

    def refresh() -> bool:
        refreshes.append(1)
        return True

    wrapper = RetryingSheetAdapter(
        inner,
        policy=BackoffPolicy(max_attempts=5),
        sleeper=sleeps.append,
        on_auth_failed=refresh,
    )

    with pytest.raises(WpsSyncError):
        wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])

    assert inner.write_calls == 2, f"续期成功后只应再发一次真实写请求，实际 {inner.write_calls}"
    assert refreshes == [1], f"续期回调只应一次，实际 {refreshes}"
    assert sleeps == [], f"续期路径不叠加退避等待，实际 {sleeps}"


def test_boundary_wiring_429_waits_by_the_fixture_retry_after() -> None:
    """边界接线：429 ⇒ 按**夹具给的** Retry-After 等待（不是策略退避）。"""
    inner = _RejectionBoundaryAdapter([429, 429, 429, 429], retry_after_seconds=1.5)
    sleeps: list[float] = []

    wrapper = RetryingSheetAdapter(
        inner,
        policy=BackoffPolicy(max_attempts=3, base_seconds=0.5),
        sleeper=sleeps.append,
    )

    with pytest.raises(WpsSyncError):
        wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])

    assert inner.write_calls == 3, f"max_attempts=3 ⇒ 真实写请求 3 次，实际 {inner.write_calls}"
    assert sleeps == [1.5, 1.5], f"等待顺序应为夹具的 Retry-After，实际 {sleeps}"


def test_boundary_wiring_returns_the_receipt_after_a_refresh() -> None:
    """边界接线：第一次 401、第二次成功 ⇒ 回执**原样返回**（不是"抛了就算"）。"""
    inner = _RejectionBoundaryAdapter([401])
    wrapper = RetryingSheetAdapter(
        inner,
        policy=BackoffPolicy(max_attempts=3),
        sleeper=_explicit_no_wait,
        on_auth_failed=lambda: True,
    )

    got = wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])

    assert got is _BOUNDARY_RECEIPT, "续期后成功的回执要原样交回编排"
    assert inner.write_calls == 2, f"共 2 次真实写请求，实际 {inner.write_calls}"


@pytest.mark.parametrize("stage", [SendStage.P1, SendStage.P4])
def test_boundary_wiring_does_not_resend_when_the_stage_cannot_escalate(
    stage: SendStage,
) -> None:
    """边界接线层的 P1/P4 负向：即便边界**真的**回了 401，也**不得**触发第二次写请求。

    这是裁定 1 在装饰器层的落点 —— 只钉 `classify` 不够，真实调用方走的是装饰器。
    """
    inner = _RejectionBoundaryAdapter([401, 401, 401, 401])
    wrapper = RetryingSheetAdapter(
        inner,
        policy=BackoffPolicy(max_attempts=5),
        sleeper=_explicit_no_wait,
        on_auth_failed=lambda: True,  # 续期"成功"也不许补发：阶段不允许
        stage=stage,
    )

    with pytest.raises(WpsSyncError):
        wrapper.append_rows(FILE_ID, SHEET_ID, [["a"]])

    assert inner.write_calls == 1, f"{stage} 竟触发了第二次写请求：{inner.write_calls}"
