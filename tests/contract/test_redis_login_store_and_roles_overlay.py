"""Offline contract tests for RedisLoginStore, create_app wiring, and roles overlay."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
import redis

from config.settings import Settings
from src.adapters.wps.user_oauth import UserIdentity, build_authorization_url
from src.api.main import create_app
from src.application.wps_login import (
    APP_ID,
    COMPANY_ID,
    LoginConfig,
    LoginFailure,
    LoginService,
)
from src.application.wps_login_store import LoginStoreUnavailable, NamespaceConfig
from src.infrastructure.cache.redis_login_store import RedisLoginStore

ROOT = Path(__file__).resolve().parents[2]
LIVE_ORIGIN = "https://inspect.example.test"
LIVE_REDIRECT = LIVE_ORIGIN + "/auth/wps/callback"


class _FakePipeline:
    def __init__(self, db: dict[str, bytes], conflict_once: list[bool]) -> None:
        self._db = db
        self._conflict_once = conflict_once
        self._watched: str | None = None
        self._pending: list[tuple[str, bytes]] = []
        self._in_multi = False

    def watch(self, key: str) -> None:
        self._watched = key

    def get(self, key: str) -> bytes | None:
        return self._db.get(key)

    def multi(self) -> None:
        self._in_multi = True

    def set(self, key: str, value: bytes) -> None:
        if self._in_multi:
            self._pending.append((key, value))
        else:
            self._db[key] = value

    def execute(self) -> list[bool]:
        if self._conflict_once:
            self._conflict_once.pop()
            raise redis.WatchError("simulated concurrent write")
        for key, value in self._pending:
            self._db[key] = value
        self._pending.clear()
        self._in_multi = False
        return [True]

    def reset(self) -> None:
        self._watched = None
        self._pending.clear()
        self._in_multi = False


class _FakeRedis:
    def __init__(self, *, conflict_count: int = 0, always_fail: bool = False) -> None:
        self.db: dict[str, bytes] = {}
        self.closed = False
        self._conflicts = [True] * conflict_count
        self._always_fail = always_fail

    def pipeline(self, *, transaction: bool = True) -> _FakePipeline:
        if self._always_fail:
            raise redis.ConnectionError("secret-redis-host-detail")
        return _FakePipeline(self.db, self._conflicts)

    def close(self) -> None:
        self.closed = True


class _FakeIdentity:
    client_id = APP_ID
    redirect_uri = LIVE_REDIRECT

    def __init__(self, user_id: str = "u-1") -> None:
        self.user_id = user_id

    def authorization_url(self, state: str) -> str:
        return build_authorization_url(self.client_id, self.redirect_uri, state)

    def authenticate(self, code: str) -> UserIdentity:
        return UserIdentity(COMPANY_ID, self.user_id)


def _namespace() -> NamespaceConfig:
    return NamespaceConfig(APP_ID, COMPANY_ID, LIVE_ORIGIN, LIVE_REDIRECT, 1000)


def test_redis_login_store_cross_worker_lifecycle_and_revocation() -> None:
    backend = _FakeRedis()
    store_a = RedisLoginStore(_namespace(), client=backend)
    store_b = RedisLoginStore(_namespace(), client=backend)
    assert repr(store_a) == "RedisLoginStore(<private>)"

    now = [1000.0]
    worker_a = LoginService(
        LoginConfig(LIVE_REDIRECT, LIVE_ORIGIN),
        _FakeIdentity("u-multi"),
        clock=lambda: now[0],
        store=store_a,
    )
    worker_b = LoginService(
        LoginConfig(LIVE_REDIRECT, LIVE_ORIGIN),
        _FakeIdentity("u-multi"),
        clock=lambda: now[0],
        store=store_b,
    )

    started = worker_a.start()
    state = parse_qs(urlsplit(started.url).query)["state"][0]
    # Finish on worker B using state written by worker A.
    finished = worker_b.finish(state=state, binding=started.binding, code="code-1")
    assert finished.session_id
    # Replay rejected across workers.
    with pytest.raises(LoginFailure):
        worker_a.finish(state=state, binding=started.binding, code="code-1")

    # Both workers observe the session and raw secrets never appear in stored bytes.
    view_a = worker_a.me(finished.session_id)
    view_b = worker_b.me(finished.session_id)
    assert view_a.identity == UserIdentity(COMPANY_ID, "u-multi")
    assert view_b.csrf_token == view_a.csrf_token
    stored_blob = b"".join(backend.db.values())
    assert state.encode() not in stored_blob
    assert b"code-1" not in stored_blob
    assert finished.session_id.encode() not in stored_blob

    # Logout on worker B immediately revokes on worker A.
    worker_b.logout(finished.session_id, view_b.csrf_token, LIVE_ORIGIN)
    with pytest.raises(LoginFailure, match="SESSION_REQUIRED"):
        worker_a.me(finished.session_id)

    # Borrowed client stays open on close().
    store_a.close()
    assert backend.closed is False


def test_redis_login_store_watch_retry_corruption_and_redaction() -> None:
    ns = _namespace()
    contended = _FakeRedis(conflict_count=2)
    store = RedisLoginStore(ns, client=contended)
    service = LoginService(
        LoginConfig(LIVE_REDIRECT, LIVE_ORIGIN),
        _FakeIdentity(),
        clock=lambda: 100.0,
        store=store,
    )
    started = service.start()
    assert started.binding

    # Exhausted WatchError retries -> LoginStoreUnavailable -> LoginFailure.
    exhausted = _FakeRedis(conflict_count=10)
    bad_store = RedisLoginStore(ns, client=exhausted, max_retries=2)
    with pytest.raises(LoginStoreUnavailable):
        bad_store.get_session(sid_hash="a" * 64, now=100.0)

    # Redis outage -> fail closed without leaking host details.
    down_store = RedisLoginStore(ns, client=_FakeRedis(always_fail=True))
    with pytest.raises(LoginStoreUnavailable, match="^LOGIN_STORE_UNAVAILABLE$"):
        down_store.get_session(sid_hash="a" * 64, now=100.0)

    # Corrupt JSON / wrong namespace -> fail closed.
    corrupt = _FakeRedis()
    c_store = RedisLoginStore(ns, client=corrupt)
    corrupt.db[c_store._key] = b'{"v":2,"namespace":"wrong","last_now":0}'
    with pytest.raises(LoginStoreUnavailable):
        c_store.get_session(sid_hash="a" * 64, now=100.0)

    # Password redaction for redis_url owned client.
    url_store = RedisLoginStore(ns, redis_url="redis://:top-secret-pw@127.0.0.1:6399/0")
    assert repr(url_store) == "RedisLoginStore(<private>)"
    assert "top-secret-pw" not in repr(url_store)
    url_store.close()
    url_store.close()  # idempotent


def test_create_app_prod_live_wires_redis_login_store_lazily(app_settings: Settings) -> None:
    data = app_settings.model_dump()
    data.update(
        {
            "app_env": "prod",
            "db_url": "postgresql+psycopg://u:p@db.internal:5432/inspection",
            "redis_url": "redis://:pw@redis.internal:6379/0",
            "wps_mode": "live",
            "wps_app_id": APP_ID,
            "wps_app_secret": "fixture-secret",
            "wps_redirect_uri": LIVE_REDIRECT,
        }
    )
    prod_live = Settings(**data)
    with httpx2.Client(transport=httpx2.MockTransport(lambda _r: httpx2.Response(200))) as oauth_c:
        app = create_app(prod_live, wps_oauth_client=oauth_c)
        assert isinstance(app.state.login_service._store, RedisLoginStore)
        app.state.login_service._store.close()

    with pytest.raises(ValueError, match="only supported when WPS_MODE=live"):
        create_app(app_settings, login_store=RedisLoginStore(_namespace(), client=_FakeRedis()))


def test_roles_compose_overlay_contract() -> None:
    overlay = (ROOT / "deploy/proxy/docker-compose.roles.yml").read_text(encoding="utf-8")
    assert "WPS_ROLE_MAPPING_PATH: /run/x20-roles/roles.json" in overlay
    assert "WPS_ROLE_MAPPING_HOST_DIR" in overlay
    assert ":/run/x20-roles:ro" in overlay


@pytest.mark.parametrize("backend_kind", ["memory", "redis"])
def test_login_service_concurrent_me_monotonic_clock(backend_kind: str) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from src.application.wps_login_store import MemoryLoginStore

    ns = _namespace()
    store = (
        MemoryLoginStore(ns)
        if backend_kind == "memory"
        else RedisLoginStore(ns, client=_FakeRedis())
    )
    service = LoginService(
        LoginConfig(LIVE_REDIRECT, LIVE_ORIGIN),
        _FakeIdentity("u-concurrent"),
        store=store,
    )
    started = service.start()
    state = parse_qs(urlsplit(started.url).query)["state"][0]
    finished = service.finish(state=state, binding=started.binding, code="code-concurrent")

    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [pool.submit(service.me, finished.session_id) for _ in range(64)]
        views = [fut.result() for fut in futures]

    assert len(views) == 64
    assert all(v.identity.user_id == "u-concurrent" for v in views)
