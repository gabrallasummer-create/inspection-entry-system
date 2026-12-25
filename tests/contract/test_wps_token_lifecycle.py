"""M5-a 阶段 3 / T02：token 生命周期契约（范围 §7、§8.4；C5 组（`-` 之前为空缺）。

命中 §12 的这些条目（设计稿 §6 记为「C5 token 生命周期 0/6，全缺」）：

* `C5-1` 到期前 600 秒触发续期（可配、可注入）
* `C5-2` 续期失败 ⇒ `AUTH_FAILED` ⇒ **不得**返回已过期 token
* `C5-3` 并发刷新只刷一次（另有**单线程确定性**版本<｜hy_place▁holder▁no▁813｜>戳同一条性质）
* `C5-4` 刷新结果保存失败 ⇒ **必须视为失败**
* `C5-5`（本文件补充）无 `refresh_token` ⇒ `AUTH_FAILED` 走完整授权
* `C5-6` 日志脱敏：只记指纹 / `expires_at` / 刷新次数 / 失败原因码

反向验证纪律（本文件怎么证明自己会红）
--------------------------------
每条断言都针对**一个可被改坏的性质**，后续在
`outputs/m5a-stage3-verify/` 的变异轮里逐个反向验证：**仓库内不施加任何变异**。
所有涉时**一律注入**：没有 `time.sleep()`，没有真实 OAuth，没有真实持久化。

并发用例的诚实边界
------------------
`test_c5_3_concurrent_refresh_only_refreshes_once` 是**多线程**用例：在正确实现下它
**无论调度如何**都是绿的（唯一例外见下文「并发用例的诚实边界」）；在「去掉刷新锁」的变异体下它是否红
取决于线程能否挤进临界区 —— 我用「屏障 + 双事件」把重叠窗口拉到最大，但**不宣称**
形式上的确定性。为此另配一条**单线程、完全确定性**的
`test_c5_3b_refresh_reuses_fresh_result` 戳同一条性质的可判决部分。
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta
from urllib.parse import unquote

import pytest

from src.adapters.wps.errors import ErrorCode, WpsSyncError
from src.adapters.wps.token_store import (
    DEFAULT_TOKEN_QUERY_PARAM,
    FAILURE_EMPTY_ACCESS_TOKEN,
    FAILURE_NO_REFRESH_TOKEN,
    FAILURE_REFRESH_FAILED,
    FAILURE_REFRESHED_TOKEN_EXPIRED,
    FAILURE_TOKEN_PERSIST_FAILED,
    REDACTED_MARK,
    TokenRecord,
    TokenStore,
    TokenStoreConfig,
    redact_query_token,
    token_fingerprint,
)

T0 = datetime(2026, 10, 10, 8, 0, 0)
SECRET = "tok-SECRET-do-not-log"


class _FixedClock:
    """固定时钟：只在测试显式推进时前进（范围 §7「可注入」）。"""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


def _record(
    token: str = "tok-A", refresh: str = "rt-A", expires_at: datetime | None = None
) -> TokenRecord:
    return TokenRecord(
        access_token=token,
        refresh_token=refresh,
        expires_at=T0 + timedelta(seconds=3600) if expires_at is None else expires_at,
    )


def _store(
    initial: TokenRecord | None,
    *,
    clock: _FixedClock,
    refresher: object = None,
    saver: object = None,
    config: TokenStoreConfig | None = None,
) -> TokenStore:
    """ ""缺省的 `refresher` / `saver` 一律换成「被调用即判 Fail」的哨兵。

    这样每条用例只注入自己关心的那一个回调，不会因为「忘了给」而静默走通。
    """
    raise_ = lambda *_a: pytest.fail("本用例未预期的回调被调用")  # type: ignore[assignment]  # noqa: E731
    return TokenStore(
        initial,
        clock=clock,  # type: ignore[arg-type]
        refresher=refresher or raise_,  # type: ignore[arg-type]
        saver=saver or raise_,  # type: ignore[arg-type]
        config=config or TokenStoreConfig(),
    )


# ------------------------------------------------------------------ C5-1


def test_c5_1_needs_refresh_uses_the_injectable_margin() -> None:
    """剩余 700 秒、边际 600 秒 ⇒ 不需要续期；边际放宽到 900 秒 ⇒ 需要。"""
    clock = _FixedClock(T0)
    record = _record(expires_at=T0 + timedelta(seconds=700))
    store = _store(record, clock=clock)

    assert store.needs_refresh(clock()) is False, (
        "剩余 700 秒 > 默认边际 600 秒 ⇒ 不应触发续期（范围 §7 第 1 行）"
    )

    # **删掉过的一条不断言的断言**：原位置的
    # `assert store.needs_refresh(clock()) is False or wide.refresh_margin_seconds == 900`
    # 右操作数是刚构造出来的字面量自比较 ⇒ 恒为真 ⇒ 整条 `or` 恒为真 ⇒ **不可能红**。
    # 这是一条假绿（本项目列为一号缺陷形态）。它想说的"边际可注入"由下面两条真正覆盖：
    # 默认边际 600 ⇒ False（本用例第一句已断言）；边际 900 ⇒ True（下一句）。
    wide = TokenStoreConfig(refresh_margin_seconds=900)
    wide_store = _store(record, clock=clock, config=wide)
    assert wide_store.needs_refresh(clock()) is True, "边际可注入 ⇒ 放宽后应触发续期"


def test_c5_1b_refresh_replaces_the_cache_and_reports_the_new_fingerprint() -> None:
    """续期成功 ⇒ 缓存立即换成新 token（§7「本系统不再使用旧 token」）。"""
    clock = _FixedClock(T0)
    initial = _record(token="tok-old", expires_at=T0 + timedelta(seconds=10))
    store = _store(
        initial,
        clock=clock,
        refresher=lambda _rt: _record(
            token="tok-new", refresh="rt-B", expires_at=T0 + timedelta(seconds=3600)
        ),
        saver=lambda _rec: True,
    )

    assert store.access_token() == "tok-new"
    assert store.access_token() != "tok-old"
    assert store.fingerprint() == token_fingerprint("tok-new")
    assert store.refresh_count() == 1


# ------------------------------------------------------------------ C5-2


def test_c5_2_refresh_failure_is_auth_failed_and_never_returns_stale_token() -> None:
    """续期失败 ⇒ `AUTH_FAILED`，且比对的旧 token 也不得被 `access_token()` 返回。"""
    clock = _FixedClock(T0)
    initial = _record(token="tok-old", expires_at=T0 + timedelta(seconds=10))
    store = _store(
        initial,
        clock=clock,
        refresher=lambda _rt: (_ for _ in ()).throw(
            WpsSyncError(ErrorCode.AUTH_FAILED, "上游拒绝")
        ),
        saver=lambda _rec: pytest.fail("续期都失败了，saver 不该被调用"),
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    assert caught.value.code is ErrorCode.AUTH_FAILED
    assert store.refresh_count() == 0, "失败不计数（§7 第 5 行）"
    assert store.last_failure_code() == ErrorCode.AUTH_FAILED.value, "本系统的错误原样记录其码"


def test_c5_2b_unexpected_refresher_exception_is_wrapped_as_auth_failed() -> None:
    """非本系统的异常 ⇒ 包成 `AUTH_FAILED/REFRESH_FAILED`，**不**把陌生类型放出去。"""
    clock = _FixedClock(T0)
    store = _store(
        _record(expires_at=T0 + timedelta(seconds=10)),
        clock=clock,
        refresher=lambda _rt: (_ for _ in ()).throw(RuntimeError("kaboom")),
        saver=lambda _rec: True,
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    assert caught.value.code is ErrorCode.AUTH_FAILED
    assert caught.value.detail == FAILURE_REFRESH_FAILED
    assert store.last_failure_code() == FAILURE_REFRESH_FAILED


# ------------------------------------------------------------------ C5-3（并发只刷一次）


def test_c5_3b_refresh_reuses_fresh_result() -> None:
    """**单线程确定性**：续期成功后再次取 token 不得再刷一次（C5-3 的可判决部分）。"""
    clock = _FixedClock(T0)
    calls: list[str] = []
    store = _store(
        _record(token="tok-old", expires_at=T0 + timedelta(seconds=10)),
        clock=clock,
        refresher=lambda rt: (
            calls.append(rt)
            or _record(token="tok-new", refresh="rt-B", expires_at=T0 + timedelta(seconds=3600))
        ),
        saver=lambda _rec: True,
    )

    assert store.access_token() == "tok-new"
    assert store.refresh() == store._record  # type: ignore[attr-defined]
    assert store.access_token() == "tok-new"
    assert calls == ["rt-A"], f"续期只应发生一次，实际 {calls}"
    assert store.refresh_count() == 1


def test_c5_3_concurrent_refresh_only_refreshes_once() -> None:
    """并发取 token 时只刷一次（§7 第 4 行；**单进程**锁，不宣称跨进程）。

    同步协议（不用 `time.sleep`）：屏障让 N 个线程同时放行；刷新回调进入后 挂起在
    `release` 上，主线程确认「已有人进入刷新」后才放行 ⇒ 重叠窗口被拉到最大。
    """
    workers = 4
    clock = _FixedClock(T0)
    calls: list[str] = []
    entered = threading.Event()
    release = threading.Event()
    settled = threading.Event()
    probed: list[int] = []

    def refresher(refresh_token: str) -> TokenRecord:
        calls.append(refresh_token)
        entered.set()
        release.wait(timeout=5.0)
        return _record(token="tok-new", refresh="rt-B", expires_at=T0 + timedelta(seconds=3600))

    store = _store(
        _record(token="tok-old", expires_at=T0 + timedelta(seconds=10)),
        clock=clock,
        refresher=refresher,
        saver=lambda _rec: True,
    )

    barrier = threading.Barrier(workers + 1)
    gotten: list[str] = []
    failures: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            # 先做一次**只读**探路，保证每个线程都已推进到调用点附近，再把 .probe 记下来。
            probed.append(1)
            if len(probed) == workers:
                settled.set()
            gotten.append(store.access_token())
        except BaseException as exc:  # pragma: no cover - 仅在实现有问题时走到
            failures.append(exc)
            barrier.abort()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=5.0)
    assert entered.wait(timeout=5.0), "没有任何线程进入刷新回调（同步协议失效）"
    settled.wait(timeout=5.0)
    release.set()
    for thread in threads:
        thread.join(timeout=5.0)

    assert not failures, f"工作线程异常：{failures!r}"
    assert calls == ["rt-A"], f"并发下刷新回调只应被调用一次，实际 {len(calls)} 次：{calls}"
    assert store.refresh_count() == 1
    assert gotten and set(gotten) == {"tok-new"}, f"所有线程都应复用同一个新 token，实际 {gotten}"


# ------------------------------------------------------------------ C5-4（保存失败 ⇒ 失败）


def test_c5_4_token_persist_failure_is_not_success_and_cache_is_untouched() -> None:
    """`saver` 返回 `False` ⇒ `TOKEN_PERSIST_FAILED`，缓存**一个字节都不动**。"""
    clock = _FixedClock(T0)
    initial = _record(token="tok-old", expires_at=T0 + timedelta(seconds=10))
    store = _store(
        initial,
        clock=clock,
        refresher=lambda _rt: _record(
            token="tok-new", refresh="rt-B", expires_at=T0 + timedelta(seconds=3600)
        ),
        saver=lambda _rec: False,
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    assert caught.value.code is ErrorCode.AUTH_FAILED
    assert caught.value.detail == FAILURE_TOKEN_PERSIST_FAILED
    assert store.last_failure_code() == FAILURE_TOKEN_PERSIST_FAILED
    assert store.refresh_count() == 0, "「内存里有了就算成功」是明确禁止的（§7 第 5 行）"
    assert store.fingerprint() == token_fingerprint("tok-old"), "保存失败 ⇒ 缓存必须原样不动"
    assert store._record == initial  # type: ignore[attr-defined]


def test_c5_4b_token_persist_exception_is_not_success() -> None:
    """`saver` 抛错（不是返回 False）同样 ⇒ `TOKEN_PERSIST_FAILED`，且缓存不动。"""
    clock = _FixedClock(T0)
    initial = _record(token="tok-old", expires_at=T0 + timedelta(seconds=10))

    def boom(_rec: TokenRecord) -> bool:
        raise RuntimeError("disk full")

    store = _store(
        initial,
        clock=clock,
        refresher=lambda _rt: _record(
            token="tok-new", refresh="rt-B", expires_at=T0 + timedelta(seconds=3600)
        ),
        saver=boom,
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    assert caught.value.detail == FAILURE_TOKEN_PERSIST_FAILED
    assert store.fingerprint() == token_fingerprint("tok-old")
    assert store.refresh_count() == 0


# ------------------------------------------------------------------ C5-5（无 refresh_token）


def test_c5_5_no_refresh_token_is_auth_failed_and_does_not_call_saver() -> None:
    """`refresh_token` 为空 ⇒ 判 `AUTH_FAILED` 走完整授权，**不**用 client_credentials 旁路。"""
    clock = _FixedClock(T0)
    store = _store(
        _record(token="tok-old", refresh="", expires_at=T0 + timedelta(seconds=10)),
        clock=clock,
        refresher=lambda _rt: pytest.fail("没有 refresh_token 时不得调用 refresher"),
        saver=lambda _rec: pytest.fail("没有 refresh_token 时不得调用 saver"),
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    assert caught.value.code is ErrorCode.AUTH_FAILED
    assert caught.value.detail == FAILURE_NO_REFRESH_TOKEN
    assert store.refresh_count() == 0


def test_c5_5b_no_initial_record_is_auth_failed() -> None:
    """连初始记录都没有 ⇒ 同样判 `AUTH_FAILED`（没有凭据可换）。"""
    clock = _FixedClock(T0)
    store = _store(
        None,
        clock=clock,
        refresher=lambda _rt: pytest.fail("无初始记录 ⇒ 没有 refresh_token，不得调用 refresher"),
        saver=lambda _rec: pytest.fail("无初始记录 ⇒ 不得调用 saver"),
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    assert caught.value.detail == FAILURE_NO_REFRESH_TOKEN
    assert store.fingerprint() == "", "没有 token 就没有指纹（不得编造）"


# ------------------------------------------------------------------ 换回的 token 本身是废的


def test_c5_2c_empty_access_token_is_rejected() -> None:
    """换回的 `access_token` 为空 ⇒ `EMPTY_ACCESS_TOKEN`，缓存不动。"""
    clock = _FixedClock(T0)
    initial = _record(token="tok-old", expires_at=T0 + timedelta(seconds=10))
    store = _store(
        initial,
        clock=clock,
        refresher=lambda _rt: _record(
            token="", refresh="rt-B", expires_at=T0 + timedelta(seconds=3600)
        ),
        saver=lambda _rec: pytest.fail("换回空 token ⇒ 根本没到保存这一步"),
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    assert caught.value.detail == FAILURE_EMPTY_ACCESS_TOKEN
    assert store.fingerprint() == token_fingerprint("tok-old")
    assert store.refresh_count() == 0


def test_c5_2d_already_expired_refreshed_token_is_rejected() -> None:
    """换回的 token 本身就已过期 ⇒ `REFRESHED_TOKEN_ALREADY_EXPIRED`（§7 第 3 行）。"""
    clock = _FixedClock(T0)
    initial = _record(token="tok-old", expires_at=T0 + timedelta(seconds=10))
    store = _store(
        initial,
        clock=clock,
        refresher=lambda _rt: _record(
            token="tok-new", refresh="rt-B", expires_at=T0 - timedelta(seconds=1)
        ),
        saver=lambda _rec: pytest.fail("换回已过期 token ⇒ 不得保存，更不得使用"),
    )

    with pytest.raises(WpsSyncError) as caught:
        store.access_token()
    # 常量名是 `FAILURE_REFRESHED_TOKEN_EXPIRED`，其**取值**才是线上串。
    # 两边都断言：改名会红，改 wire 值也会红。
    assert caught.value.detail == FAILURE_REFRESHED_TOKEN_EXPIRED
    assert caught.value.detail == "REFRESHED_TOKEN_ALREADY_EXPIRED"
    assert store.last_failure_code() == FAILURE_REFRESHED_TOKEN_EXPIRED
    assert store.fingerprint() == token_fingerprint("tok-old")
    assert store.refresh_count() == 0


# ------------------------------------------------------------------ C5-6（日志脱敏）


def test_c5_6_log_fields_hold_exactly_four_keys_and_no_plaintext() -> None:
    """唯一日志出口：只有 4 个键，且**绝不**含 token 原文（连它的 MD5 也不行）。"""
    clock = _FixedClock(T0)
    store = _store(
        _record(token=SECRET, refresh="rt-SUPER-SECRET", expires_at=T0 + timedelta(seconds=10)),
        clock=clock,
        refresher=lambda _rt: pytest.fail("本用例不需要续期"),
        saver=lambda _rec: True,
    )
    fields = store.log_fields()

    assert set(fields) == {
        "token_fingerprint",
        "expires_at",
        "refresh_count",
        "last_failure_code",
    }, f"日志字段集不得增减，实际 {sorted(fields)}"

    blob = "\n".join(f"{key}={value}" for key, value in fields.items())
    assert SECRET not in blob, "access_token 原文进了日志（§7 硬约束）"
    assert "rt-SUPER-SECRET" not in blob, "refresh_token 原文进了日志（§7 硬约束）"
    assert fields["token_fingerprint"] == token_fingerprint(SECRET)
    assert len(fields["token_fingerprint"]) == 12, "指纹是 sha256 前 12 位（§7）"
    assert re.fullmatch(r"[0-9a-f]{12}", fields["token_fingerprint"])


def test_c5_6b_failure_code_in_log_is_code_only() -> None:
    """失败原因码进日志，但带着凭据原文的异常**不**进日志字段。"""
    clock = _FixedClock(T0)
    store = _store(
        _record(expires_at=T0 + timedelta(seconds=10)),
        clock=clock,
        refresher=lambda _rt: (_ for _ in ()).throw(RuntimeError(f"refresh 失败：{SECRET}")),
        saver=lambda _rec: True,
    )
    with pytest.raises(WpsSyncError):
        store.access_token()

    fields = store.log_fields()
    blob = "\n".join(fields.values())
    assert fields["last_failure_code"] == FAILURE_REFRESH_FAILED
    assert SECRET not in blob, "陌生异常的 str() 夹带凭据，不得进日志（§7 硬约束）"


def test_c5_6c_redact_query_token_only_touches_the_named_param() -> None:
    """Query 脱敏：只替换指定参数；不认识的形态**原样返回**，不猜。"""
    url = f"https://kdocs.example/open?{DEFAULT_TOKEN_QUERY_PARAM}={SECRET}&file=z&x=1"
    redacted = redact_query_token(url)

    assert SECRET not in redacted, "脱敏后的 URL 不得再含 token 原文（§7 / C5-6）"
    # `urlencode` 会把 `***` 百分号编码成 `%2A%2A%2A`，所以**解码后**再比对原文形态：
    # 这既钉住了"确实替换了"，也不把实现细节（要不要编码）当契约。
    assert f"{DEFAULT_TOKEN_QUERY_PARAM}={REDACTED_MARK}" in unquote(redacted)
    assert "file=z" in redacted and "x=1" in redacted, "脱敏只针对 access_token，其他参数不得动"

    plain = "https://kdocs.example/open?file=z"
    assert redact_query_token(plain) == plain, "没有该项参数 ⇒ 原样返回（猜错的脱敏等于没脱敏）"
    assert redact_query_token("https://kdocs.example/open") == "https://kdocs.example/open"
    assert redact_query_token(url, "") == url, "参数名为空 ⇒ 原样返回"


def test_c5_6d_invalidate_forces_the_next_refresh_but_keeps_refresh_token() -> None:
    """`invalidate()` 只置失效标记：**下次强制续期**，但丢不得 `refresh_token`。"""
    clock = _FixedClock(T0)
    calls: list[str] = []
    initial = _record(token="tok-old", expires_at=T0 + timedelta(seconds=3600))
    store = _store(
        initial,
        clock=clock,
        refresher=lambda rt: (
            calls.append(rt)
            or _record(token="tok-new", refresh="rt-B", expires_at=T0 + timedelta(seconds=7200))
        ),
        saver=lambda _rec: True,
    )

    assert store.needs_refresh(clock()) is False
    store.invalidate()
    assert store.needs_refresh(clock()) is True, "失效后应强制续期（§5.4 P3 行）"
    assert store.access_token() == "tok-new"
    assert calls == ["rt-A"], "丢了 refresh_token 就只能走完整授权，那就不是「续期后重试一次」了"
