"""A3-T31a…T31d: how the composition root starts, refuses to start, and shuts down.

Scope §10.5 splits the two failure shapes because they are **not** the same event:

* a startup failure happens before anything can answer — the process exits non-zero and
  no port is listening, so there is no HTTP status to assert;
* a process that is listening but not ready answers ``/readyz`` with 503.

Both are exercised here, the first one through a real child process so the claim is about
an actual exit code and an actual port, not about an exception object.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import authenticated_client
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text

from config.settings import Settings
from src.api.deps import ALEMBIC_HEAD
from src.api.main import create_app
from src.infrastructure.db.base import Base

ROOT = Path(__file__).resolve().parents[2]
BASE_URL = "http://127.0.0.1:8000"
LOOPBACK_CLIENT = ("127.0.0.1", 55999)

# A port nothing in this repository binds; the child below only ever tries to *connect*.
PROBE_PORT = 8123


def _make_database(path: Path, version: str | None) -> None:
    """Build a throw-away database, optionally stamped with a migration version."""
    engine = create_engine(f"sqlite:///{path}")
    try:
        Base.metadata.create_all(engine)
        if version is not None:
            with engine.begin() as connection:
                connection.execute(
                    text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32))")
                )
                connection.execute(text("DELETE FROM alembic_version"))
                connection.execute(
                    text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": version}
                )
    finally:
        engine.dispose()


def _settings(db: Path, storage: Path, env: str = "test") -> Settings:
    return Settings(
        app_env=env,  # type: ignore[arg-type]
        db_url=SecretStr(f"sqlite:///{db}"),
        storage_local_path=storage,
    )


def _start(path_or_settings):
    """Enter a client; ``TestClient`` runs the lifespan, so a failed start raises here."""
    app = create_app(path_or_settings)
    return TestClient(app, base_url=BASE_URL, client=LOOPBACK_CLIENT), app


# -- A3-T31a: startup failure --------------------------------------------------------


def test_t31a_wrong_migration_version_refuses_to_start(tmp_path):
    """A database whose version is not the head is never auto-upgraded (§10.2)."""
    db = tmp_path / "stale.db"
    _make_database(db, "0000deadbeef")

    client, app = _start(_settings(db, tmp_path / "storage"))

    with pytest.raises(Exception) as caught, client:
        pass
    assert "migration version" in str(caught.value)
    assert app.state.initialized is False


def test_t31a_database_without_any_migration_is_refused(tmp_path):
    """No ``alembic_version`` at all: the app must not fall back to ``create_all``."""
    db = tmp_path / "uninitialised.db"
    _make_database(db, None)

    client, app = _start(_settings(db, tmp_path / "storage"))

    with pytest.raises(Exception) as caught, client:
        pass
    assert "alembic_version" in str(caught.value)
    assert not app.state.initialized


@pytest.mark.parametrize(
    "case",
    [
        ("default_db", "DB_URL still points at the default database"),
        ("default_storage", "STORAGE_LOCAL_PATH still points at the default"),
        ("no_demo_root", "DEMO_ROOT is not set"),
    ],
)
def test_t31a_demo_environment_must_be_configured(tmp_path, case):
    """A ``dev`` start without the demo environment refuses instead of reusing a real DB."""
    name, expected = case
    demo_root = tmp_path / "demo-root"
    demo_root.mkdir()
    db_url = (
        "sqlite:///./var/inspection.db"
        if name == "default_db"
        else f"sqlite:///{demo_root / 'demo.db'}"
    )
    storage = "var/storage" if name == "default_storage" else str(demo_root / "storage")

    with pytest.raises(ValueError) as caught:
        create_app(
            _settings(Path("unused.db"), Path(storage), env="dev").model_copy(
                update={"db_url": SecretStr(db_url)}
            )
        )
    assert expected in str(caught.value)


def test_t31a_demo_paths_must_stay_inside_the_demo_root(tmp_path, monkeypatch):
    """A demo DB or storage that escapes ``DEMO_ROOT`` is refused, symlink or not."""
    demo_root = tmp_path / "demo-root"
    demo_root.mkdir()
    outside_db = tmp_path / "outside" / "escape.db"
    outside_db.parent.mkdir()

    settings = _settings(outside_db, demo_root / "storage", env="dev")
    monkeypatch.setenv("DEMO_ROOT", str(demo_root))

    with pytest.raises(ValueError) as caught:
        create_app(settings)
    assert "escapes DEMO_ROOT" in str(caught.value)


def test_t31a_a_refused_start_exits_non_zero_and_leaves_no_listener(tmp_path):
    """Real child process: non-zero exit **and** the port never answers (§10.5a)."""

    script = (
        "import socket, subprocess, sys\n"
        f"port = {PROBE_PORT}\n"
        "env = dict(__import__('os').environ)\n"
        "env['APP_ENV'] = 'dev'\n"
        "env['DB_URL'] = 'sqlite:///' + sys.argv[1] + '/demo.db'\n"
        "env['STORAGE_LOCAL_PATH'] = sys.argv[1] + '/storage'\n"
        "proc = subprocess.run(\n"
        "    [sys.executable, '-m', 'uvicorn', 'src.api.main:create_app', '--factory',\n"
        f"     '--host', '127.0.0.1', '--port', str(port)],\n"
        "    capture_output=True, text=True, timeout=90,\n"
        ")\n"
        "print('RETURNCODE', proc.returncode)\n"
        "print('STARTED', 'Application startup complete' in proc.stderr)\n"
        # Guards against reading a plain import failure as "the app refused to start".
        "print('REASON', 'demo environment not configured' in proc.stderr)\n"
        "print('IMPORTABLE', 'No module named' in proc.stderr)\n"
        "try:\n"
        "    socket.create_connection(('127.0.0.1', port), timeout=1).close()\n"
        "    print('PORT', 'OPEN')\n"
        "except OSError:\n"
        "    print('PORT', 'CLOSED')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    # DEMO_ROOT is deliberately absent, so create_app() must refuse before binding.
    assert result.returncode == 0, result.stderr
    assert "IMPORTABLE False" in result.stdout, result.stdout
    assert "REASON True" in result.stdout, result.stdout
    assert "RETURNCODE 1" in result.stdout, result.stdout
    assert "STARTED False" in result.stdout, result.stdout
    assert "PORT CLOSED" in result.stdout, result.stdout


# -- A3-T31b: listening but not ready ------------------------------------------------


def test_t31b_listening_but_not_ready_is_503_while_liveness_stays_200(tmp_path):
    db = tmp_path / "ready.db"
    _make_database(db, ALEMBIC_HEAD)
    client, app = _start(_settings(db, tmp_path / "storage"))

    with client:
        assert client.get("/readyz").status_code == 200
        # The dependency never became ready: say so, do not fake a ready state.
        app.state.initialized = False
        unready = client.get("/readyz")
        assert unready.status_code == 503
        body = unready.json()
        assert body["status"] == "not_ready"
        assert body["scope"] == "application_skeleton"
        assert body["integrations"]["database"] == "not_checked"
        assert client.get("/healthz").status_code == 200


# -- A3-T31c: migrations, not create_all; config through the environment --------------


def test_t31c_demo_configuration_reaches_the_app_through_the_environment(tmp_path, monkeypatch):
    """``--factory`` calls ``create_app()`` with no arguments, so env vars are the only way."""
    demo_root = tmp_path / "demo-root"
    (demo_root / "storage").mkdir(parents=True)
    db = demo_root / "demo.db"

    for name, value in (
        ("APP_ENV", "dev"),
        ("DB_URL", f"sqlite:///{db}"),
        ("STORAGE_LOCAL_PATH", str(demo_root / "storage")),
        ("DEMO_ROOT", str(demo_root)),
    ):
        monkeypatch.setenv(name, value)

    env = dict(os.environ)
    env.update(
        {
            "APP_ENV": "dev",
            "DB_URL": f"sqlite:///{db}",
            "STORAGE_LOCAL_PATH": str(demo_root / "storage"),
            "DEMO_ROOT": str(demo_root),
        }
    )
    # The real Alembic CLI, exactly as scripts/demo_env.py + `make migrate` would run it.
    upgrade = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.connect() as connection:
            stamped = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()
    assert stamped == ALEMBIC_HEAD

    # No Settings object is handed over: the app must pick all of this up on its own.
    with TestClient(create_app(), base_url=BASE_URL, client=LOOPBACK_CLIENT) as client:
        ready = client.get("/readyz")
        assert ready.status_code == 200, ready.text
        assert ready.json()["integrations"]["database"] == "ready"


def test_t31c_the_startup_path_never_creates_tables_itself(tmp_path):
    """An existing-but-unmigrated database stays un-migrated instead of being built."""
    db = tmp_path / "blank.db"
    db.touch()  # a file exists, but no schema and no alembic_version

    client, _ = _start(_settings(db, tmp_path / "storage"))
    with pytest.raises(ValueError) as caught, client:
        pass
    assert "alembic_version" in str(caught.value)

    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.connect() as connection:
            tables = connection.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
    finally:
        engine.dispose()
    assert tables == [], "the startup path must not run create_all"


# -- A3-T31d: resources are released --------------------------------------------------


def test_t31d_engine_is_disposed_when_the_start_fails_half_way(tmp_path, monkeypatch):
    """A start that dies after the engine exists still releases it (§10.4)."""
    import src.api.main as main_module

    db = tmp_path / "stale.db"
    _make_database(db, "0000deadbeef")
    disposed: list[object] = []
    real_close = main_module.close_resources

    def spy(resources):
        disposed.append(resources.engine)
        return real_close(resources)

    monkeypatch.setattr(main_module, "close_resources", spy)

    client, app = _start(_settings(db, tmp_path / "storage"))
    with pytest.raises(ValueError) as caught, client:
        pass
    assert "migration version" in str(caught.value)

    assert len(disposed) == 1, "the half-built engine must be disposed exactly once"
    assert app.state.initialized is False


def test_t31d_shutdown_releases_resources_once(tmp_path, monkeypatch):
    """A normal shutdown closes the resources and clears the ready flag."""
    import src.api.main as main_module

    db = tmp_path / "ok.db"
    _make_database(db, ALEMBIC_HEAD)
    calls: list[object] = []
    real_close = main_module.close_resources

    def spy(resources):
        calls.append(resources)
        return real_close(resources)

    monkeypatch.setattr(main_module, "close_resources", spy)

    client, app = _start(_settings(db, tmp_path / "storage"))
    with client:
        assert app.state.initialized is True
    assert len(calls) == 1
    assert app.state.initialized is False


def test_t31d_read_only_queries_close_their_session_on_both_paths(tmp_path, monkeypatch):
    """The query session is closed on success *and* when the read raises (§10.4)."""
    db = tmp_path / "ok.db"
    _make_database(db, ALEMBIC_HEAD)
    with authenticated_client(_settings(db, tmp_path / "storage")) as client:
        app = client.app
        session_cls = app.state.resources.session_factory.class_
        closes: list[int] = []
        real_close = session_cls.close
        monkeypatch.setattr(
            session_cls, "close", lambda self: (closes.append(1), real_close(self))[1]
        )

        missing = client.get("/api/v1/batches/does-not-exist")
        assert missing.status_code == 404, missing.text
        assert len(closes) == 1, "a read-only request must close its session"

        # Fail *inside* the read, so the service's own try/finally is what closes it.
        monkeypatch.setattr(
            session_cls,
            "execute",
            lambda self, *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("injected read failure")
            ),
        )
        assert client.get("/api/v1/batches/anything").status_code == 500
        assert len(closes) == 2, "the error path must close the session too"


# -- F2: a build that dies *after* the engine exists still releases it ----------------
#
# T31d above covers a start that fails in ``verify_database``, i.e. after ``build_resources``
# has already handed the resources over. The four cases below fail *inside* the build, where
# no resources object ever reaches the caller's ``finally`` — the engine is owned by
# ``build_resources`` alone and must be disposed by it.


def _dispose_counter(monkeypatch):
    """Return a list that records every ``dispose`` on an engine built through ``deps``.

    ``src.api.deps.create_engine`` is wrapped in the module namespace: the real engine is
    still created and returned untouched, only its ``dispose`` is wrapped by a counter, so
    the count is about disposal and nothing else. Engines a test builds itself with
    ``sqlalchemy.create_engine`` (``_make_database``) stay uncounted.
    """
    import src.api.deps as deps_module

    real_create_engine = deps_module.create_engine
    disposed: list[object] = []

    def counting_create_engine(*args, **kwargs):
        engine = real_create_engine(*args, **kwargs)
        real_dispose = engine.dispose

        def counting_dispose(*args, **kwargs):
            disposed.append(engine)
            return real_dispose(*args, **kwargs)

        monkeypatch.setattr(engine, "dispose", counting_dispose)
        return engine

    monkeypatch.setattr(deps_module, "create_engine", counting_create_engine)
    return disposed


def _failing_factory(exc):
    """A drop-in constructor that raises ``exc`` no matter how it is called."""

    def factory(*args, **kwargs):
        raise exc

    return factory


def test_build_resources_disposes_engine_when_storage_construction_fails(tmp_path, monkeypatch):
    """``LocalStorage`` dies after the engine exists: OSError out, engine disposed once."""
    import src.api.deps as deps_module

    disposed = _dispose_counter(monkeypatch)
    failure = OSError("injected storage failure")
    monkeypatch.setattr(deps_module, "LocalStorage", _failing_factory(failure))

    with pytest.raises(OSError) as caught:
        deps_module.build_resources(_settings(tmp_path / "build.db", tmp_path / "storage"))

    assert caught.value is failure, "the original exception must travel out unchanged"
    assert len(disposed) == 1, f"engine disposed {len(disposed)} times, expected exactly 1"


def test_build_resources_disposes_engine_when_provider_construction_fails(tmp_path, monkeypatch):
    """``SyntheticOcrProvider`` dies after the engine exists: engine disposed once."""
    import src.api.deps as deps_module

    disposed = _dispose_counter(monkeypatch)
    failure = RuntimeError("injected provider failure")
    monkeypatch.setattr(deps_module, "SyntheticOcrProvider", _failing_factory(failure))

    with pytest.raises(RuntimeError) as caught:
        deps_module.build_resources(_settings(tmp_path / "build.db", tmp_path / "storage"))

    assert caught.value is failure, "the original exception must travel out unchanged"
    assert len(disposed) == 1, f"engine disposed {len(disposed)} times, expected exactly 1"


def test_build_resources_disposes_engine_when_ingestion_service_fails(tmp_path, monkeypatch):
    """``IngestionService`` dies after the engine exists: engine disposed once."""
    import src.api.deps as deps_module

    disposed = _dispose_counter(monkeypatch)
    failure = RuntimeError("injected ingestion service failure")
    monkeypatch.setattr(deps_module, "IngestionService", _failing_factory(failure))

    with pytest.raises(RuntimeError) as caught:
        deps_module.build_resources(_settings(tmp_path / "build.db", tmp_path / "storage"))

    assert caught.value is failure, "the original exception must travel out unchanged"
    assert len(disposed) == 1, f"engine disposed {len(disposed)} times, expected exactly 1"


def test_build_resources_disposes_engine_when_query_service_fails(tmp_path, monkeypatch):
    """``EvidenceQueryService`` dies after the engine exists: engine disposed once."""
    import src.api.deps as deps_module

    disposed = _dispose_counter(monkeypatch)
    failure = RuntimeError("injected query service failure")
    monkeypatch.setattr(deps_module, "EvidenceQueryService", _failing_factory(failure))

    with pytest.raises(RuntimeError) as caught:
        deps_module.build_resources(_settings(tmp_path / "build.db", tmp_path / "storage"))

    assert caught.value is failure, "the original exception must travel out unchanged"
    assert len(disposed) == 1, f"engine disposed {len(disposed)} times, expected exactly 1"


def test_successful_build_hands_the_engine_over_without_disposing_it(tmp_path, monkeypatch):
    """Single ownership: a successful build disposes nothing, ``close_resources`` does once."""
    import src.api.deps as deps_module

    disposed = _dispose_counter(monkeypatch)

    resources = deps_module.build_resources(_settings(tmp_path / "build.db", tmp_path / "storage"))
    assert len(disposed) == 0, "the success path must not dispose the engine it hands over"

    deps_module.close_resources(resources)
    assert len(disposed) == 1, f"engine disposed {len(disposed)} times after close, expected 1"


def test_app_start_failing_inside_the_build_disposes_the_engine_once(tmp_path, monkeypatch):
    """Whole-app check (§10.4): the lifespan start dies in the build, engine still released."""
    import src.api.deps as deps_module

    disposed = _dispose_counter(monkeypatch)
    monkeypatch.setattr(
        deps_module, "LocalStorage", _failing_factory(OSError("injected storage failure"))
    )

    client, app = _start(_settings(tmp_path / "build.db", tmp_path / "storage"))

    with pytest.raises(OSError), client:
        pass

    assert len(disposed) == 1, f"engine disposed {len(disposed)} times, expected exactly 1"
    assert app.state.initialized is False
