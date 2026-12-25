"""M5-a 阶段 3：客户端自限流 + **单进程**串行化（范围 §11.1 #7、§5.6）。

两件事，一个关注点
------------------
1. **令牌桶**（`TokenBucket`）：客户端自己限着点，默认 5 QPS，**可注入**。
2. **按 `target_identity` 分桶的串行化**（`TargetSerializer`）：§5.6 明写
   「M5-a 只做单进程串行化（进程内锁，按 `target_identity` 分桶）」。

两者放在一起是因为它们是同一个关注点（都是「客户端自己限着点」），且 §11.1 的
文件清单里没有第四处可放。`token_store.py` 里那把锁是**刷新**锁，语义不同，不混放。

**不宣称**的部分（写死，别改口径）
----------------------------------
并发安全的实际承担者是 §5.2 的认领唯一约束 + §5.7 的 CAS 与对账优先，**不是**
本文件的任何一把锁。跨进程分布式锁 M5-a **不做**（§5.6 / §7 明列为 M5-b / 后续），
本文件**不宣称**跨进程并发安全。

时间来源 / 等待策略（**缺等待策略 ⇒ 拒绝**，复核方裁定 2026-10-10 · T02-2）
--------------------------------------------------------------------
`clock` 是**单调**时钟（默认 `time.monotonic`，可注入）。

`sleeper` **必填、无默认**（跨模块约定 §9.3 第 1 条：三个新模块内部不得直接调用
`time.sleep`）。这是被点名的缺陷形态：先前 `sleeper is None` 时**不等待却照样记账
推进并返回 wait_seconds**，结果是"限流器说要等 0.2 秒，调用方下一行就把请求发出去了"
—— 等待许可被当成已执行发出去了。现在没有等待策略就**构造不出** `TokenBucket`：

* 生产组合根 ⇒ `new_production_token_bucket()`（显式注入 `time.sleep`，真等待）；
* 测试 ⇒ 注入记录型替身（推进假时钟、断言序列），**不是**"不许睡"，而是
  "不许拿默认值冒充许可"。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from threading import Lock
from types import TracebackType
from typing import Protocol

from src.adapters.wps.ports import Cell, SheetAdapter, Worksheet, WriteReceipt

DEFAULT_RATE = 5.0  # §11.1 #7「默认 5 QPS」；**本系统的选择**，不是平台给的硬性限制。

#: **生产组合根**要注入的等待策略：真等待 `time.sleep`（引用，不在导入时调用 ——
#: 跨模块约定 §9.3 第 1 条「三个新模块内部不得直接调用 `time.sleep`」）。
PRODUCTION_SLEEPER: Callable[[float], None] = time.sleep


def new_production_token_bucket(
    *, rate: float = DEFAULT_RATE, capacity: float | None = None
) -> TokenBucket:
    """生产组合根：**显式**注入 `PRODUCTION_SLEEPER`（真等待），不使用默认值。

    故意写成工厂而不是"默认参数"：默认参数会让"忘了注入等待策略"静默通过，
    而裁定要求这种缺失应当**被拒绝**。
    """
    return TokenBucket(
        rate=rate,
        capacity=capacity,
        clock=time.monotonic,
        sleeper=PRODUCTION_SLEEPER,
    )


class LockLike(Protocol):
    """只要求 `acquire` / `release` 的最小锁协议（便于测试注入替身）。"""

    def acquire(self) -> bool: ...
    def release(self) -> None: ...
    def __enter__(self) -> bool: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> None: ...


class TokenBucket:
    """令牌桶：按固定速率补充令牌，取不到就**真的等待**，把「等了多久」返回给调用方。

    `capacity` 默认等于 `rate`（允许一次突发到 1 秒的量）。一次申请的令牌数
    超过 `capacity` ⇒ **明确报错**，绝不静默死等。

    `sleeper` **必填**：缺等待策略时连桶都构造不出来，于是"返回值被当成已等待"
    这条路径**不存在**（复核方裁定 T02-2 点名的缺陷就是它）。
    """

    def __init__(
        self,
        *,
        sleeper: Callable[[float], None],
        rate: float = DEFAULT_RATE,
        capacity: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if rate <= 0:
            raise ValueError(f"rate 必须为正，收到 {rate}")
        resolved_capacity = float(rate) if capacity is None else float(capacity)
        if resolved_capacity <= 0:
            raise ValueError(f"capacity 必须为正，收到 {capacity}")
        self._rate = float(rate)
        self._capacity = resolved_capacity
        self._clock = clock
        self._sleeper = sleeper
        self._tokens = resolved_capacity
        self._updated = clock()

    def acquire(self, tokens: float = 1.0) -> float:
        """取 `tokens` 个令牌，返回**等待时长**（秒）。断言序列用这个值。

        令牌够 ⇒ 立即放行，返回 `0.0`；不够 ⇒ 先把该等多久交给 `sleeper`
        **真正等待**，再按「已等待这么久」记账并清空余额 —— 返回值与"确实等过了"
        是**同一件事**（注入的 `sleeper` 决定怎么等：真睡 / 推进假时钟）。
        """
        if tokens <= 0:
            raise ValueError(f"tokens 必须为正，收到 {tokens}")
        if tokens > self._capacity:
            raise ValueError(
                f"一次申请 {tokens} 个令牌超过桶容量 {self._capacity}：永远取不到，"
                "故明确报错而不是静默死等"
            )
        now = self._clock()
        self._refill(now)
        if self._tokens >= tokens:
            self._tokens -= tokens
            return 0.0
        wait_seconds = (tokens - self._tokens) / self._rate
        self._sleeper(wait_seconds)
        # 记账：把已等待的时间折算进内部时间戳，并把余额清空（借支的部分已被本次吃掉）。
        # 若 `sleeper` 真的推进了时钟（生产：time.sleep；测试：假时钟替身），这里的
        # 记账与真实经过时间**正好重合**，不会重复计时。
        self._updated += wait_seconds
        self._tokens = 0.0
        return wait_seconds

    def available(self) -> float:
        """当前可用令牌数（先按注入时钟补桶，再读数）。"""
        self._refill(self._clock())
        return self._tokens

    def _refill(self, now: float) -> None:
        elapsed = now - self._updated
        if elapsed > 0:
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._updated = now


class TargetSerializer:
    """按 `target_identity` 分桶的**单进程**串行化（§5.6）。

    **不宣称**跨进程并发安全：跨进程那件事由认领唯一约束 + CAS 承担，
    分布式锁属 M5-b / 后续，M5-a 不做。
    """

    def __init__(self, lock_factory: Callable[[], LockLike] = Lock) -> None:
        self._lock_factory = lock_factory
        self._locks: dict[str, LockLike] = {}
        # 注册表锁必须**用真锁**（这里是 `threading.Lock`），**不能**走 `self._lock_factory()`：
        #   * factory 是可注入的，测试替身的 `acquire` 恒真 ⇒ 挡不住**真竞态**；而这里要挡的
        #     正是"两线程首次同时命中同一 target、各造一把锁"这个真竞态（C-1）；
        #   * 它也不是"某个 target 的锁"，不该被算进"每 target 一把锁"的计数 —— 否则会污染
        #     "factory 被调用了几次"这类断言。
        self._registry_lock = Lock()

    @contextmanager
    def serialize(self, target_identity: str) -> Iterator[None]:
        """同一 `target_identity` 的临界区在**本进程内**互斥。"""
        lock = self._lock_for(target_identity)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    def _lock_for(self, target_identity: str) -> LockLike:
        """取该 target 的锁。**注册表锁内双检**是这个方法的全部要点：

        先读一次（快路径，不抢锁）；没命中才进注册表锁，进去后**再读一次** —— 前一个线程
        可能已经把锁建好存表了。少了双检 ⇒ 两个线程首次撞同一 target 会各造一把锁，
        那一瞬间同 target 的写入就**没被串行化**（正是本文件的职责所在）。
        """
        lock = self._locks.get(target_identity)
        if lock is not None:
            return lock
        with self._registry_lock:
            lock = self._locks.get(target_identity)  # 双检：进来之前别人可能已建好
            if lock is None:
                lock = self._lock_factory()
                self._locks[target_identity] = lock
            return lock


class RateLimitedSheetAdapter:
    """`SheetAdapter` 装饰器：每次**真实**调用前先取令牌（写方法再按目标串行化）。

    关于 `target_identity`：协议方法只收到 `file_id` / `sheet_id`，没有
    `target_identity` 入参，故本装饰器按 `"{file_id}::{sheet_id}"` 分桶 ——
    **同一张表的写入互相串行**正是 §5.6 想要的效果。调用方若另有口径，自己
    包一层 `TargetSerializer` 即可，本装饰器不猜业务标识。
    """

    def __init__(
        self,
        inner: SheetAdapter,
        *,
        bucket: TokenBucket,
        serializer: TargetSerializer | None = None,
    ) -> None:
        self._inner = inner
        self._bucket = bucket
        self._serializer = serializer

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        self._bucket.acquire()
        return self._inner.list_worksheets(file_id)

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        self._bucket.acquire()
        return self._inner.find_rows(file_id, sheet_id, locator)

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self._bucket.acquire()
        with self._serialize(file_id, sheet_id):
            return self._inner.append_rows(file_id, sheet_id, rows)

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self._bucket.acquire()
        with self._serialize(file_id, sheet_id):
            return self._inner.update_rows(file_id, sheet_id, row_key, rows)

    @contextmanager
    def _serialize(self, file_id: str, sheet_id: str) -> Iterator[None]:
        if self._serializer is None:
            yield
            return
        with self._serializer.serialize(f"{file_id}::{sheet_id}"):
            yield
