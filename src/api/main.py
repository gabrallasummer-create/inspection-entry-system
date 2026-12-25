"""Composition root: loading configuration happens at app creation, not import time."""

import os
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from config.settings import Settings, load_settings
from src.adapters.wps.live_user_oauth import LiveUserOAuth, build_live_login_service
from src.adapters.wps.user_oauth import UserIdentity
from src.api.access_guard import ALLOWED_HOSTS, ALLOWED_ORIGINS, AccessGuard
from src.api.audit_logs import AuditLogNoStore
from src.api.audit_logs import router as audit_logs_router
from src.api.auth_guard import AuthGuard
from src.api.batches import list_router as batch_list_router
from src.api.batches import router as batches_router
from src.api.deps import (
    ALEMBIC_HEAD,
    DEFAULT_DB_URL,
    DEFAULT_STORAGE_STR,
    AppResources,
    build_resources,
    close_resources,
    get_session_factory,
    migration_version,
    validate_vision_probe_binary,
)
from src.api.detection_queries import router as detection_queries_router
from src.api.errors import UnhandledExceptionMiddleware, install_exception_handlers
from src.api.excel_autofill import router as excel_autofill_router
from src.api.health import router
from src.api.judgments import router as judgments_router
from src.api.manual_scans import ManualScanNoStore
from src.api.manual_scans import router as manual_scans_router
from src.api.reviews import router as review_router
from src.api.session_role import router as session_role_router
from src.api.synthetic import router as synthetic_router
from src.api.uploads import router as uploads_router
from src.api.wps_confirmations import create_confirmation_router
from src.api.wps_login import create_wps_login_router
from src.application.audit_service import AuditService
from src.application.roles import RoleMapping
from src.application.wps_confirmation_http import ConfirmationHttpRuntime
from src.application.wps_login import (
    APP_ID,
    COMPANY_ID,
    LoginAuditUnavailable,
    LoginConfig,
    LoginService,
)
from src.application.wps_login_store import LoginStore, NamespaceConfig
from src.infrastructure.cache.redis_login_store import RedisLoginStore
from src.infrastructure.cache.redis_probe import probe_redis_status, verify_redis
from src.infrastructure.observability import TraceMiddleware, configure_logging, logger
from src.infrastructure.storage.s3_scan_storage import S3ScanStorage
from src.infrastructure.storage.s3_storage import S3Storage, S3StorageError
from src.infrastructure.wps_role_mapping import LocalWpsRoleMapping


def sqlite_path(url: str) -> Path | None:
    """Filesystem path of a file-backed SQLite URL; ``None`` for memory/other backends."""
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return None
    raw = url[len(prefix) :]
    if not raw or raw == ":memory:":
        return None
    return Path(raw)


def path_within(root: Path, candidate: Path) -> bool:
    """True when ``candidate`` resolves to something inside the resolved ``root``.

    Both sides are resolved first, so an absolute alias or a symlink that points back at
    an existing database cannot sneak past a plain string comparison.
    """
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def assert_demo_environment(settings: Settings) -> None:
    """Refuse a ``dev`` start that would fall back onto a possibly pre-existing database.

    The demo must be pointed at its own throw-away DB and storage by the environment
    produced by ``scripts/demo_env.py``. A start that still carries the shipped defaults
    is rejected instead of silently reusing ``var/inspection.db`` (scope §10.3), and when
    ``DEMO_ROOT`` is present both paths are additionally required to live under it.
    """
    if settings.app_env != "dev":
        return
    db_url = settings.db_url.get_secret_value()
    storage = Path(settings.storage_local_path)
    if db_url == DEFAULT_DB_URL:
        raise ValueError(
            "demo environment not configured: DB_URL still points at the default database; "
            "load the env file written by scripts/demo_env.py before starting"
        )
    if str(settings.storage_local_path) == DEFAULT_STORAGE_STR:
        raise ValueError(
            "demo environment not configured: STORAGE_LOCAL_PATH still points at the "
            "default storage root; load the env file written by scripts/demo_env.py "
            "before starting"
        )
    demo_root_value = os.environ.get("DEMO_ROOT", "").strip()
    if not demo_root_value:
        raise ValueError(
            "demo environment not configured: DEMO_ROOT is not set; load the env file "
            "written by scripts/demo_env.py before starting"
        )
    demo_root = Path(demo_root_value)
    database = sqlite_path(db_url)
    if database is None:
        raise ValueError("demo environment not configured: DB_URL must be a file-backed SQLite URL")
    if not path_within(demo_root, database):
        raise ValueError("demo database escapes DEMO_ROOT; refusing to start")
    if not path_within(demo_root, storage):
        raise ValueError("demo storage escapes DEMO_ROOT; refusing to start")


def verify_database(engine: Engine) -> None:
    """Verify an **already existing** database instead of migrating it (scope §10.5).

    A missing ``alembic_version`` or any version other than the head is a startup
    failure — nothing is auto-upgraded here, and a production database is never touched.
    """
    version = migration_version(engine)
    if version is None:
        raise ValueError("database is not initialised by migrations (alembic_version missing)")
    if version != ALEMBIC_HEAD:
        raise ValueError(f"database migration version {version!r} != head {ALEMBIC_HEAD!r}")


# -- storage evidence ---------------------------------------------------------------
#
# ``LocalStorage`` only records the configured path; it neither creates nor validates it,
# so "storage is ready" used to be a claim nobody had proved (defect F3). One primitive —
# a real write/read/delete probe file — feeds two deliberately different policies:
#
# * ``verify_storage``   — start-up policy (§10.5a): create if allowed, then either allow
#                          the start or raise, so the process exits non-zero *before* a
#                          port is ever bound;
# * ``probe_storage_status`` — runtime policy (§10.5b): never mutate anything, never raise,
#                          just report what probing the root returns right now.
#
# Keeping them apart is what keeps the two branches from being the same code: a refusal is
# not a 503, and a degraded root after boot is not a start-up failure.

PROBE_PREFIX = ".startup-probe-"
READY = "ready"
NOT_READY_PREFIX = "not_ready:"


def _probe_storage(root: Path) -> tuple[bool, str]:
    """Write a throw-away probe file inside ``root``, read it back and delete it.

    Returns ``(usable, reason)`` and never raises. The reason is assembled from explicit
    success/failure branches instead of being reported from inside an ``except`` block: a
    raise there would collide with an exception already in flight, so a cleanup failure
    could either hide an earlier failure or be swallowed by it. Both are reported here.
    """
    probe = root / f"{PROBE_PREFIX}{os.getpid()}-{uuid.uuid4().hex}.tmp"
    payload = uuid.uuid4().hex
    write_failure = ""
    read_failure = ""
    delete_failure = ""
    written = False

    try:
        probe.write_text(payload, encoding="utf-8")
    except OSError as exc:
        write_failure = f"not_writable:{exc.errno}"
    else:
        written = True

    if written:
        try:
            read_back = probe.read_text(encoding="utf-8")
        except OSError as exc:
            read_failure = f"not_readable:{exc.errno}"
        else:
            if read_back != payload:
                read_failure = "readback_mismatch"

    # Remove whatever was left, even when writing failed half-way: a probe that survives
    # startup would otherwise become storage garbage from a refused start.
    try:
        probe.unlink()
    except FileNotFoundError:
        delete_failure = ""
    except OSError as exc:
        delete_failure = f"probe_not_removed:{exc.errno}"

    failures = [item for item in (write_failure, read_failure, delete_failure) if item]
    return (not failures, ";".join(failures))


def probe_storage_status(root: Path) -> str:
    """Report the **current** state of ``root``: ``"ready"`` or ``"not_ready:<reason>"``.

    This is the runtime branch (§10.5b). It deliberately does **not** create the root and
    does **not** raise — a /readyz probe must not repair anything it reports on, and must
    not turn a degraded root into a 500.
    """
    try:
        if root.exists() and not root.is_dir():
            return f"{NOT_READY_PREFIX}not_a_directory"
        if not root.is_dir():
            return f"{NOT_READY_PREFIX}missing"
    except OSError as exc:
        return f"{NOT_READY_PREFIX}stat_failed:{exc.errno}"
    usable, reason = _probe_storage(root)
    return READY if usable else f"{NOT_READY_PREFIX}{reason}"


def probe_s3_storage_status(storage: S3ScanStorage) -> str:
    """Probe the S3 bucket once and return ``'ready'`` or ``'not_ready:<reason>'``."""
    try:
        storage.probe_health()
    except S3StorageError as exc:
        return f"{NOT_READY_PREFIX}{exc.code.value}"
    except Exception as exc:
        return f"{NOT_READY_PREFIX}{type(exc).__name__}"
    return READY


def s3_storage_checker_for(storage: S3ScanStorage) -> Callable[[], str]:
    """Bind the runtime S3 probe to the live storage adapter."""
    return partial(probe_s3_storage_status, storage)


def validate_s3_settings(settings: Settings) -> None:
    """Fail startup before binding a port when S3 settings are missing or invalid."""
    if not all(
        (
            settings.s3_endpoint_url,
            settings.s3_bucket,
            settings.s3_access_key_id.get_secret_value(),
            settings.s3_secret_access_key.get_secret_value(),
        )
    ):
        raise ValueError("S3 storage requires endpoint URL, bucket and credentials")
    probe = S3Storage(
        endpoint_url=settings.s3_endpoint_url,
        bucket=settings.s3_bucket,
        access_key_id=settings.s3_access_key_id.get_secret_value(),
        secret_access_key=settings.s3_secret_access_key.get_secret_value(),
    )
    probe.close()


def storage_checker_for(root: Path) -> Callable[[], str]:
    """Bind the runtime probe to one storage root (published later on ``app.state``)."""
    return partial(probe_storage_status, root)


def verify_storage(settings: Settings) -> None:
    """Refuse a start whose storage root cannot hold bytes right now (§10.5a).

    Called from ``create_app()``, which ``--factory`` runs before uvicorn binds a port, so
    a raise here really means "the process exits non-zero and nothing listens". Only the
    demo scope is ever created: when ``DEMO_ROOT`` is set, an out-of-scope path is refused
    instead of being built.
    """
    root = Path(settings.storage_local_path)
    demo_root_value = os.environ.get("DEMO_ROOT", "").strip()
    if demo_root_value and not path_within(Path(demo_root_value), root):
        raise ValueError(f"storage root escapes DEMO_ROOT; refusing to start: {root}")
    if root.exists() and not root.is_dir():
        raise ValueError(f"storage root exists but is not a directory; refusing to start: {root}")
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(
            f"storage root cannot be created; refusing to start: {root} "
            f"(errno={exc.errno}, {exc.strerror})"
        ) from exc
    usable, reason = _probe_storage(root)
    if not usable:
        raise ValueError(f"storage root is not usable; refusing to start: {root}: {reason}")


def _record_login_event(request: Request, identity: UserIdentity, action: str) -> None:
    try:
        AuditService(get_session_factory(request)).identity_event(
            identity.company_id, identity.user_id, action
        )
    except SQLAlchemyError:
        logger.error("login.audit_unavailable")
        raise LoginAuditUnavailable() from None


def create_app(
    settings: Settings | None = None,
    *,
    login_service: LoginService | None = None,
    role_mapping: RoleMapping | None = None,
    confirmation_runtime: ConfirmationHttpRuntime | None = None,
    wps_oauth_client: httpx2.Client | None = None,
    login_store: LoginStore | None = None,
) -> FastAPI:
    settings = settings if settings is not None else load_settings()
    if settings.app_env not in {"dev", "test", "staging", "prod"}:
        raise ValueError(f"unsupported APP_ENV: {settings.app_env!r}")
    if settings.wps_mode not in {"mock", "live"}:
        raise ValueError(f"unsupported WPS_MODE: {settings.wps_mode!r}")
    if settings.wps_mode == "mock" and wps_oauth_client is not None:
        raise ValueError("wps_oauth_client is only supported when WPS_MODE=live")
    if settings.wps_mode == "mock" and login_store is not None:
        raise ValueError("login_store is only supported when WPS_MODE=live")
    if settings.wps_mode == "live" and login_service is not None:
        raise ValueError("configure only one login service source when WPS_MODE=live")
    if confirmation_runtime is not None:
        if not isinstance(confirmation_runtime, ConfirmationHttpRuntime):
            raise TypeError("confirmation runtime required")
        if settings.wps_mode == "mock":
            confirmation_runtime.check_login(login_service)
    if (
        login_service is not None
        and login_service.config.browser_origin is not None
        and login_service.config.browser_origin not in ALLOWED_ORIGINS
    ):
        raise ValueError("browser origin is not permitted by the local access guard")
    if settings.ocr_provider not in {"mock", "vision", "paddle"}:
        raise ValueError(
            "M1 has no real OCR implementation for this provider; use mock, vision or paddle"
        )
    if settings.ocr_provider == "vision":
        try:
            validate_vision_probe_binary(
                settings.vision_probe_binary,
                settings.vision_probe_binary_sha256,
            )
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
    if settings.app_env in {"staging", "prod"} and settings.db_url.get_secret_value().startswith(
        "sqlite:"
    ):
        raise ValueError("staging/production deployment requires a non-SQLite database")
    if settings.storage_backend == "s3":
        validate_s3_settings(settings)
    elif settings.storage_backend != "local":
        raise ValueError(f"unsupported STORAGE_BACKEND: {settings.storage_backend!r}")
    if settings.wps_role_mapping_path is not None:
        if role_mapping is not None:
            raise ValueError("configure only one role mapping source")
        role_mapping = LocalWpsRoleMapping(settings.wps_role_mapping_path)
    assert_demo_environment(settings)
    if settings.storage_backend == "local":
        verify_storage(settings)
    live_oauth: LiveUserOAuth | None = None
    redis_login_store: RedisLoginStore | None = None
    if settings.wps_mode == "live":
        effective_store = login_store
        if effective_store is None and settings.app_env in {"staging", "prod"}:
            parsed_redirect = urlsplit(settings.wps_redirect_uri)
            live_cfg = LoginConfig(
                settings.wps_redirect_uri,
                f"{parsed_redirect.scheme}://{parsed_redirect.netloc}",
            )
            namespace = NamespaceConfig(
                APP_ID,
                COMPANY_ID,
                live_cfg.origin,
                live_cfg.redirect_uri,
                live_cfg.capacity,
                live_cfg.browser_origin,
            )
            redis_login_store = RedisLoginStore(
                namespace, redis_url=settings.redis_url.get_secret_value()
            )
            effective_store = redis_login_store
        try:
            login_service, live_oauth = build_live_login_service(
                wps_mode=settings.wps_mode,
                app_id=settings.wps_app_id,
                app_secret=settings.wps_app_secret.get_secret_value(),
                redirect_uri=settings.wps_redirect_uri,
                timeout_connect=settings.wps_timeout_connect,
                timeout_read=settings.wps_timeout_read,
                timeout_write=settings.wps_timeout_write,
                timeout_pool=settings.wps_timeout_pool,
                client=wps_oauth_client,
                store=effective_store,
            )
        except Exception:
            if redis_login_store is not None:
                redis_login_store.close()
            raise
        if confirmation_runtime is not None:
            try:
                confirmation_runtime.check_login(login_service)
            except Exception:
                live_oauth.close()
                if redis_login_store is not None:
                    redis_login_store.close()
                raise
    configure_logging(settings.log_level)

    dist_dir = Path("web/dist")
    serve_static_dist = (
        settings.app_env in {"staging", "prod"} and (dist_dir / "index.html").is_file()
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Every resource is created inside try/finally so a start that fails half-way
        # still disposes the engine (scope §10.4).
        resources: AppResources | None = None
        try:
            resources = build_resources(settings)
            app.state.resources = resources
            verify_database(resources.engine)
            resources.database_status = "ready"
            if isinstance(resources.storage, S3ScanStorage):
                s3_status = probe_s3_storage_status(resources.storage)
                if s3_status != READY:
                    raise ValueError(f"S3 storage is not ready: {s3_status}")
                app.state.storage_checker = s3_storage_checker_for(resources.storage)
            if settings.app_env in {"staging", "prod"}:
                redis_url = settings.redis_url.get_secret_value()
                verify_redis(redis_url)
                app.state.redis_checker = partial(probe_redis_status, redis_url)
            app.state.initialized = True
            logger.info("application.started")
            yield
        finally:
            app.state.initialized = False
            if resources is not None:
                close_resources(resources)
            if live_oauth is not None:
                live_oauth.close()
            if redis_login_store is not None:
                redis_login_store.close()
            logger.info("application.stopped")

    app = FastAPI(title="检测数据录入系统", version="0.1.0", lifespan=lifespan)
    app.state.initialized = False
    app.state.wps_mode = settings.wps_mode
    app.state.login_service = login_service
    app.state.confirmation_runtime = confirmation_runtime
    app.state.resources = None
    app.state.redis_checker = None
    # Branch B is probed per request and never reuses a start-up answer: /readyz executes
    # this callable against the configured backend again on every call.
    app.state.storage_checker = (
        storage_checker_for(Path(settings.storage_local_path))
        if settings.storage_backend == "local"
        else None
    )
    # Added first => innermost, directly above Starlette's exception middleware, so an
    # unhandled error becomes the unified envelope instead of an ad-hoc 500 body.
    # Trace encloses guards so refusals carry a trace; no-store wraps all manual responses.
    if settings.wps_mode == "live" and login_service is not None:
        live_host = urlsplit(login_service.config.redirect_uri).netloc
        live_origin = login_service.config.origin
        auth_origins: frozenset[str] | set[str] = {live_origin}
        access_allowed_hosts = ALLOWED_HOSTS | {live_host}
        access_allowed_origins = {live_origin}
        require_loopback_peer = settings.app_env not in {"staging", "prod"}
        app.add_middleware(
            AuthGuard,
            expected_origins=auth_origins,
            role_mapping=role_mapping,
            allow_static_dist=serve_static_dist,
        )
        app.add_middleware(UnhandledExceptionMiddleware)
        app.add_middleware(
            AccessGuard,
            allowed_hosts=access_allowed_hosts,
            allowed_origins=access_allowed_origins,
            require_loopback_peer=require_loopback_peer,
        )
    else:
        auth_origins = (
            {login_service.config.browser_origin}
            if login_service is not None and login_service.config.browser_origin is not None
            else ALLOWED_ORIGINS
        )
        app.add_middleware(
            AuthGuard,
            expected_origins=auth_origins,
            role_mapping=role_mapping,
            allow_static_dist=serve_static_dist,
        )
        app.add_middleware(UnhandledExceptionMiddleware)
        app.add_middleware(AccessGuard)
    app.add_middleware(TraceMiddleware)
    app.add_middleware(ManualScanNoStore)
    app.add_middleware(AuditLogNoStore)
    install_exception_handlers(app)
    app.include_router(router)
    app.include_router(synthetic_router)
    app.include_router(uploads_router)
    app.include_router(excel_autofill_router)
    app.include_router(manual_scans_router)
    app.include_router(batches_router)
    app.include_router(batch_list_router)
    app.include_router(judgments_router)
    app.include_router(detection_queries_router)
    app.include_router(create_confirmation_router())
    app.include_router(review_router)
    app.include_router(audit_logs_router)
    app.include_router(session_role_router)
    if login_service is not None:
        app.include_router(
            create_wps_login_router(login_service, audit_identity=_record_login_event)
        )
    if serve_static_dist:
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="web-assets")

        @app.get("/", include_in_schema=False)
        def serve_spa_index() -> FileResponse:
            return FileResponse(dist_dir / "index.html")

    return app
