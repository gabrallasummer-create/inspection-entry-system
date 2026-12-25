"""Bound, single-use login state and short-lived sessions, offline/single-process.

Authentication only: never implements ActorProvider or grants confirmation rights.
No refresh-token persistence, no distributed session or revocation guarantees.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Protocol, TypeVar
from urllib.parse import urlsplit

from src.adapters.wps.user_oauth import UserIdentity
from src.application.wps_login_store import (
    LoginStore,
    LoginStoreUnavailable,
    MemoryLoginStore,
    NamespaceConfig,
    StoredSession,
    StoreResult,
)

T = TypeVar("T")

STATE_TTL = 600.0
SESSION_TTL = 1800.0
_BATCH_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
APP_ID = os.environ.get("X20_WPS_APP_ID", "WPS_DEMO_APP_ID")
COMPANY_ID = os.environ.get("X20_WPS_COMPANY_ID", "900000009")


class LoginFailure(Exception):
    def __init__(self, code: str = "LOGIN_REJECTED") -> None:
        super().__init__(code)
        self.code = code


class LoginAuditUnavailable(Exception):
    """The HTTP composition could not save the identity event."""


class IdentityClient(Protocol):
    redirect_uri: str
    client_id: str

    def authorization_url(self, state: str) -> str: ...

    def authenticate(self, code: str) -> UserIdentity: ...


@dataclass(frozen=True, slots=True)
class LoginConfig:
    redirect_uri: str
    origin: str
    capacity: int = 1000
    # Optional explicitly trusted browser origin; None preserves HTTPS origin.
    browser_origin: str | None = None

    def __post_init__(self) -> None:
        uri, origin = urlsplit(self.redirect_uri), urlsplit(self.origin)
        if (
            uri.scheme != "https"
            or origin.scheme != "https"
            or not uri.hostname
            or uri.netloc != origin.netloc
            or uri.username is not None
            or origin.username is not None
            or uri.password is not None
            or origin.password is not None
            or uri.path != "/auth/wps/callback"
            or uri.query
            or uri.fragment
            or origin.path
            or origin.query
            or origin.fragment
            or type(self.capacity) is not int
            or not 1 <= self.capacity <= 10000
            or any(ord(c) <= 32 or ord(c) >= 127 for c in self.redirect_uri + self.origin)
        ):
            raise ValueError("invalid fixed login origin/callback")
        if self.browser_origin is not None:
            if type(self.browser_origin) is not str:
                raise ValueError("invalid browser origin")
            browser = urlsplit(self.browser_origin)
            loopback_demo = self.browser_origin in {
                "http://127.0.0.1:5173",
                "http://localhost:5173",
            }
            if (
                (browser.scheme != "https" and not loopback_demo)
                or not browser.hostname
                or browser.username is not None
                or browser.password is not None
                or browser.path
                or browser.query
                or browser.fragment
                or any(ord(c) <= 32 or ord(c) >= 127 for c in self.browser_origin)
            ):
                raise ValueError("invalid browser origin")


@dataclass(frozen=True, slots=True, repr=False)
class LoginStart:
    url: str = field(repr=False)
    binding: str = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class LoginSuccess:
    session_id: str = field(repr=False)
    return_batch: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class LoginView:
    identity: UserIdentity
    csrf_token: str = field(repr=False)
    authenticated_at: float | None = field(default=None, repr=False)
    expires_at: float | None = field(default=None, repr=False)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _text(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 4096


class LoginService:
    def __init__(
        self,
        config: LoginConfig,
        client: IdentityClient,
        *,
        clock: Callable[[], float] = time.time,
        store: LoginStore | None = None,
        entropy: Callable[[], str] = lambda: secrets.token_urlsafe(32),
    ) -> None:
        if client.redirect_uri != config.redirect_uri or client.client_id != APP_ID:
            raise ValueError("identity client configuration mismatch")
        self.config = config
        self._client = client
        self._clock = clock
        self._entropy = entropy
        self._lock = threading.RLock()
        namespace = NamespaceConfig(
            APP_ID,
            COMPANY_ID,
            config.origin,
            config.redirect_uri,
            config.capacity,
            config.browser_origin,
        )
        self._store: LoginStore = MemoryLoginStore(namespace) if store is None else store
        if self._store.namespace != namespace:
            raise ValueError("login store configuration mismatch")

    def _call(self, operation: Callable[[], T]) -> T:
        failed = False
        try:
            with self._lock:
                return operation()
        except LoginStoreUnavailable:
            failed = True
        if failed:
            raise LoginFailure() from None
        raise AssertionError("unreachable")

    def _result(self, result: StoreResult) -> None:
        if result is StoreResult.CAPACITY:
            raise LoginFailure("LOGIN_CAPACITY")
        if result is not StoreResult.OK:
            raise LoginFailure()

    def _now(self) -> float:
        now = self._clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise LoginFailure()
        return now

    def _random(self) -> str:
        token = self._entropy()
        if (
            not isinstance(token, str)
            or not 32 <= len(token) <= 256
            or not all(
                c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
                for c in token
            )
        ):
            raise LoginFailure()
        return token

    def start(self, *, return_batch: str | None = None) -> LoginStart:
        if return_batch is not None and _BATCH_ID.fullmatch(return_batch) is None:
            raise LoginFailure()
        state, binding = self._random(), self._random()
        if state == binding:
            raise LoginFailure()
        # The store binds the entire cookie value to the single-use OAuth state.
        # Only the opaque state goes to the authorization provider.
        if return_batch is not None:
            binding = f"{binding}.{return_batch}"

        def _put() -> StoreResult:
            now = self._now()
            return self._store.put_state(
                state_hash=_hash(state),
                binding_hash=_hash(binding),
                now=now,
                expires_at=now + STATE_TTL,
                capacity=self.config.capacity,
            )

        self._result(self._call(_put))
        return LoginStart(self._client.authorization_url(state), binding)

    def finish(
        self,
        *,
        state: str,
        binding: str,
        code: str | None,
        denied: bool = False,
        old_session: str | None = None,
        record_identity: Callable[[UserIdentity, str], None] | None = None,
    ) -> LoginSuccess:
        if not _text(state) or not _text(binding):
            raise LoginFailure()

        def _consume() -> StoreResult:
            now = self._now()
            return self._store.consume_state_code(
                state_hash=_hash(state),
                binding_hash=_hash(binding),
                code_hash=_hash(code) if isinstance(code, str) and _text(code) else None,
                denied=denied,
                now=now,
                code_expires_at=now + STATE_TTL,
                capacity=self.config.capacity,
            )

        self._result(self._call(_consume))
        assert isinstance(code, str)
        # State/code consumed before crossing the adapter boundary. No retry.
        failed = False
        identity: UserIdentity | None = None
        try:
            identity = self._client.authenticate(code)
        except Exception:
            failed = True
        if failed or not isinstance(identity, UserIdentity) or identity.company_id != COMPANY_ID:
            raise LoginFailure() from None
        sid, csrf = self._random(), self._random()
        if sid in (csrf, old_session):
            raise LoginFailure()

        def _rotate() -> StoreResult:
            now = self._now()
            return self._store.rotate_session(
                sid_hash=_hash(sid),
                old_sid_hash=_hash(old_session)
                if isinstance(old_session, str) and _text(old_session)
                else None,
                session=StoredSession(
                    (identity.company_id, identity.user_id),
                    csrf,
                    now + SESSION_TTL,
                    authenticated_at=now,
                ),
                now=now,
                capacity=self.config.capacity,
            )

        self._result(self._call(_rotate))
        if record_identity is not None:
            try:
                record_identity(identity, "signed_in")
            except Exception:
                # A failed audit must not issue an authenticated cookie.
                # The store may be unavailable. The unissued session still expires.
                with suppress(LoginFailure):
                    self.logout(sid, csrf, self.config.browser_origin or self.config.origin)
                raise
        _, separator, return_batch = binding.partition(".")
        return LoginSuccess(sid, return_batch if separator else None)

    def me(self, sid: str) -> LoginView:
        if not _text(sid):
            raise LoginFailure("SESSION_REQUIRED")
        session = self._call(lambda: self._store.get_session(sid_hash=_hash(sid), now=self._now()))
        if session is None:
            raise LoginFailure("SESSION_REQUIRED")
        return LoginView(
            UserIdentity(*session.identity),
            session.csrf_token,
            authenticated_at=session.authenticated_at,
            expires_at=session.expires_at,
        )

    def logout(
        self,
        sid: str,
        csrf: str,
        origin: str,
        *,
        record_identity: Callable[[UserIdentity, str], None] | None = None,
    ) -> None:
        if (
            not _text(sid)
            or not _text(csrf)
            or origin != (self.config.browser_origin or self.config.origin)
        ):
            raise LoginFailure()
        identity = self.me(sid).identity if record_identity is not None else None
        self._result(
            self._call(
                lambda: self._store.delete_session(
                    sid_hash=_hash(sid), csrf_hash=_hash(csrf), now=self._now()
                )
            )
        )
        if record_identity is not None and identity is not None:
            record_identity(identity, "signed_out")
