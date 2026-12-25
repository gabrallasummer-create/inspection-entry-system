"""Safe Redis startup and runtime readiness probes (never leaks URLs or passwords)."""

from __future__ import annotations

import contextlib

import redis

READY = "ready"
NOT_READY_PREFIX = "not_ready:"


def probe_redis_status(redis_url: str, *, timeout: float = 2.0) -> str:
    """Ping Redis once and report ``'ready'`` or ``'not_ready:<reason>'`` without raising."""
    client: redis.Redis | None = None
    try:
        client = redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
        )
        ok = client.ping()
        return READY if ok else f"{NOT_READY_PREFIX}ping_failed"
    except Exception as exc:
        return f"{NOT_READY_PREFIX}{type(exc).__name__}"
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()


def verify_redis(redis_url: str, *, timeout: float = 2.0) -> None:
    """Fail startup before accepting traffic when Redis is unavailable."""
    status = probe_redis_status(redis_url, timeout=timeout)
    if status != READY:
        raise ValueError(f"redis is not ready: {status}")
