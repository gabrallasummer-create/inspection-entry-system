"""Authentication material is local validation time, not a permission or OAuth claim."""

import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
from dataclasses import fields
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.adapters.wps.user_oauth import UserIdentity
from src.api.auth_context import Principal, resolve_principal
from src.api.wps_login import SESSION_COOKIE, create_wps_login_router
from src.application.roles import Role
from src.application.wps_login import (
    APP_ID,
    COMPANY_ID,
    SESSION_TTL,
    LoginConfig,
    LoginFailure,
    LoginService,
    LoginView,
)
from src.application.wps_login_store import (
    LoginStoreUnavailable,
    MemoryLoginStore,
    NamespaceConfig,
    StoredSession,
    StoreResult,
)
from src.infrastructure import wps_login_sqlite_store as sqlite_module
from src.infrastructure.wps_login_sqlite_store import SQLiteLoginStore

ORIGIN = "https://inspection.example.test"
REDIRECT = ORIGIN + "/auth/wps/callback"
V1_SQL = (
    "CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK(id=1), "
    "namespace TEXT NOT NULL, last_now REAL NOT NULL)",
    "CREATE TABLE state (state_hash TEXT PRIMARY KEY, "
    "binding_hash TEXT NOT NULL, expires_at REAL NOT NULL)",
    "CREATE TABLE code (code_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL)",
    "CREATE TABLE session (sid_hash TEXT PRIMARY KEY, company_id TEXT NOT NULL, "
    "user_id TEXT NOT NULL, csrf_token TEXT NOT NULL, expires_at REAL NOT NULL)",
)


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def namespace():
    return NamespaceConfig(APP_ID, COMPANY_ID, ORIGIN, REDIRECT, 10)


def create_v1(path):
    # Independent historical DDL, not the new implementation's schema dictionary.
    path.touch(mode=0o600)
    ns = namespace()
    with sqlite3.connect(path) as c:
        for sql in V1_SQL:
            c.execute(sql)
        c.execute("PRAGMA application_id=1464877911")
        c.execute("PRAGMA user_version=1")
        c.execute(
            "INSERT INTO metadata VALUES (1,?,0)",
            (
                json.dumps(
                    [ns.app_id, ns.company_id, ns.origin, ns.redirect_uri, ns.capacity],
                    separators=(",", ":"),
                ),
            ),
        )
    return SQLiteLoginStore.open_existing(path, ns)


@pytest.fixture(params=["memory", "v1", "v2"])
def backend(request, tmp_path):
    tmp_path.chmod(0o700)
    kind = request.param
    if kind == "memory":
        store = MemoryLoginStore(namespace())
    elif kind == "v1":
        store = create_v1(tmp_path / "auth")
    else:
        store = SQLiteLoginStore.initialize_new(tmp_path / "auth", namespace())
    return kind, store


class Client:
    client_id = APP_ID
    redirect_uri = REDIRECT

    def __init__(self, clock):
        self.clock = clock
        self.calls = 0
        self.failure = False
        self.company = COMPANY_ID

    def authorization_url(self, state):
        return "https://example.test/authorize?state=" + state

    def authenticate(self, code):
        self.calls += 1
        self.clock[0] += 7
        if self.failure:
            raise RuntimeError("SECRET_IDENTITY_FAILURE")
        return UserIdentity(self.company, "synthetic-user")


def service_for(store):
    clock = [1000]
    client = Client(clock)
    service = LoginService(
        LoginConfig(REDIRECT, ORIGIN, 10), client, store=store, clock=lambda: clock[0]
    )
    return service, client, clock


def login(service, old=None):
    start = service.start()
    return service.finish(
        state=parse_qs(urlsplit(start.url).query)["state"][0],
        binding=start.binding,
        code="synthetic-code-" + start.binding,
        old_session=old,
    ).session_id


def rotate(store, *, auth=1000, expiry=2800, now=1000, sid="synthetic-sid", old=None):
    value = StoredSession((COMPANY_ID, "synthetic-user"), "z" * 40, expiry, auth)
    result = store.rotate_session(
        sid_hash=digest(sid),
        old_sid_hash=digest(old) if old else None,
        session=value,
        now=now,
        capacity=10,
    )
    return value, result


def test_a1_authentication_completion_not_pre_auth_time(backend):
    kind, store = backend
    service, client, clock = service_for(store)
    sid = login(service)
    view = service.me(sid)
    assert client.calls == 1 and clock[0] == 1007
    assert view.authenticated_at == (None if kind == "v1" else 1007.0)
    assert view.expires_at == 1007.0 + SESSION_TTL
    assert type(view.expires_at) is float
    if kind != "v1":
        assert type(view.authenticated_at) is float
    clock[0] += 10
    assert service.me(sid) == view
    if kind != "memory":
        reopened, _, later = service_for(SQLiteLoginStore.open_existing(store._path, namespace()))
        later[0] = clock[0]
        assert reopened.me(sid) == view


@pytest.mark.parametrize("cause", ["failure", "wrong-company"])
def test_a1_failure_creates_no_session(backend, cause):
    _, store = backend
    service, client, _ = service_for(store)
    if cause == "failure":
        client.failure = True
    else:
        client.company = "other-company"
    with pytest.raises(LoginFailure) as error:
        login(service)
    assert str(error.value) == "LOGIN_REJECTED" and client.calls == 1
    if isinstance(store, SQLiteLoginStore):
        with sqlite3.connect(store._path) as c:
            assert c.execute("SELECT count(*) FROM session").fetchone()[0] == 0
    else:
        assert store._state.sessions == {}


def test_a2_role_is_resolved_on_principal_and_kept_out_of_login_material(backend):
    _, store = backend
    service, _, _ = service_for(store)
    sid = login(service)
    principal = resolve_principal(service, sid)
    assert {f.name for f in fields(Principal)} == {"user_id", "company_id", "csrf_token", "role"}
    assert principal.role is Role.OPERATOR
    for material in (StoredSession, LoginView):
        assert {f.name for f in fields(material)} == {
            "identity",
            "csrf_token",
            "authenticated_at",
            "expires_at",
        }
    assert principal.user_id == "synthetic-user"
    app = FastAPI()
    app.include_router(create_wps_login_router(service))
    with TestClient(app, base_url=ORIGIN) as client:
        client.cookies.set(SESSION_COOKIE, sid)
        response = client.get("/auth/wps/me")
    assert response.status_code == 200
    assert set(response.json()) == {"id", "company_id", "csrf_token"}


def test_a2_subprocess_reads_same_material_without_refresh(tmp_path):
    tmp_path.chmod(0o700)
    store = SQLiteLoginStore.initialize_new(tmp_path / "auth", namespace())
    rotate(store)
    code = """
import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[4])
from src.application.wps_login_store import NamespaceConfig
from src.infrastructure.wps_login_sqlite_store import SQLiteLoginStore
ns=NamespaceConfig(*json.loads(sys.argv[2]))
s=SQLiteLoginStore.open_existing(Path(sys.argv[1]),ns).get_session(sid_hash=sys.argv[3],now=1010)
print(json.dumps([s.authenticated_at,s.expires_at,type(s.authenticated_at).__name__]))
"""
    args = [
        sys.executable,
        "-B",
        "-c",
        code,
        str(store._path),
        json.dumps([APP_ID, COMPANY_ID, ORIGIN, REDIRECT, 10]),
        digest("synthetic-sid"),
        str(Path(__file__).resolve().parents[2]),
    ]
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [1000.0, 2800.0, "float"]


def test_a3_none_is_not_filled_from_valid_expiry(backend):
    _, store = backend
    original, result = rotate(store, auth=None)
    assert result is StoreResult.OK and original.authenticated_at is None
    saved = store.get_session(sid_hash=digest("synthetic-sid"), now=1010)
    assert saved.authenticated_at is None
    assert (
        saved.expires_at - SESSION_TTL == 1000
    )  # Tempting derived value is valid, still forbidden.
    service, _, clock = service_for(store)
    clock[0] = 1010
    view = service.me("synthetic-sid")
    assert view.authenticated_at is None
    assert view.expires_at == 2800.0
    assert "2800" not in repr(view) and "1000" not in repr(view)
    assert "z" * 40 not in repr(view)
    assert StoredSession((COMPANY_ID, "u"), "a" * 40, 1).authenticated_at is None
    assert LoginView(UserIdentity(COMPANY_ID, "u"), "a" * 40).authenticated_at is None


def test_a4_v1_login_discards_valid_material_without_schema_writes(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    store = create_v1(tmp_path / "auth")
    real_connect = sqlite_module.sqlite3.connect
    statements = []

    def observed(*args, **kwargs):
        c = real_connect(*args, **kwargs)
        c.set_trace_callback(statements.append)
        return c

    monkeypatch.setattr(sqlite_module.sqlite3, "connect", observed)
    service, _, _ = service_for(store)
    sid = login(service)
    assert service.me(sid).authenticated_at is None
    assert all("ALTER " not in stmt.upper() for stmt in statements)
    assert all(not ("PRAGMA USER_VERSION" in stmt.upper() and "=" in stmt) for stmt in statements)
    with real_connect(store._path) as c:
        assert c.execute("PRAGMA user_version").fetchone() == (1,)
        assert dict(
            c.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
        ) == {
            name: sql
            for name, sql in zip(("metadata", "state", "code", "session"), V1_SQL, strict=True)
        }
        assert len(c.execute("PRAGMA table_info(session)").fetchall()) == 5


def test_a5_normalization_precedes_common_assignment_and_does_not_mutate_input(backend):
    kind, store = backend
    value, result = rotate(store, auth=1000, expiry=2800)
    assert result is StoreResult.OK
    assert type(value.authenticated_at) is int and type(value.expires_at) is int
    saved = store.get_session(sid_hash=digest("synthetic-sid"), now=1000)
    assert type(saved.expires_at) is float
    if kind == "v1":
        assert saved.authenticated_at is None
    else:
        assert saved.authenticated_at == 1000.0 and type(saved.authenticated_at) is float


@pytest.mark.parametrize(
    "value", [True, False, -1, math.nan, math.inf, -math.inf, "1000", [], 1001, 2800]
)
def test_a6_invalid_new_material_does_not_replace_old_session(backend, value):
    _, store = backend
    rotate(store)
    with pytest.raises(LoginStoreUnavailable):
        store.rotate_session(
            sid_hash=digest("new"),
            old_sid_hash=digest("synthetic-sid"),
            session=StoredSession((COMPANY_ID, "synthetic-user"), "y" * 40, 2800, value),
            now=1000,
            capacity=10,
        )
    assert store.get_session(sid_hash=digest("synthetic-sid"), now=1000) is not None
    assert store.get_session(sid_hash=digest("new"), now=1000) is None


@pytest.mark.parametrize("value", [True, -1, math.nan, math.inf, "1000", [], 1001, 2800])
def test_a6_memory_read_revalidates_frozen_bypass(value):
    store = MemoryLoginStore(namespace())
    rotate(store)
    object.__setattr__(store._state.sessions[digest("synthetic-sid")], "authenticated_at", value)
    with pytest.raises(LoginStoreUnavailable):
        store.get_session(sid_hash=digest("synthetic-sid"), now=1000)


@pytest.mark.parametrize("version", [0, 1, 3, 999])
def test_a5_version_schema_mismatch_never_bootstraps(tmp_path, version):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    SQLiteLoginStore.initialize_new(path, namespace())
    with sqlite3.connect(path) as c:
        c.execute(f"PRAGMA user_version={version}")
    original = path.read_bytes()
    with pytest.raises(LoginStoreUnavailable):
        SQLiteLoginStore.open_existing(path, namespace())
    assert path.read_bytes() == original


def test_a5_v1_schema_cannot_claim_version_two(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "auth"
    create_v1(path)
    with sqlite3.connect(path) as c:
        c.execute("PRAGMA user_version=2")
    with pytest.raises(LoginStoreUnavailable):
        SQLiteLoginStore.open_existing(path, namespace())


@pytest.mark.parametrize("value", [-1, 1001, 2800, "not-a-time", math.inf])
def test_a5_corrupt_v2_row_blocks_each_snapshot_transaction(tmp_path, value):
    tmp_path.chmod(0o700)
    store = SQLiteLoginStore.initialize_new(tmp_path / "auth", namespace())
    rotate(store)
    with sqlite3.connect(store._path) as c:
        c.execute("UPDATE session SET authenticated_at=?", (value,))
    # open_existing validates structure, not row material; failures are at _load.
    reopened = SQLiteLoginStore.open_existing(store._path, namespace())
    original = store._path.read_bytes()
    for operation in [
        lambda: reopened.get_session(sid_hash=digest("synthetic-sid"), now=1010),
        lambda: reopened.delete_session(
            sid_hash=digest("synthetic-sid"), csrf_hash=digest("z" * 40), now=1010
        ),
        lambda: reopened.put_state(
            state_hash=digest("s"), binding_hash=digest("b"), now=1010, expires_at=2000, capacity=10
        ),
    ]:
        with pytest.raises(LoginStoreUnavailable):
            operation()
    assert store._path.read_bytes() == original


def test_a9_original_save_signature_preserves_write_then_failure_rollback(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    store = SQLiteLoginStore.initialize_new(tmp_path / "auth", namespace())
    rotate(store)
    saved = store._save
    completed = []

    def bad_save(c, state):
        saved(c, state)
        completed.append(c.execute("SELECT count(*) FROM session").fetchone()[0])
        raise sqlite3.OperationalError("SECRET_AFTER_WRITE")

    with monkeypatch.context() as patcher:
        patcher.setattr(store, "_save", bad_save)
        with pytest.raises(LoginStoreUnavailable) as error:
            rotate(store, sid="new", old="synthetic-sid")
        assert str(error.value) == "LOGIN_STORE_UNAVAILABLE"
        assert error.value.__context__ is None
    assert completed == [1]  # Not a TypeError before the real writer.
    assert store.get_session(sid_hash=digest("synthetic-sid"), now=1000) is not None
    assert store.get_session(sid_hash=digest("new"), now=1000) is None


def test_a2_rotation_logout_and_expiry_keep_existing_semantics(backend):
    kind, store = backend
    service, _, clock = service_for(store)
    old = login(service)
    new = login(service, old=old)
    with pytest.raises(LoginFailure):
        service.me(old)
    assert service.me(new).authenticated_at == (None if kind == "v1" else 1014.0)
    service.logout(new, service.me(new).csrf_token, ORIGIN)
    with pytest.raises(LoginFailure):
        service.me(new)
    sid = login(service)
    clock[0] += SESSION_TTL
    with pytest.raises(LoginFailure):
        service.me(sid)
