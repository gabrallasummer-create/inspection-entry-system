"""Shared Redis-backed login store using WATCH/MULTI/EXEC optimistic concurrency.

Stores only SHA-256 hashes of OAuth state/binding/code/session identifiers and
minimal identity records (never raw secrets, authorization codes, or OAuth
access tokens). Performs zero network IO on import or construction.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import threading
from collections.abc import Callable
from typing import Any, TypeVar

import redis

from src.application.wps_login_store import (
    LoginStoreUnavailable,
    MemoryLoginStore,
    NamespaceConfig,
    StoredSession,
    _digest,
    _number,
    _session_times_valid,
    _State,
)

__all__ = (
    "RedisLoginStore",
    "namespace_digest",
)

T = TypeVar("T")
_SCHEMA_VERSION = 2


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise LoginStoreUnavailable()
        result[key] = value
    return result


def _canonical_namespace(config: NamespaceConfig) -> str:
    values: list[str | int] = [
        config.app_id,
        config.company_id,
        config.origin,
        config.redirect_uri,
        config.capacity,
    ]
    if config.browser_origin is not None:
        values.append(config.browser_origin)
    return json.dumps(values, separators=(",", ":"))


def namespace_digest(config: NamespaceConfig) -> str:
    """Return the deterministic SHA-256 digest identifying a login namespace."""
    return hashlib.sha256(_canonical_namespace(config).encode("utf-8")).hexdigest()


def _encode_state(ns_json: str, state: _State) -> bytes:
    payload = {
        "v": _SCHEMA_VERSION,
        "namespace": ns_json,
        "last_now": float(state.last_now),
        "states": {
            state_hash: [binding_hash, float(expires_at)]
            for state_hash, (binding_hash, expires_at) in state.states.items()
        },
        "codes": {code_hash: float(expires_at) for code_hash, expires_at in state.codes.items()},
        "sessions": {
            sid_hash: {
                "company_id": session.identity[0],
                "user_id": session.identity[1],
                "csrf_token": session.csrf_token,
                "expires_at": float(session.expires_at),
                "authenticated_at": (
                    None if session.authenticated_at is None else float(session.authenticated_at)
                ),
            }
            for sid_hash, session in state.sessions.items()
        },
    }
    return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _decode_state(raw: bytes | str, expected_ns_json: str) -> _State:
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        data = json.loads(text, object_pairs_hook=_unique_object)
    except Exception:
        raise LoginStoreUnavailable() from None
    if not isinstance(data, dict):
        raise LoginStoreUnavailable()
    if (
        type(data.get("v")) is not int
        or data["v"] != _SCHEMA_VERSION
        or data.get("namespace") != expected_ns_json
        or not _number(data.get("last_now"))
    ):
        raise LoginStoreUnavailable()
    last_now = float(data["last_now"])
    raw_states = data.get("states")
    raw_codes = data.get("codes")
    raw_sessions = data.get("sessions")
    if (
        not isinstance(raw_states, dict)
        or not isinstance(raw_codes, dict)
        or not isinstance(raw_sessions, dict)
    ):
        raise LoginStoreUnavailable()

    states: dict[str, tuple[str, float]] = {}
    for state_hash, pair in raw_states.items():
        _digest(state_hash)
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not isinstance(pair[0], str)
            or not _number(pair[1])
        ):
            raise LoginStoreUnavailable()
        _digest(pair[0])
        states[state_hash] = (pair[0], float(pair[1]))

    codes: dict[str, float] = {}
    for code_hash, expires_at in raw_codes.items():
        _digest(code_hash)
        if not _number(expires_at):
            raise LoginStoreUnavailable()
        codes[code_hash] = float(expires_at)

    sessions: dict[str, StoredSession] = {}
    for sid_hash, entry in raw_sessions.items():
        _digest(sid_hash)
        if not isinstance(entry, dict):
            raise LoginStoreUnavailable()
        company_id = entry.get("company_id")
        user_id = entry.get("user_id")
        csrf_token = entry.get("csrf_token")
        expires_at = entry.get("expires_at")
        authenticated_at = entry.get("authenticated_at")
        if (
            not isinstance(company_id, str)
            or not company_id
            or len(company_id) > 4096
            or not isinstance(user_id, str)
            or not user_id
            or len(user_id) > 4096
            or not isinstance(csrf_token, str)
            or not 32 <= len(csrf_token) <= 256
            or not _number(expires_at)
            or (authenticated_at is not None and not _number(authenticated_at))
        ):
            raise LoginStoreUnavailable()
        assert isinstance(expires_at, (int, float))
        assert authenticated_at is None or isinstance(authenticated_at, (int, float))
        session = StoredSession(
            identity=(company_id, user_id),
            csrf_token=csrf_token,
            expires_at=float(expires_at),
            authenticated_at=None if authenticated_at is None else float(authenticated_at),
        )
        if not _session_times_valid(session, last_now):
            raise LoginStoreUnavailable()
        sessions[sid_hash] = session

    return _State(last_now=last_now, states=states, codes=codes, sessions=sessions)


class RedisLoginStore(MemoryLoginStore):
    """Multi-worker shared ``LoginStore`` backed by a single versioned Redis key."""

    def __init__(
        self,
        namespace: NamespaceConfig,
        *,
        redis_url: str | None = None,
        client: Any | None = None,
        key_prefix: str = "x20:wps_login:",
        timeout: float = 2.0,
        max_retries: int = 8,
    ) -> None:
        if not isinstance(namespace, NamespaceConfig):
            raise LoginStoreUnavailable()
        if (redis_url is None) == (client is None):
            raise LoginStoreUnavailable()
        if not isinstance(key_prefix, str) or not key_prefix or len(key_prefix) > 128:
            raise LoginStoreUnavailable()
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise LoginStoreUnavailable()
        if type(max_retries) is not int or max_retries < 1 or max_retries > 64:
            raise LoginStoreUnavailable()

        self.namespace = namespace
        self._ns_json = _canonical_namespace(namespace)
        self._key = f"{key_prefix}{namespace_digest(namespace)}"
        self._max_retries = max_retries
        self._closed = False
        self._lock = threading.RLock()
        if redis_url is not None:
            if not isinstance(redis_url, str) or not redis_url.strip():
                raise LoginStoreUnavailable()
            self._client: Any = redis.Redis.from_url(
                redis_url,
                socket_connect_timeout=float(timeout),
                socket_timeout=float(timeout),
            )
            self._owns_client = True
        else:
            self._client = client
            self._owns_client = False

    def __repr__(self) -> str:
        return "RedisLoginStore(<private>)"

    def close(self) -> None:
        """Close the owned Redis client if any (idempotent)."""
        if self._owns_client and not self._closed:
            self._closed = True
            with contextlib.suppress(Exception):
                self._client.close()

    def _transaction(self, operation: Callable[[_State], T]) -> T:
        with self._lock:
            for _attempt in range(self._max_retries):
                pipe: Any = None
                try:
                    pipe = self._client.pipeline(transaction=True)
                    pipe.watch(self._key)
                    raw = pipe.get(self._key)
                    current = _State() if raw is None else _decode_state(raw, self._ns_json)
                    pending = copy.deepcopy(current)
                    result = operation(pending)
                    encoded = _encode_state(self._ns_json, pending)
                    pipe.multi()
                    pipe.set(self._key, encoded)
                    pipe.execute()
                    return result
                except redis.WatchError:
                    continue
                except LoginStoreUnavailable:
                    raise
                except Exception:
                    raise LoginStoreUnavailable() from None
                finally:
                    if pipe is not None:
                        with contextlib.suppress(Exception):
                            pipe.reset()
            raise LoginStoreUnavailable()
