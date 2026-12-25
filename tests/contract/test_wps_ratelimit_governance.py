"""M5-a 阶段 3 / T02：限流 / 串行 / **接线**的治理用例（范围 §5.6、§11.1 #7；设计稿 §3.2 / §3.4）。

命中 §12 的这些条目与恢复单点名的要求：

* `§5.6` 串行化范围：**只做单进程**，且**不宣称**跨进程并发安全（C3-28 静态守卫）
* `§11.1 #7` 客户端自限流（默认 5 QPS，**可注入**）
* 恢复单「第 3 点」：断言 `sleeper` 收到的 sleep **序列**；超过 `capacity` ⇒ `ValueError`；
  写方法按 `target_identity` 串行、读方法**不**串行
* 恢复单「第 5 点」：wrapper 不得绕过 R1 的 CAS 与发送许可；发送后 current 改变仍须
  如实报告"可能已发送"（§10.2：只加诊断，**不得**报成 `NOT_SENT`）
* 设计稿 §3.4：装配顺序 `Retrying(RateLimited(mock))` —— 每一次**真实**尝试都要消耗令牌

**不许接真实服务**：时钟与 `sleeper` 全部注入；**不许用默认等待策略** —— 缺了就是缺了。

2026-10-10 复核方裁定 T02-2 已落地，本文件据此重写三条：

* **`sleeper` 必填**（不再是 `None` 默认）。原实现在 `sleeper is None` 时**不等待却照样
  记账推进并返回 wait_seconds** ⇒ 调用方拿到"请等 0.2 秒"的答复后下一行就把请求发出去了，
  限流等于没做。现在缺等待策略 ⇒ 构造即 `TypeError`。
* **生产组合根**注入 `PRODUCTION_SLEEPER`（真等待 `time.sleep`）；测试注入推进假时钟的
  记录型替身 —— 禁用的是"默认值冒充许可"，不是"不许睡"。
* 三条被点名的单测：**等待先于外部调用**（顺序可观测）、**没有等待器不发送**（且确实没
  发出请求）、**并发串行**。
"""

from __future__ import annotations

import inspect
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.adapters.wps.errors import TransportCode, WpsTransportError
from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import Cell, SyncStatus, Worksheet, WriteReceipt
from src.adapters.wps.ratelimit import (
    DEFAULT_RATE,
    PRODUCTION_SLEEPER,
    RateLimitedSheetAdapter,
    TargetSerializer,
    TokenBucket,
    new_production_token_bucket,
)
from src.adapters.wps.retry import BackoffPolicy, RetryingSheetAdapter, SendStage
from src.adapters.wps.sync_log import create_wps_sync_tables
from src.application.wps_sync_service import (
    CandidateSpec,
    RunPointer,
    SyncRequest,
    WpsSyncService,
)

T0 = datetime(2026, 10, 10, 8, 0, 0)
LEASE_SECONDS = 30
FILE_ID = "file-aaa"
SHEET_ID = "sheet-1"
OTHER_SHEET_ID = "sheet-2"
MAP_VERSION = "map-v1"
BATCH_ID = "batch-1"
RECONCILE_KEY_COLUMN = "记录键"
VALUES = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}
COLUMNS = tuple(sorted(VALUES))


def _immediate(_seconds: float) -> None:
    """测试**显式**选择的「不等待」替身。

    它与被删掉的 `sleeper=None` 默认值不是一回事：这里是**调用方自己的决定**（写在测试里、
    一眼可见、随时可换成记录型序列），而实现侧不再提供"不写就有了"的默认等待策略 ——
    裁定 T02-2 禁的正是后者。
    """


class _FixedMonotonic:
    """可推进的**单调**时钟（秒）。固定 ⇒ 等待时长完全可复算。"""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _RecordingSleeper:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class _RecordingLock:
    """记录 acquire/release 的锁替身（用于断言"读不串行、写串行"）。"""

    def __init__(self, name: str, log: list[str]) -> None:
        self._name = name
        self._log = log

    def acquire(self) -> bool:
        self._log.append(f"acquire:{self._name}")
        return True

    def release(self) -> None:
        self._log.append(f"release:{self._name}")

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_args: object) -> None:
        self.release()


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService
    bucket_calls: list[float]


class _CountingSheet:
    """最小 `SheetAdapter` 替身：记录调用次数，按脚本抛"有证据未送达"的传输错误。"""

    def __init__(self, failures: Sequence[Exception] = ()) -> None:
        self._failures = list(failures)
        self.append_calls = 0
        self.find_calls = 0

    def _maybe_raise(self) -> None:
        if self._failures:
            raise self._failures.pop(0)

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        return (Worksheet(sheet_id=SHEET_ID, name="目标工作表"),)

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        self.find_calls += 1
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
            written_values=("B1",),
            payload_digest="digest-A",
        )

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self._maybe_raise()
        return WriteReceipt(
            via="mock",
            sheet_id=sheet_id,
            target_locator="A2:B2",
            written_values=("B1",),
            payload_digest="digest-A",
            row_key=row_key,
        )


def _evidenced() -> WpsTransportError:
    return WpsTransportError(
        TransportCode.CONNECTION_REFUSED,
        possibly_delivered=False,
        evidence="connect refused: ECONNREFUSED",
    )


# ------------------------------------------------------------------ 令牌桶


def test_token_bucket_sleep_sequence_is_computable() -> None:
    """容量用尽后每次 `acquire` 的等待时长**可复算**，且不会死循环。"""
    clock = _FixedMonotonic()
    sleeper = _RecordingSleeper()
    bucket = TokenBucket(rate=5.0, capacity=5.0, clock=clock, sleeper=sleeper)

    assert [bucket.acquire() for _ in range(5)] == [0.0] * 5, "前 5 个令牌应当立即放行"
    assert sleeper.calls == []

    waits = [bucket.acquire() for _ in range(3)]
    assert waits == [0.2, 0.2, 0.2], f"固定时钟下等待时长应可复算，实际 {waits}"
    assert sleeper.calls == [0.2, 0.2, 0.2], "sleeper 收到的序列必须与返回值一致"


def test_token_bucket_wait_accounting_moves_the_reference_forward() -> None:
    """等待必须**记账**：`_updated` 要随等待时长前移，否则会重复补桶。

    固定时钟看不出差别（两种实现的等待序列都是 `[0.2, 0.2, 0.2]`）；真正的区分点在
    "sleep 确实消耗了时间"：正确实现把 `_updated` 推到"睡完"的时刻，于是下一次
    `acquire` 看到的间隔是 0（令牌不会凭空补回来）。把记账摘掉，实现会把**已经睡掉**
    的那段时间当成可补桶的间隔，凭空补出令牌 ⇒ 等待序列被抹短。
    """
    clock = _FixedMonotonic()
    sleeps: list[float] = []

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)  # 睡多久，单调时钟就走多久

    bucket = TokenBucket(rate=5.0, capacity=5.0, clock=clock, sleeper=sleeper)

    assert [bucket.acquire() for _ in range(5)] == [0.0] * 5
    waits = [bucket.acquire() for _ in range(3)]

    assert waits == pytest.approx([0.2, 0.2, 0.2]), f"等待必须记账，实际 {waits}"
    assert sleeps == pytest.approx([0.2, 0.2, 0.2])
    assert clock.now == pytest.approx(100.6), "记账后参考时刻应与时钟同步前移"


def test_token_bucket_refills_by_the_injected_clock() -> None:
    """补桶速率由**注入**的单调时钟决定：`rate=5` ⇒ 过 1 秒补 5 个（封顶到 capacity）。"""
    clock = _FixedMonotonic()
    bucket = TokenBucket(rate=5.0, capacity=5.0, clock=clock, sleeper=_immediate)

    for _ in range(5):
        bucket.acquire()
    assert bucket.available() == pytest.approx(0.0)

    clock.advance(0.4)
    assert bucket.available() == pytest.approx(2.0), "0.4 秒 × 5 QPS = 2 个令牌"
    clock.advance(10.0)
    assert bucket.available() == pytest.approx(5.0), "补桶不得超过 capacity"


def test_token_bucket_default_capacity_is_one_second_of_tokens() -> None:
    """默认 `capacity` 等于 `rate`：允许一次突发到 1 秒的量，**不是**更大的池子。"""
    bucket = TokenBucket(rate=5.0, clock=_FixedMonotonic(), sleeper=_immediate)
    assert bucket.available() == pytest.approx(5.0)
    with pytest.raises(ValueError):
        bucket.acquire(5.5)  # 容量就是 5 ⇒ 申请 5.5 个必须报错，不得静默死等


def test_token_bucket_rejects_oversized_and_invalid_inputs() -> None:
    """一次申请超过容量 ⇒ `ValueError`（**不**静默死等）；入参非法 ⇒ 当场报错。"""
    bucket = TokenBucket(rate=5.0, capacity=5.0, clock=_FixedMonotonic(), sleeper=_immediate)

    with pytest.raises(ValueError, match="超过桶容量"):
        bucket.acquire(5.1)
    with pytest.raises(ValueError):
        bucket.acquire(0)
    with pytest.raises(ValueError):
        TokenBucket(rate=0, sleeper=_immediate)
    with pytest.raises(ValueError):
        TokenBucket(rate=5.0, capacity=0, sleeper=_immediate)


def test_token_bucket_without_a_sleeper_is_refused() -> None:
    """裁定点名第 ② 条：**没有等待器 ⇒ 构造即拒绝**，不许"返回一个 wait 却没等待"。

    被删除的原实现形态是：默认构造 `sleeper=None` ⇒ 不等待、但仍记账推进并**返回**
    wait_seconds ⇒ 调用方拿着"请等 100 秒"的答复接着就把请求发出去了。现在这条路径
    在建对象时就断了。
    """
    clock = _FixedMonotonic()

    with pytest.raises(TypeError):
        TokenBucket(rate=0.01, capacity=1.0, clock=clock)  # type: ignore[call-arg]

    param = inspect.signature(TokenBucket.__init__).parameters["sleeper"]
    assert param.default is inspect.Parameter.empty, "sleeper 不得有默认值（默认值＝白送许可）"
    assert param.kind is inspect.Parameter.KEYWORD_ONLY, "等待策略必须显式具名注入"

    # 注入了等待器 ⇒ 同一个"应等 100 秒"的桶才建得起来。**拒绝只针对缺失**，不是不许等。
    bucket = TokenBucket(rate=0.01, capacity=1.0, clock=clock, sleeper=_immediate)
    assert bucket.acquire(1.0) == 0.0
    assert bucket.acquire(1.0) == pytest.approx(100.0)
    assert DEFAULT_RATE == 5.0, "默认 5 QPS 是本系统的选择，改了要有记录"


def test_production_token_bucket_injects_the_real_sleep() -> None:
    """生产组合根注入**真等待** `time.sleep`（不是 noop 替身，也不是 None）。"""
    bucket = new_production_token_bucket()

    assert bucket._sleeper is time.sleep, "生产接线必须是真等待"  # type: ignore[attr-defined]
    assert PRODUCTION_SLEEPER is time.sleep, "导出的常量本身就是 time.sleep"


def test_limiter_wait_happens_before_the_external_call() -> None:
    """裁定点名第 ① 条：等待**先于**外部调用 —— 顺序必须**可观测**。

    把"等待"和"外部调用"写进同一个事件列表：先记了调用才去睡 ⇒ 这条会立刻红。
    """
    events: list[str] = []
    clock = _FixedMonotonic()

    def sleeper(seconds: float) -> None:
        events.append(f"sleep:{seconds:g}")
        clock.advance(seconds)

    bucket = TokenBucket(rate=5.0, capacity=5.0, clock=clock, sleeper=sleeper)
    for _ in range(5):
        bucket.acquire()

    class _Announcing(_CountingSheet):
        def append_rows(
            self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
        ) -> WriteReceipt:
            events.append("call")
            return super().append_rows(file_id, sheet_id, rows)

    limited = RateLimitedSheetAdapter(_Announcing(), bucket=bucket)
    limited.append_rows(FILE_ID, SHEET_ID, [["B1"]])

    assert events == ["sleep:0.2", "call"], f"等待必须先于外部调用，实际 {events}"


def test_concurrent_writes_are_serialized_by_target() -> None:
    """裁定点名第 ③ 条：**并发串行** —— 多线程写同一 target，内部调用**不得交错**。

    把每次写入拆成 16 次逐条 append（可被抢占），并把线程切换间隔压到极小：
    若同 target 没有串行化，两个线程的事件会拧成一团 ⇒ 分段检查必然红。
    """
    events: list[str] = []
    serializer = TargetSerializer()
    bucket = TokenBucket(rate=5000.0, capacity=5000.0, clock=_FixedMonotonic(), sleeper=_immediate)

    class _Noisy(_CountingSheet):
        def append_rows(
            self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
        ) -> WriteReceipt:
            name = threading.current_thread().name or "?"
            for _ in range(16):  # 逐条 append ⇒ 允许被抢占 ⇒ 不串行就会交错
                events.append(name)
            return super().append_rows(file_id, sheet_id, rows)

    inner = _Noisy()
    limited = RateLimitedSheetAdapter(inner, bucket=bucket, serializer=serializer)
    # 不预建 target 锁：`_lock_for` 的注册表已用真锁 + 双检（另有一条专门的用例钉它），
    # 这条用例要的就是"首次并发也要串行"，预建会把这条性质绕过去。

    def worker() -> None:
        for _ in range(16):
            limited.append_rows(FILE_ID, SHEET_ID, [["B1"]])

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        workers = [threading.Thread(target=worker, name=f"t-{i}", daemon=True) for i in range(4)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=20.0)
    finally:
        sys.setswitchinterval(old_interval)

    assert not any(thread.is_alive() for thread in workers), "串行化退化为死锁了吗？"
    assert inner.append_calls == 64, f"4 线程 × 16 次 = 64 次写入，实际 {inner.append_calls}"
    assert len(events) == 64 * 16
    for index in range(0, len(events), 16):
        chunk = events[index : index + 16]
        assert len(set(chunk)) == 1, f"第 {index // 16} 次写入内部发生交错：{chunk}"


# ------------------------------------------------------------------ 串行化


def test_write_serializes_by_target_and_reads_do_not() -> None:
    """写方法按 `{file_id}::{sheet_id}` 串行；读方法**不**串行。"""
    log: list[str] = []
    serializer = TargetSerializer(lock_factory=lambda: _RecordingLock("L", log))
    bucket = TokenBucket(rate=5.0, capacity=5.0, clock=_FixedMonotonic(), sleeper=_immediate)
    inner = _CountingSheet()
    limited = RateLimitedSheetAdapter(inner, bucket=bucket, serializer=serializer)

    limited.append_rows(FILE_ID, SHEET_ID, [["B1"]])
    assert log == ["acquire:L", "release:L"], f"写方法应当串行，实际 {log}"

    log.clear()
    limited.find_rows(FILE_ID, SHEET_ID, "A1:B2")
    assert log == [], f"回读不得串行（它会把读放大成瓶颈），实际 {log}"

    log.clear()
    limited.update_rows(FILE_ID, SHEET_ID, "row-1", [["B1"]])
    assert log == ["acquire:L", "release:L"], "update_rows 同样是写，同样要串行"


def test_serializer_creates_one_lock_per_target() -> None:
    """不同 `target_identity` 分桶：拿到的是**不同**的锁实例。"""
    serializer = TargetSerializer()
    first = serializer._lock_for(f"{FILE_ID}::{SHEET_ID}")  # type: ignore[attr-defined]
    second = serializer._lock_for(f"{FILE_ID}::{OTHER_SHEET_ID}")  # type: ignore[attr-defined]
    again = serializer._lock_for(f"{FILE_ID}::{SHEET_ID}")  # type: ignore[attr-defined]

    assert first is not second, "不同目标必须分桶"
    assert first is again, "同一目标必须复用同一把锁，否则串行化失效"


def test_lock_registry_hands_one_lock_to_concurrent_first_callers() -> None:
    """同一 target 的**首次并发**取锁 ⇒ 只能建出**一把**（`_lock_for` 双检 + 真注册表锁）。

    确定性设计（不靠 sleep 猜时序）：注入的 factory 在**首次**被调用时阻塞在一个
    `threading.Event` 上 —— A 先卡在 factory 里 ⇒ B 必然卡在注册表锁上（`join` 短等因此是
    可判决的）⇒ 放行 Event ⇒ A 建锁存表并释放注册表锁 ⇒ B 进来双检命中同一把。
    所有等待都有 `timeout`，超时一律表现为断言红，不把测试挂死。
    """
    target = f"{FILE_ID}::{SHEET_ID}"
    entered_factory = threading.Event()
    release_factory = threading.Event()
    started_b = threading.Event()
    calls = 0
    got: dict[str, object] = {}

    def factory():
        nonlocal calls
        calls += 1
        if calls == 1:
            entered_factory.set()
            assert release_factory.wait(timeout=10.0), "factory 没被放行 ⇒ 用例自己卡住了"
        return threading.Lock()

    serializer = TargetSerializer(lock_factory=factory)

    def caller_a() -> None:
        got["a"] = serializer._lock_for(target)  # type: ignore[attr-defined]

    def caller_b() -> None:
        started_b.set()
        got["b"] = serializer._lock_for(target)  # type: ignore[attr-defined]

    thread_a = threading.Thread(target=caller_a, name="A", daemon=True)
    thread_b = threading.Thread(target=caller_b, name="B", daemon=True)
    thread_a.start()
    assert entered_factory.wait(timeout=5.0), "A 没进 factory ⇒ 用例失去意义"
    thread_b.start()
    assert started_b.wait(timeout=5.0), "B 没起来 ⇒ 用例失去意义"
    thread_b.join(timeout=1.0)
    assert thread_b.is_alive(), "B 竟没被注册表锁挡住 ⇒ 首次并发没被串行化"

    release_factory.set()
    thread_a.join(timeout=5.0)
    thread_b.join(timeout=5.0)
    assert not thread_a.is_alive(), "A 没跑完 ⇒ 那不是串行化，是死锁"
    assert not thread_b.is_alive(), "B 没跑完 ⇒ 那不是串行化，是死锁"

    assert calls == 1, f"两线程首次撞同一 target 却建了 {calls} 把锁 ⇒ 该次写入没被串行化"
    assert got["a"] is got["b"], "A / B 拿到的不是同一把锁"


def test_same_target_write_is_mutually_exclusive() -> None:
    """同一 target 的写**互斥**：再入一次同 target ⇒ 会被自己的锁挡住（非可重入）。

    用"卡住"来证明互斥，比用 sleep 探测定时更确定：线程跑不完 ⇒ 锁没被重入。
    不同 target 的再入必须**立刻完成**（那就是"分桶"的意义）。
    """
    serializer = TargetSerializer()
    bucket = TokenBucket(rate=50.0, capacity=50.0, clock=_FixedMonotonic(), sleeper=_immediate)

    class _Reentrant:
        """`append_rows` 里再调一次装饰器，**再入的目标由构造时指定**。"""

        def __init__(self, outer: RateLimitedSheetAdapter, reentry_sheet: str) -> None:
            self._outer = outer
            self._reentry_sheet = reentry_sheet
            self.done = False

        def append_rows(
            self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
        ) -> WriteReceipt:
            self._outer.append_rows(FILE_ID, self._reentry_sheet, rows)
            self.done = True
            return WriteReceipt(
                via="mock",
                sheet_id=sheet_id,
                target_locator="A2:B2",
                written_values=("B1",),
                payload_digest="d",
            )

        def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
            return ()

        def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
            return ()

        def update_rows(
            self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
        ) -> WriteReceipt:
            raise AssertionError("本用例只走 append_rows")

    # ① 异 target ⇒ 不互斥，能跑完：外层目标是 sheet-2，再入打到 sheet-1（另一把锁）
    #    **放在守护线程里跑**：分桶粒度一旦被改粗，两种目标会共用一把锁 ⇒ 这里会卡死。
    #    卡死必须表现为"断言红"，而不是把整轮测试拖挂 —— 所以给 join 一个硬上限。
    inner_other = _Reentrant(
        RateLimitedSheetAdapter(_CountingSheet(), bucket=bucket, serializer=serializer),
        reentry_sheet=SHEET_ID,
    )
    limited_other = RateLimitedSheetAdapter(inner_other, bucket=bucket, serializer=serializer)
    other = threading.Thread(
        target=lambda: limited_other.append_rows(FILE_ID, OTHER_SHEET_ID, [["B1"]]),
        daemon=True,
    )
    other.start()
    other.join(timeout=2.0)
    assert not other.is_alive(), "不同目标竟然互斥 ⇒ 分桶粒度被改粗了（锁共用）"
    assert inner_other.done is True, "不同目标分桶 ⇒ 再入不会被自己挡住"

    # ② 同 target ⇒ 互斥 ⇒ 再入卡住（用守护线程实测，不靠 sleep 猜）
    inner_same = _Reentrant(
        RateLimitedSheetAdapter(_CountingSheet(), bucket=bucket, serializer=serializer),
        reentry_sheet=SHEET_ID,
    )
    limited_same = RateLimitedSheetAdapter(inner_same, bucket=bucket, serializer=serializer)
    blocked = threading.Thread(
        target=lambda: limited_same.append_rows(FILE_ID, SHEET_ID, [["B1"]]), daemon=True
    )
    blocked.start()
    blocked.join(timeout=1.0)
    assert blocked.is_alive(), "同 target 竟然跑完了 ⇒ 串行化失效（锁被重入了）"


# ------------------------------------------------------------------ 装配顺序（设计稿 §3.4）


def test_assembly_order_every_real_attempt_consumes_a_token() -> None:
    """`Retrying(RateLimited(mock))`：3 次**真实**尝试 ⇒ 消耗 3 个令牌。"""
    clock = _FixedMonotonic()
    tokens: list[float] = []

    class _RecordingBucket(TokenBucket):
        recorded = tokens

        def acquire(self, tokens_: float = 1.0) -> float:  # type: ignore[override]
            waited = super().acquire(tokens_)
            tokens.append(waited)
            return waited

    recording = _RecordingBucket(rate=5.0, capacity=5.0, clock=clock, sleeper=_immediate)
    inner = _CountingSheet([_evidenced(), _evidenced()])
    governed = RetryingSheetAdapter(
        RateLimitedSheetAdapter(inner, bucket=recording),
        policy=BackoffPolicy(max_attempts=3),
        sleeper=lambda _s: None,
        stage=SendStage.P2,
    )

    governed.append_rows(FILE_ID, SHEET_ID, [["B1"]])
    assert inner.append_calls == 3
    assert len(tokens) == 3, f"每一次真实尝试都要消耗一个令牌，实际 {len(tokens)}"


def test_reversed_assembly_order_under_counts_tokens() -> None:
    """反序 `RateLimited(Retrying(mock))` ⇒ 一个重试窗口只消耗 1 个令牌（计数失真）。

    这条用例不是要用反序，而是把"为什么必须重试在外"这条设计理由钉成可执行的事实。
    """
    clock = _FixedMonotonic()
    tokens: list[float] = []

    class _RecordingBucket(TokenBucket):
        def acquire(self, tokens_: float = 1.0) -> float:  # type: ignore[override]
            waited = super().acquire(tokens_)
            tokens.append(waited)
            return waited

    inner = _CountingSheet([_evidenced(), _evidenced()])
    wrong = RateLimitedSheetAdapter(
        RetryingSheetAdapter(inner, policy=BackoffPolicy(max_attempts=3), sleeper=lambda _s: None),
        bucket=_RecordingBucket(rate=5.0, capacity=5.0, clock=clock, sleeper=_immediate),
    )

    wrong.append_rows(FILE_ID, SHEET_ID, [["B1"]])
    assert inner.append_calls == 3
    assert len(tokens) == 1, "反序 ⇒ 限流计数失真（这就是不用它的理由）"


# ------------------------------------------------------------------ 接线：不得绕过 R1（阶段 2）


class _StaticRunPointer:
    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self._runs


class _SwitchingRunPointer:
    """第 `switch_at` 次查询起换 current（制造"发送后 current 改变"，§10.2）。"""

    def __init__(self, first: RunPointer, second: RunPointer, switch_at: int) -> None:
        self._first = first
        self._second = second
        self._switch_at = switch_at
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return (self._second,) if self.calls >= self._switch_at else (self._first,)


def _run(run_id: str = "run-1") -> RunPointer:
    return RunPointer(
        judgment_run_id=run_id,
        input_digest="digest-1",
        status="active",
        record_count=1,
        is_current=True,
    )


def _request() -> SyncRequest:
    return SyncRequest(
        batch_id=BATCH_ID,
        platform="kdocs",
        principal_id="tenant-1",
        file_id=FILE_ID,
        file_token=None,
        sheet_id=SHEET_ID,
        record_key="rec-1",
        op_kind="append",
        operation_discriminator="",
        values=dict(VALUES),
        mapping_version=MAP_VERSION,
        candidate=CandidateSpec(batch_column="批号", package_column="包号"),
    )


def _build(tmp_path: Path, run_pointer: object) -> _Env:
    """`Retrying(RateLimited(mock))` 从 `WpsSyncService(adapter=…)` 注入（设计稿 §3.4）。

    `probe` 仍用**裸** mock：回读路径不套重试（§9.3 第 6 条），也不该被限流计数搅浑。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'wps.sqlite'}")
    create_wps_sync_tables(engine)
    session = Session(engine)
    adapter = MockSheetAdapter(
        MockTargetConfig(
            platform="kdocs",
            sheet_kind="ksheet_v1",
            file_id=FILE_ID,
            sheet_id=SHEET_ID,
            columns=COLUMNS,
            mapping_version=MAP_VERSION,
        ),
        tmp_path / "target.json",
    )
    bucket_calls: list[float] = []

    class _RecordingBucket(TokenBucket):
        def acquire(self, tokens_: float = 1.0) -> float:  # type: ignore[override]
            waited = super().acquire(tokens_)
            bucket_calls.append(waited)
            return waited

    governed = RetryingSheetAdapter(
        RateLimitedSheetAdapter(
            adapter,
            bucket=_RecordingBucket(
                rate=50.0, capacity=50.0, clock=_FixedMonotonic(), sleeper=_immediate
            ),
        ),
        policy=BackoffPolicy(max_attempts=3),
        sleeper=lambda _s: None,
        stage=SendStage.P2,
    )
    service = WpsSyncService(
        session=session,
        adapter=governed,
        run_pointer=run_pointer,  # type: ignore[arg-type]
        probe=adapter,
        clock=lambda: T0,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )
    return _Env(session=session, adapter=adapter, service=service, bucket_calls=bucket_calls)


def test_governed_adapter_keeps_the_stage2_claim_and_send_permission(tmp_path: Path) -> None:
    """套上重试 + 限流之后，**阶段 2 的认领 CAS 与发送许可照样生效**：一次成功写入。"""
    env = _build(tmp_path, _StaticRunPointer((_run(),)))

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.CONFIRMED_WRITTEN, f"装饰器不得改变终态语义：{report.status}"
    assert env.adapter.write_call_count() == 1, "正常路径下不得出现第二次写请求"
    assert env.adapter.row_count() == 1
    # 装饰器把**四个**协议方法都转发 ⇒ 走一条正常链路会取 3 次令牌：
    # 追加（1）+ 回读确认（1）+ 回读校验（1）。三者都必须是 0 等待（桶是满的）。
    assert len(env.bucket_calls) == 3, f"每次真实调用都要消耗令牌，实际 {env.bucket_calls}"
    assert set(env.bucket_calls) == {0.0}, f"桶满时不该产生等待，实际 {env.bucket_calls}"


def test_governed_adapter_does_not_downgrade_post_send_pointer_change(tmp_path: Path) -> None:
    """发送后 current 改变 ⇒ 只加诊断，**不得**报 `NOT_SENT`（§10.2）。

    这条把阶段 2 的 `C8-8` 在**被装饰的适配器**上再验一遍：wrapper 不得把"已发送"
    洗成"未发送"，否则调用方会盲目重发。
    """
    env = _build(tmp_path, _SwitchingRunPointer(_run("run-1"), _run("run-2"), switch_at=3))

    report = env.service.new_sync(_request())

    assert report.status is not SyncStatus.NOT_SENT, "请求已发出，报未发送会让调用方盲目重发"
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert "RUN_POINTER_CHANGED" in report.diagnostics, "只加诊断，不得覆盖真实发送阶段状态"
    assert env.adapter.write_call_count() == 1


def test_governed_adapter_never_sends_the_same_operation_twice(tmp_path: Path) -> None:
    """同一 `operation_key` 重复提交 ⇒ **不得产生第二次真实写请求**（装饰器不得绕过幂等）。

    第二次的报告是**幂等回执**（沿已确认的行原样返回 `CONFIRMED_WRITTEN`），
    它**不是**"又发了一次"；硬依据是外部写请求计数与表名行数，不是报告字符串。
    """
    env = _build(tmp_path, _StaticRunPointer((_run(),)))

    first = env.service.new_sync(_request())
    second = env.service.new_sync(_request())

    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    assert second.status is SyncStatus.CONFIRMED_WRITTEN, "幂等回执应原样返回已确认态"
    assert env.adapter.write_call_count() == 1, f"发生了第二次真实写请求：{env.adapter.call_log()}"
    assert env.adapter.row_count() == 1, "表里不得出现第二行（写入没有凭空加倍）"
