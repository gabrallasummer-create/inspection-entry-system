"""Atomic login storage contract and default memory backend (stdlib only).

Stores hashes of state/code/session identifiers, never OAuth tokens. Authentication
state is not a business permission. All operations share one semantic algorithm.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol, TypeVar


class LoginStoreUnavailable(Exception):
    def __init__(self) -> None:
        super().__init__("LOGIN_STORE_UNAVAILABLE")


class StoreResult(Enum):
    OK = "OK"
    REJECTED = "REJECTED"
    CAPACITY = "CAPACITY"


@dataclass(frozen=True, slots=True)
class NamespaceConfig:
    app_id: str
    company_id: str
    origin: str
    redirect_uri: str
    capacity: int
    browser_origin: str | None = None

    def __post_init__(self) -> None:
        if any(
            not isinstance(v, str) or not v or len(v) > 4096
            for v in (self.app_id, self.company_id, self.origin, self.redirect_uri)
        ):
            raise LoginStoreUnavailable()
        if type(self.capacity) is not int or not 1 <= self.capacity <= 10000:
            raise LoginStoreUnavailable()
        if self.browser_origin is not None and (
            not isinstance(self.browser_origin, str)
            or not self.browser_origin
            or len(self.browser_origin) > 4096
        ):
            raise LoginStoreUnavailable()


@dataclass(frozen=True, slots=True, repr=False)
class StoredSession:
    identity: tuple[str, str]
    csrf_token: str = field(repr=False)
    expires_at: float
    authenticated_at: float | None = field(default=None, repr=False)


class LoginStore(Protocol):
    namespace: NamespaceConfig

    def put_state(
        self, *, state_hash: str, binding_hash: str, now: float, expires_at: float, capacity: int
    ) -> StoreResult: ...
    def consume_state_code(
        self,
        *,
        state_hash: str,
        binding_hash: str,
        code_hash: str | None,
        denied: bool,
        now: float,
        code_expires_at: float,
        capacity: int,
    ) -> StoreResult: ...
    def rotate_session(
        self,
        *,
        sid_hash: str,
        old_sid_hash: str | None,
        session: StoredSession,
        now: float,
        capacity: int,
    ) -> StoreResult: ...
    def get_session(self, *, sid_hash: str, now: float) -> StoredSession | None: ...
    def delete_session(self, *, sid_hash: str, csrf_hash: str, now: float) -> StoreResult: ...


@dataclass
class _State:
    last_now: float = 0.0
    states: dict[str, tuple[str, float]] = field(default_factory=dict)
    codes: dict[str, float] = field(default_factory=dict)
    sessions: dict[str, StoredSession] = field(default_factory=dict)


T = TypeVar("T")


def _digest(value: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise LoginStoreUnavailable()


def _number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _session_times_valid(session: StoredSession, now: float) -> bool:
    """Validate before conversion; None is missing evidence, never a derived time."""
    try:
        return _number(session.expires_at) and (
            session.authenticated_at is None
            or (
                _number(session.authenticated_at)
                and session.authenticated_at <= now
                and session.authenticated_at < session.expires_at
            )
        )
    except (TypeError, OverflowError):
        return False


class MemoryLoginStore:
    def __init__(self, namespace: NamespaceConfig) -> None:
        if not isinstance(namespace, NamespaceConfig):
            raise LoginStoreUnavailable()
        self.namespace = namespace
        self._state = _State()
        self._lock = threading.RLock()

    def _transaction(self, operation: Callable[[_State], T]) -> T:
        with self._lock:
            pending = copy.deepcopy(self._state)
            result = operation(pending)
            self._state = pending
            return result

    def _prepare(self, s: _State, now: float, capacity: int | None = None) -> None:
        if (
            not _number(now)
            or now < s.last_now
            or capacity is not None
            and (type(capacity) is not int or capacity != self.namespace.capacity)
        ):
            raise LoginStoreUnavailable()
        if any(
            not isinstance(session, StoredSession) or not _session_times_valid(session, s.last_now)
            for session in s.sessions.values()
        ):
            raise LoginStoreUnavailable()
        s.last_now = now
        s.states = {k: v for k, v in s.states.items() if now < v[1]}
        s.codes = {k: v for k, v in s.codes.items() if now < v}
        s.sessions = {k: v for k, v in s.sessions.items() if now < v.expires_at}

    def put_state(
        self, *, state_hash: str, binding_hash: str, now: float, expires_at: float, capacity: int
    ) -> StoreResult:
        _digest(state_hash)
        _digest(binding_hash)

        def action(s: _State) -> StoreResult:
            self._prepare(s, now, capacity)
            if not _number(expires_at) or expires_at <= now:
                raise LoginStoreUnavailable()
            if state_hash == binding_hash or state_hash in s.states:
                return StoreResult.REJECTED
            if len(s.states) >= capacity:
                return StoreResult.CAPACITY
            s.states[state_hash] = (binding_hash, expires_at)
            return StoreResult.OK

        return self._transaction(action)

    def consume_state_code(
        self,
        *,
        state_hash: str,
        binding_hash: str,
        code_hash: str | None,
        denied: bool,
        now: float,
        code_expires_at: float,
        capacity: int,
    ) -> StoreResult:
        _digest(state_hash)
        _digest(binding_hash)
        if code_hash is not None:
            _digest(code_hash)

        def action(s: _State) -> StoreResult:
            self._prepare(s, now, capacity)
            if type(denied) is not bool or not _number(code_expires_at) or code_expires_at <= now:
                raise LoginStoreUnavailable()
            saved = s.states.get(state_hash)
            if saved is None or not hmac.compare_digest(saved[0], binding_hash):
                return StoreResult.REJECTED
            del s.states[state_hash]
            if denied or code_hash is None or code_hash in s.codes:
                return StoreResult.REJECTED
            if len(s.codes) >= capacity:
                return StoreResult.CAPACITY
            s.codes[code_hash] = code_expires_at
            return StoreResult.OK

        return self._transaction(action)

    def rotate_session(
        self,
        *,
        sid_hash: str,
        old_sid_hash: str | None,
        session: StoredSession,
        now: float,
        capacity: int,
    ) -> StoreResult:
        _digest(sid_hash)
        if old_sid_hash is not None:
            _digest(old_sid_hash)

        def action(s: _State) -> StoreResult:
            self._prepare(s, now, capacity)
            if (
                not isinstance(session, StoredSession)
                or not _session_times_valid(session, now)
                or session.expires_at <= now
                or type(session.identity) is not tuple
                or len(session.identity) != 2
                or session.identity[0] != self.namespace.company_id
                or any(not isinstance(x, str) or not x or len(x) > 4096 for x in session.identity)
                or not isinstance(session.csrf_token, str)
                or not 32 <= len(session.csrf_token) <= 256
                or any(
                    c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
                    for c in session.csrf_token
                )
            ):
                raise LoginStoreUnavailable()
            if (
                sid_hash == old_sid_hash
                or sid_hash in s.sessions
                or any(
                    hmac.compare_digest(v.csrf_token, session.csrf_token)
                    for v in s.sessions.values()
                )
            ):
                return StoreResult.REJECTED
            occupied = len(s.sessions) - int(old_sid_hash in s.sessions)
            if occupied >= capacity:
                return StoreResult.CAPACITY
            if old_sid_hash is not None:
                s.sessions.pop(old_sid_hash, None)
            s.sessions[sid_hash] = replace(
                session,
                expires_at=float(session.expires_at),
                authenticated_at=None
                if session.authenticated_at is None
                else float(session.authenticated_at),
            )
            return StoreResult.OK

        return self._transaction(action)

    def get_session(self, *, sid_hash: str, now: float) -> StoredSession | None:
        _digest(sid_hash)

        def action(s: _State) -> StoredSession | None:
            self._prepare(s, now)
            return s.sessions.get(sid_hash)

        return self._transaction(action)

    def delete_session(self, *, sid_hash: str, csrf_hash: str, now: float) -> StoreResult:
        _digest(sid_hash)
        _digest(csrf_hash)

        def action(s: _State) -> StoreResult:
            self._prepare(s, now)
            session = s.sessions.get(sid_hash)
            if session is None or not hmac.compare_digest(
                hashlib.sha256(session.csrf_token.encode()).hexdigest(), csrf_hash
            ):
                return StoreResult.REJECTED
            del s.sessions[sid_hash]
            return StoreResult.OK

        return self._transaction(action)
