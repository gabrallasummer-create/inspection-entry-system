"""M5-a 阶段 3：token 生命周期 —— 缓存 / 续期 / 脱敏日志（范围 §7、§8.4）。

本模块**不发**任何真实请求：换取（`refresher`）与持久化（`saver`）全部由组合根
注入，本模块只负责三件事 —— **什么时候该换**、**换了以后怎么记账**、**记什么**。

六条来自 §7 的硬约定（逐条对应，不自行放宽）
--------------------------------------------
1. 正常：进程内缓存；`expires_at` 前 **600 秒**（可配、可注入）触发续期。
2. 续期成功：更新缓存 + `expires_at`。R-收紧后的口径是「**本系统不再使用旧
   token**」，本模块据此在续期成功后**立即**换掉缓存里的那一份。
3. 续期失败：判 `AUTH_FAILED` ⇒ 触发重新授权，**不得**返回已过期 token
   —— 因此续期结果若本身就已过期，同样判失败。
4. 并发刷新：**单进程**锁保护，同一时刻只允许一个刷新，其余等待并**复用**结果。
   跨进程分布式锁 **M5-a 不做**（§7 明写列为 M5-b / 后续）—— 本模块**不宣称**
   跨进程并发安全；那个问题的真正承担者是认领唯一约束与 CAS，不是这把锁。
5. 刷新结果保存失败：**必须视为失败**（不能「内存里有了就算成功」）⇒ 否则重启后
   拿到空 token 却以为有效。`saver` 返回 `False` 或抛错 ⇒ 缓存**一个字节都不动**。
6. 无 `refresh_token`：判 `AUTH_FAILED` 走完整授权，**不**用 client_credentials
   之类旁路。

日志约束（§7 硬约束；`log_fields()` 是本模块**唯一**的对外日志出口）
-----------------------------------------------------------------------
只记：token **指纹**（`sha256` 前 12 位）、`expires_at`、刷新次数、失败原因码。
**绝不**记 `access_token` / `refresh_token` / `AppSecret` 原文，也不记把它们拼进
URL 的完整请求串（kdocs 的 token 走 Query ⇒ 记录前必须先 `redact_query_token`）。

时间来源
--------
「现在几点」一律来自注入的 `clock`；本模块内部**不**调用 `datetime.now`
（跨模块约定 §9.3 第 1 条）。测试传固定 / 可推进时钟，不需要真实 sleep。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from types import TracebackType
from typing import Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.adapters.wps.errors import ErrorCode, WpsSyncError

# ---- 常量（同时是默认值，避免把构造调用写进形参默认值） --------------------
DEFAULT_REFRESH_MARGIN_SECONDS = 600  # §7「expires_at 前 600 秒（可配、可注入）」
DEFAULT_FINGERPRINT_LENGTH = 12  # §7「sha256 前 12 位」
DEFAULT_TOKEN_QUERY_PARAM = "access_token"  # kdocs 的 token 走 Query ⇒ 记录前要脱敏
REDACTED_MARK = "***"

# 失败原因码：只进 `log_fields()` 与异常 `detail`，**不**带任何 token 原文。
FAILURE_NO_REFRESH_TOKEN = "NO_REFRESH_TOKEN"
FAILURE_REFRESH_FAILED = "REFRESH_FAILED"
FAILURE_TOKEN_PERSIST_FAILED = "TOKEN_PERSIST_FAILED"
FAILURE_EMPTY_ACCESS_TOKEN = "EMPTY_ACCESS_TOKEN"
FAILURE_REFRESHED_TOKEN_EXPIRED = "REFRESHED_TOKEN_ALREADY_EXPIRED"


class LockLike(Protocol):
    """只要求 `acquire` / `release` 的最小锁协议（便于测试注入替身）。

    用协议而不是具体类型，是为了让 `threading.Lock` 与测试里的记录型替身
    都能被同一个参数接受。
    """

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


@dataclass(frozen=True)
class TokenRecord:
    """一份 token 记录。

    `refresh_token` 为空串 ⇒ 无 refresh_token ⇒ 判 `AUTH_FAILED` 走完整授权
    （§7 末行），**不**走 client_credentials 之类旁路。
    """

    access_token: str
    refresh_token: str
    expires_at: datetime


@dataclass(frozen=True)
class TokenStoreConfig:
    """token 续期的可调项。全部有默认值，全部可注入。"""

    refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS
    fingerprint_length: int = DEFAULT_FINGERPRINT_LENGTH
    token_query_param: str = DEFAULT_TOKEN_QUERY_PARAM


DEFAULT_TOKEN_STORE_CONFIG = TokenStoreConfig()


def token_fingerprint(raw: str, length: int = DEFAULT_FINGERPRINT_LENGTH) -> str:
    """`sha256(raw)` 的前 `length` 位 hex（§7「token 指纹」）。

    只产生指纹，**不**回传原文。`length <= 0` ⇒ 空串（没有指纹可记）。
    """
    if length <= 0:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:length]


def redact_query_token(url: str, param: str = DEFAULT_TOKEN_QUERY_PARAM) -> str:
    """把 `url` 的 Query 里 `param` 的值替换为 `***`（C5-6 / §7）。

    不认识的形态（没有 Query、Query 里没有这个参数、参数名为空）**原样返回**，
    **不猜** —— 猜错的脱敏等于没脱敏。
    """
    parts = urlsplit(url)
    if not parts.query or not param:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if param not in [key for key, _value in pairs]:
        return url
    redacted = [(key, REDACTED_MARK if key == param else value) for key, value in pairs]
    query = urlencode(redacted)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


class TokenStore:
    """进程内 token 缓存 + **单进程**刷新锁 + 指纹日志（§7）。

    「同一时刻只允许一个刷新，其余等待并复用结果」由注入的 `lock` 保证；
    本锁**不宣称**跨进程并发安全 —— 跨进程分布式锁 M5-a 不做，列为 M5-b / 后续。
    """

    def __init__(
        self,
        initial: TokenRecord | None,
        *,
        clock: Callable[[], datetime],
        refresher: Callable[[str], TokenRecord],
        saver: Callable[[TokenRecord], bool],
        config: TokenStoreConfig = DEFAULT_TOKEN_STORE_CONFIG,
        lock: LockLike | None = None,
    ) -> None:
        """`initial` 为空 ⇒ 第一次取 token 必须续期；没有 refresh_token ⇒ 判失败。

        `clock` / `refresher` / `saver` **必传**：本模块不内置任何真实 OAuth 与
        任何持久化（分层约束：适配层不得自己挑起凭据来源）。
        """
        self._config = config
        self._clock = clock
        self._refresher = refresher
        self._saver = saver
        # 单进程锁：**不宣称**跨进程并发安全（分布式锁属 M5-b）。
        self._lock: LockLike = Lock() if lock is None else lock
        self._record: TokenRecord | None = initial
        self._refresh_count = 0
        self._invalidated = False
        self._last_failure_code = ""

    # -------------------------------------------------------------- 对外方法

    def access_token(self) -> str:
        """当前可用 token；需要续期 ⇒ 续期。**绝不**返回已过期 token（§7 第 3 行）。"""
        with self._lock:
            record = self._current_or_refresh_locked()
        return record.access_token

    def needs_refresh(self, now: datetime) -> bool:
        """`expires_at - now < refresh_margin_seconds` ⇒ True。

        另两种情形一律 True：缓存为空；已被 `invalidate()` 判失效。
        本方法**不加锁**（纯读取），以便在 `refresher` 回调里调用也不会自锁。
        """
        if self._record is None or self._invalidated:
            return True
        remaining = (self._record.expires_at - now).total_seconds()
        return remaining < float(self._config.refresh_margin_seconds)

    def refresh(self, force: bool = False) -> TokenRecord:
        """续期。**单进程**锁保护：同一时刻只允许一个刷新，其余等待并**复用**结果。

        `force=True` 强制续期（401 后由 `invalidate()` + 本方法使用）。
        `saver` 失败 / 无 refresh_token / 换回的 token 本身就是废的 ⇒ 抛
        `WpsSyncError(AUTH_FAILED, ...)`，缓存**保持不变**。
        """
        with self._lock:
            if not force:
                current = self._record
                if current is not None and not self.needs_refresh(self._clock()):
                    return current
            return self._refresh_locked()

    def invalidate(self) -> None:
        """401 之后调用：令缓存失效，下次取 token **强制**续期（§5.4 P3）。

        只置失效标记，**不**丢掉 `refresh_token` —— 丢掉它就只能走完整授权，
        那就不是「续期后重试一次」了。
        """
        self._invalidated = True

    def refresh_count(self) -> int:
        """**成功**续期的次数（保存失败不计，§7 第 5 行：保存失败就是失败）。

        并发用例据此断言「只刷一次」。
        """
        return self._refresh_count

    def last_failure_code(self) -> str:
        """最近一次失败的原因码；从未失败 ⇒ 空串。只含码，**不**含原文。"""
        return self._last_failure_code

    def fingerprint(self) -> str:
        """当前 token 的指纹；缓存为空 ⇒ 空串（没有 token 就没有指纹）。"""
        record = self._record
        if record is None:
            return ""
        return token_fingerprint(record.access_token, self._config.fingerprint_length)

    def log_fields(self) -> Mapping[str, str]:
        """**唯一**的对外日志出口：只含指纹 / `expires_at` / 刷新次数 / 失败原因码。

        **绝不**含 `access_token` / `refresh_token` / `AppSecret` 原文（§7 硬约束）。
        """
        record = self._record
        return {
            "token_fingerprint": self.fingerprint(),
            "expires_at": "" if record is None else record.expires_at.isoformat(),
            "refresh_count": str(self._refresh_count),
            "last_failure_code": self._last_failure_code,
        }

    # ---------------------------------------------------------------- 内部

    def _current_or_refresh_locked(self) -> TokenRecord:
        """调用方**必须**已持有 `self._lock`。"""
        current = self._record
        if current is not None and not self.needs_refresh(self._clock()):
            return current
        return self._refresh_locked()

    def _refresh_locked(self) -> TokenRecord:
        """真正的一次续期。调用方**必须**已持有 `self._lock`。"""
        current = self._record
        if current is None or not current.refresh_token:
            # 无 refresh_token ⇒ AUTH_FAILED 走完整授权，**不**走旁路（§7 末行）。
            self._last_failure_code = FAILURE_NO_REFRESH_TOKEN
            raise WpsSyncError(ErrorCode.AUTH_FAILED, FAILURE_NO_REFRESH_TOKEN)

        try:
            fresh = self._refresher(current.refresh_token)
        except WpsSyncError as exc:
            # 已经是本系统的错误 ⇒ 原样冒泡，只是把码记下来供日志。
            self._last_failure_code = str(exc.code.value)
            raise
        except Exception as exc:
            self._last_failure_code = FAILURE_REFRESH_FAILED
            raise WpsSyncError(ErrorCode.AUTH_FAILED, FAILURE_REFRESH_FAILED) from exc

        now = self._clock()
        if not fresh.access_token:
            self._last_failure_code = FAILURE_EMPTY_ACCESS_TOKEN
            raise WpsSyncError(ErrorCode.AUTH_FAILED, FAILURE_EMPTY_ACCESS_TOKEN)
        if fresh.expires_at <= now:
            # 换回来的就已经过期 ⇒ 不得返回它（§7 第 3 行）。
            self._last_failure_code = FAILURE_REFRESHED_TOKEN_EXPIRED
            raise WpsSyncError(ErrorCode.AUTH_FAILED, FAILURE_REFRESHED_TOKEN_EXPIRED)

        try:
            saved = self._saver(fresh)
        except Exception as exc:
            self._last_failure_code = FAILURE_TOKEN_PERSIST_FAILED
            raise WpsSyncError(ErrorCode.AUTH_FAILED, FAILURE_TOKEN_PERSIST_FAILED) from exc
        if not saved:
            # 「内存里有了就算成功」是**明确禁止**的（§7 第 5 行）。
            self._last_failure_code = FAILURE_TOKEN_PERSIST_FAILED
            raise WpsSyncError(ErrorCode.AUTH_FAILED, FAILURE_TOKEN_PERSIST_FAILED)

        self._record = fresh
        self._invalidated = False
        self._refresh_count += 1
        self._last_failure_code = ""
        return fresh
