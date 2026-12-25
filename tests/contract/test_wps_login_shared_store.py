"""Shared login semantics: both backends, real temporary SQLite, no OAuth IO."""

import hashlib
import math
import sqlite3
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from src.adapters.wps.user_oauth import UserIdentity
from src.application.wps_login import APP_ID, COMPANY_ID, LoginConfig, LoginFailure, LoginService
from src.application.wps_login_store import (
    LoginStoreUnavailable,
    MemoryLoginStore,
    NamespaceConfig,
    StoredSession,
    StoreResult,
)
from src.infrastructure.wps_login_sqlite_store import SQLiteLoginStore

ORIGIN = "https://inspection.example.test"
REDIRECT = ORIGIN + "/auth/wps/callback"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def config(capacity=10):
    return NamespaceConfig(APP_ID, COMPANY_ID, ORIGIN, REDIRECT, capacity)


class FakeIdentity:
    client_id = APP_ID
    redirect_uri = REDIRECT

    def __init__(self):
        self.calls = []
        self.fail = False
        self.identity = UserIdentity(COMPANY_ID, "user-a")

    def authorization_url(self, state):
        return "https://example.test/authorize?state=" + state

    def authenticate(self, code):
        self.calls.append(code)
        if self.fail:
            raise RuntimeError("SECRET_ADAPTER_FAILURE")
        return self.identity


def flow(store, clock=None):
    client = FakeIdentity()
    clock = [1000.0] if clock is None else clock
    return (
        LoginService(
            LoginConfig(REDIRECT, ORIGIN, store.namespace.capacity),
            client,
            store=store,
            clock=lambda: clock[0],
        ),
        client,
        clock,
    )


def start_args(service, code="valid"):
    a = service.start()
    return dict(state=parse_qs(urlsplit(a.url).query)["state"][0], binding=a.binding, code=code)


def finish(service, code="valid", old=None):
    return service.finish(**start_args(service, code), old_session=old).session_id


def counts(store):
    if isinstance(store, SQLiteLoginStore):
        c = sqlite3.connect(store._path)
        try:
            return tuple(
                c.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                for t in ("state", "code", "session")
            )
        finally:
            c.close()
    return len(store._state.states), len(store._state.codes), len(store._state.sessions)


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        return MemoryLoginStore(config())
    tmp_path.chmod(0o700)
    return SQLiteLoginStore.initialize_new(tmp_path / "auth.sqlite", config())


def test_full_login_and_logout_contract(store):
    s, client, _ = flow(store)
    sid = finish(s)
    me = s.me(sid)
    assert me.identity == UserIdentity(COMPANY_ID, "user-a")
    assert client.calls == ["valid"]
    assert counts(store) == (0, 1, 1)
    with pytest.raises(LoginFailure):
        s.logout(sid, "wrong", ORIGIN)
    assert s.me(sid)
    s.logout(sid, me.csrf_token, ORIGIN)
    with pytest.raises(LoginFailure):
        s.me(sid)
    assert counts(store)[2] == 0


@pytest.mark.parametrize("cause", ["denied", "missing", "duplicate", "adapter"])
def test_rejected_callback_burns_state(store, cause):
    s, client, _ = flow(store)
    if cause == "duplicate":
        finish(s, "same-code")
    args = start_args(s, "same-code" if cause == "duplicate" else "new-code")
    if cause == "denied":
        args["denied"] = True
    if cause == "missing":
        args["code"] = None
    client.fail = cause == "adapter"
    with pytest.raises(LoginFailure):
        s.finish(**args)
    client.fail = False
    with pytest.raises(LoginFailure):
        s.finish(state=args["state"], binding=args["binding"], code="another-code")
    assert counts(store)[0] == 0
    assert len(client.calls) == (1 if cause in ("duplicate", "adapter") else 0)


def test_binding_mismatch_does_not_burn_state(store):
    s, client, _ = flow(store)
    args = start_args(s)
    with pytest.raises(LoginFailure):
        s.finish(**{**args, "binding": "wrong-binding"})
    assert client.calls == []
    assert counts(store)[0] == 1
    assert s.finish(**args).session_id


def test_collision_keeps_old_session_and_others(store):
    s, _, _ = flow(store)
    old = finish(s, "old")
    other = finish(s, "other")
    result = store.rotate_session(
        sid_hash=digest(other),
        old_sid_hash=digest(old),
        session=StoredSession((COMPANY_ID, "user-a"), "z" * 40, 3000),
        now=1000,
        capacity=store.namespace.capacity,
    )
    assert result is StoreResult.REJECTED
    assert s.me(old) and s.me(other)
    assert counts(store)[2] == 2


def test_csrf_collision_and_cross_user_rejected(store):
    s, client, _ = flow(store)
    a = finish(s, "a")
    csrf_a = s.me(a).csrf_token
    client.identity = UserIdentity(COMPANY_ID, "user-b")
    b = finish(s, "b")
    with pytest.raises(LoginFailure):
        s.logout(b, csrf_a, ORIGIN)
    assert s.me(b).identity.user_id == "user-b"
    assert (
        store.rotate_session(
            sid_hash=digest("new"),
            old_sid_hash=digest(a),
            session=StoredSession((COMPANY_ID, "user-a"), csrf_a, 3000),
            now=1000,
            capacity=store.namespace.capacity,
        )
        is StoreResult.REJECTED
    )
    assert counts(store)[2] == 2


@pytest.mark.parametrize("kind", ["state", "session"])
def test_expiry_exact_boundary(store, kind):
    s, client, clock = flow(store)
    if kind == "state":
        args = start_args(s)
        clock[0] += 600
        with pytest.raises(LoginFailure):
            s.finish(**args)
        assert client.calls == []
    else:
        sid = finish(s)
        clock[0] += 1800
        with pytest.raises(LoginFailure):
            s.me(sid)
    assert counts(store)[0 if kind == "state" else 2] == 0


@pytest.mark.parametrize("bad", [-1, math.nan, math.inf, -math.inf, True, None, "1000", 999])
def test_bad_or_regressed_clock_rejects_without_change(store, bad):
    s, _, clock = flow(store)
    sid = finish(s)
    before = counts(store)
    with pytest.raises(LoginStoreUnavailable):
        store.get_session(sid_hash=digest(sid), now=bad)
    assert counts(store) == before
    clock[0] = 1000
    assert s.me(sid)


def test_equal_high_water_time_allowed_and_expired_not_resurrected(store):
    s, _, clock = flow(store)
    sid = finish(s)
    assert s.me(sid) and s.me(sid)
    clock[0] += 1800
    with pytest.raises(LoginFailure):
        s.me(sid)
    clock[0] = 1000
    with pytest.raises(LoginFailure):
        s.me(sid)
    assert counts(store)[2] == 0


@pytest.mark.parametrize("backend", [MemoryLoginStore, SQLiteLoginStore])
def test_capacity_self_replacement_and_unknown_old(backend, tmp_path):
    tmp_path.chmod(0o700)
    ns = config(1)
    store = (
        backend(ns)
        if backend is MemoryLoginStore
        else backend.initialize_new(tmp_path / "auth", ns)
    )
    s, _, clock = flow(store)
    old = finish(s, "first")
    # Allow consumed-code entry to expire without expiring session.
    clock[0] += 600
    new = finish(s, "second", old)
    assert s.me(new)
    with pytest.raises(LoginFailure):
        s.me(old)
    assert counts(store)[2] == 1
    clock[0] += 600
    with pytest.raises(LoginFailure, match="LOGIN_CAPACITY"):
        finish(s, "third", "unknown-old")
    assert s.me(new)
    assert counts(store)[2] == 1


def test_two_instances_and_reopen_share_login_logout_rotation(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    a = SQLiteLoginStore.initialize_new(path, config())
    b = SQLiteLoginStore.open_existing(path, config())
    sa, _, _ = flow(a)
    sb, _, _ = flow(b)
    sid = sb.finish(**start_args(sa)).session_id
    assert sa.me(sid) == sb.me(sid)
    new = finish(sa, "second", sid)
    with pytest.raises(LoginFailure):
        sb.me(sid)
    sb.logout(new, sa.me(new).csrf_token, ORIGIN)
    sc, _, _ = flow(SQLiteLoginStore.open_existing(path, config()))
    with pytest.raises(LoginFailure):
        sc.me(new)
    assert counts(a)[2] == 0


@pytest.mark.parametrize("cause", ["denied", "missing", "duplicate", "adapter"])
def test_reopen_preserves_burn_on_rejection(tmp_path, cause):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    store = SQLiteLoginStore.initialize_new(path, config())
    s, client, _ = flow(store)
    if cause == "duplicate":
        finish(s, "code")
    args = start_args(s, "code")
    if cause == "denied":
        args["denied"] = True
    if cause == "missing":
        args["code"] = None
    client.fail = cause == "adapter"
    with pytest.raises(LoginFailure):
        s.finish(**args)
    reopened, other, _ = flow(SQLiteLoginStore.open_existing(path, config()))
    with pytest.raises(LoginFailure):
        reopened.finish(state=args["state"], binding=args["binding"], code="different")
    assert other.calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("app_id", "other"),
        ("company_id", "other"),
        ("origin", "https://other.test"),
        ("redirect_uri", "https://other.test/auth/wps/callback"),
        ("capacity", 9),
    ],
)
def test_namespace_reopen_mismatch_does_not_change_bytes(tmp_path, field, value):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    SQLiteLoginStore.initialize_new(path, config())
    before = path.read_bytes()
    with pytest.raises(LoginStoreUnavailable):
        SQLiteLoginStore.open_existing(path, replace(config(), **{field: value}))
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "case",
    ["missing", "corrupt", "other-db", "schema", "version", "permissions", "symlink", "directory"],
)
def test_bad_existing_store_never_bootstraps_or_modifies(tmp_path, case):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    if case == "corrupt":
        path.write_bytes(b"SECRET_BAD_DATABASE")
        path.chmod(0o600)
    elif case == "directory":
        path.mkdir(mode=0o600)
    elif case not in ("missing", "symlink"):
        SQLiteLoginStore.initialize_new(path, config())
        if case in ("other-db", "schema", "version"):
            c = sqlite3.connect(path)
            try:
                c.execute(
                    {
                        "other-db": "PRAGMA application_id=123",
                        "schema": "CREATE TABLE alien(x)",
                        "version": "PRAGMA user_version=999",
                    }[case]
                )
                c.commit()
            finally:
                c.close()
        else:
            path.chmod(0o644)
    if case == "symlink":
        target = tmp_path / "target"
        SQLiteLoginStore.initialize_new(target, config())
        path.symlink_to(target)
    before = path.read_bytes() if path.is_file() else None
    with pytest.raises(LoginStoreUnavailable) as exc:
        SQLiteLoginStore.open_existing(path, config())
    assert str(exc.value) == "LOGIN_STORE_UNAVAILABLE"
    assert "SECRET" not in repr(exc.value) and str(path) not in str(exc.value)
    assert (path.read_bytes() if path.is_file() else None) == before
    if case == "missing":
        assert not path.exists()


@pytest.mark.parametrize("case", ["relative", "uri", "query", "bad-parent", "exists", "symlink"])
def test_initialize_path_guards(tmp_path, case):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    if case == "relative":
        path = Path("relative-auth.sqlite")
    elif case == "uri":
        path = Path("file:auth?mode=rwc")
    elif case == "query":
        path = tmp_path / "auth?mode=rwc"
    elif case == "bad-parent":
        tmp_path.chmod(0o755)
    elif case == "exists":
        path.write_bytes(b"DO_NOT_OVERWRITE")
    elif case == "symlink":
        target = tmp_path / "target"
        target.write_bytes(b"DO_NOT_OVERWRITE")
        path.symlink_to(target)
    with pytest.raises(LoginStoreUnavailable):
        SQLiteLoginStore.initialize_new(path, config())
    if case in ("exists", "symlink"):
        assert path.read_bytes() == b"DO_NOT_OVERWRITE"


def test_constructor_is_io_free_and_repr_private(tmp_path):
    p = tmp_path / "SECRET_DB_NAME"
    s = SQLiteLoginStore(p, config())
    assert not p.exists()
    assert "SECRET" not in repr(s)


def test_busy_is_safe_no_adapter_no_fallback_and_state_survives(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    store = SQLiteLoginStore.initialize_new(path, config())
    s, client, _ = flow(store)
    args = start_args(s)
    lock = sqlite3.connect(path, isolation_level=None)
    try:
        lock.execute("BEGIN IMMEDIATE")
        with pytest.raises(LoginFailure) as exc:
            s.finish(**args)
        assert str(exc.value) == "LOGIN_REJECTED" and exc.value.__context__ is None
        assert client.calls == []
    finally:
        lock.rollback()
        lock.close()
    assert s.finish(**args).session_id
    assert client.calls == ["valid"]


def test_database_failure_rolls_back_and_preserves_old_session(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    store = SQLiteLoginStore.initialize_new(tmp_path / "auth", config())
    s, _, _ = flow(store)
    old = finish(s)
    save = store._save

    def bad_save(c, state):
        save(c, state)
        raise sqlite3.OperationalError("SECRET SQL PATH")

    with monkeypatch.context() as m:
        m.setattr(store, "_save", bad_save)
        with pytest.raises(LoginStoreUnavailable) as exc:
            store.rotate_session(
                sid_hash=digest("new"),
                old_sid_hash=digest(old),
                session=StoredSession((COMPANY_ID, "user-a"), "a" * 40, 3000),
                now=1000,
                capacity=10,
            )
        assert str(exc.value) == "LOGIN_STORE_UNAVAILABLE"
        assert exc.value.__context__ is None
    assert s.me(old)
    assert counts(store)[2] == 1


def test_raw_credentials_never_persist_and_no_oauth_tokens(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    store = SQLiteLoginStore.initialize_new(path, config())
    s, _, _ = flow(store)
    args = start_args(s, "RAW_AUTHORIZATION_CODE_SECRET")
    sid = s.finish(**args).session_id
    c = sqlite3.connect(path)
    try:
        rows = [
            c.execute("SELECT * FROM " + t).fetchall()
            for t in ("metadata", "state", "code", "session")
        ]
    finally:
        c.close()
    text = repr(rows)
    for secret in [
        args["state"],
        args["binding"],
        args["code"],
        sid,
        "access_token",
        "refresh_token",
    ]:
        assert secret not in text
    assert s.me(sid).csrf_token in text  # Explicitly sensitive, intentionally persisted.


def test_corrupt_persisted_row_fails_closed(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    store = SQLiteLoginStore.initialize_new(path, config())
    s, _, _ = flow(store)
    sid = finish(s)
    c = sqlite3.connect(path)
    try:
        c.execute("UPDATE session SET expires_at=-1")
        c.commit()
    finally:
        c.close()
    with pytest.raises(LoginFailure):
        s.me(sid)


def test_service_namespace_mismatch_refused():
    with pytest.raises(ValueError, match="configuration mismatch"):
        flow(MemoryLoginStore(replace(config(), origin="https://other.test")))


@pytest.mark.parametrize("cause", ["code-capacity", "code-duplicate"])
def test_consumption_rejection_commits_state_burn(store, cause):
    for i in range(store.namespace.capacity):
        assert (
            store.put_state(
                state_hash=digest("s" + str(i)),
                binding_hash=digest("b"),
                now=1000,
                expires_at=1600,
                capacity=10,
            )
            is StoreResult.OK
        )
        assert (
            store.consume_state_code(
                state_hash=digest("s" + str(i)),
                binding_hash=digest("b"),
                code_hash=digest("c" + str(i)),
                denied=False,
                now=1000,
                code_expires_at=1600,
                capacity=10,
            )
            is StoreResult.OK
        )
    assert (
        store.put_state(
            state_hash=digest("last"),
            binding_hash=digest("b"),
            now=1000,
            expires_at=1600,
            capacity=10,
        )
        is StoreResult.OK
    )
    result = store.consume_state_code(
        state_hash=digest("last"),
        binding_hash=digest("b"),
        code_hash=digest("c0" if cause == "code-duplicate" else "new-code"),
        denied=False,
        now=1000,
        code_expires_at=1600,
        capacity=10,
    )
    assert result is (StoreResult.REJECTED if cause == "code-duplicate" else StoreResult.CAPACITY)
    assert counts(store) == (0, 10, 0)


def test_state_collision_does_not_replace_binding(store):
    assert (
        store.put_state(
            state_hash=digest("s"), binding_hash=digest("b"), now=1000, expires_at=1600, capacity=10
        )
        is StoreResult.OK
    )
    assert (
        store.put_state(
            state_hash=digest("s"),
            binding_hash=digest("evil"),
            now=1000,
            expires_at=1600,
            capacity=10,
        )
        is StoreResult.REJECTED
    )
    assert (
        store.consume_state_code(
            state_hash=digest("s"),
            binding_hash=digest("b"),
            code_hash=digest("code"),
            denied=False,
            now=1000,
            code_expires_at=1600,
            capacity=10,
        )
        is StoreResult.OK
    )


def test_bad_capacity_and_identity_leave_old_session(store):
    s, _, _ = flow(store)
    old = finish(s)
    for bad_capacity in [True, 0, 11, -1]:
        with pytest.raises(LoginStoreUnavailable):
            store.rotate_session(
                sid_hash=digest("new"),
                old_sid_hash=digest(old),
                session=StoredSession((COMPANY_ID, "user-a"), "a" * 40, 3000),
                now=1000,
                capacity=bad_capacity,
            )
    with pytest.raises(LoginStoreUnavailable):
        store.rotate_session(
            sid_hash=digest("new"),
            old_sid_hash=digest(old),
            session=StoredSession(("wrong-company", "user-a"), "a" * 40, 3000),
            now=1000,
            capacity=10,
        )
    assert s.me(old) and counts(store)[2] == 1


def test_reopen_persistent_high_water_and_namespace_checked_each_operation(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    store = SQLiteLoginStore.initialize_new(path, config())
    s, _, _ = flow(store)
    sid = finish(s)
    second = SQLiteLoginStore.open_existing(path, config())
    with pytest.raises(LoginStoreUnavailable):
        second.get_session(sid_hash=digest(sid), now=999)
    c = sqlite3.connect(path)
    try:
        c.execute("UPDATE metadata SET namespace='different'")
        c.commit()
    finally:
        c.close()
    with pytest.raises(LoginFailure):
        s.me(sid)


@pytest.mark.parametrize("phase", ["rollback", "close"])
def test_cleanup_failure_is_safe_and_always_attempts_close(tmp_path, monkeypatch, phase):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    store = SQLiteLoginStore.initialize_new(path, config())
    s, _, _ = flow(store)
    sid = finish(s)
    real = store._connect()
    calls = []

    class ConnectionProxy:
        @property
        def in_transaction(self):
            return real.in_transaction

        def execute(self, *a):
            return real.execute(*a)

        def executemany(self, *a):
            return real.executemany(*a)

        def commit(self):
            if phase == "rollback":
                raise sqlite3.OperationalError("SECRET_COMMIT_PATH")
            real.commit()

        def rollback(self):
            calls.append("rollback")
            raise sqlite3.OperationalError("SECRET_ROLLBACK_PATH")

        def close(self):
            calls.append("close")
            real.close()
            if phase == "close":
                raise sqlite3.OperationalError("SECRET_CLOSE_PATH")

    monkeypatch.setattr(store, "_connect", lambda: ConnectionProxy())
    try:
        with pytest.raises(LoginFailure) as exc:
            s.me(sid)
        assert str(exc.value) == "LOGIN_REJECTED" and exc.value.__context__ is None
        assert calls == (["rollback", "close"] if phase == "rollback" else ["close"])
    finally:
        real.close()


def test_browser_origin_is_bound_to_shared_store_namespace(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "login.sqlite"
    original = config()
    store = SQLiteLoginStore.initialize_new(path, original)
    # Existing namespace bytes remain readable when no separate browser origin is set.
    assert SQLiteLoginStore.open_existing(path, original).namespace == original
    distinct = replace(original, browser_origin="http://127.0.0.1:5173")
    with pytest.raises(LoginStoreUnavailable):
        SQLiteLoginStore.open_existing(path, distinct)
    # Even the in-memory service cannot attach a store from another trust namespace.
    with pytest.raises(ValueError, match="configuration mismatch"):
        LoginService(
            LoginConfig(
                REDIRECT, ORIGIN, original.capacity, browser_origin=distinct.browser_origin
            ),
            FakeIdentity(),
            store=store,
        )
