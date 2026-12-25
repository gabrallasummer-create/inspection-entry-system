"""Composition-root resources and their lifecycle (scope §10).

Everything the HTTP layer needs is built once in the ``lifespan`` and torn down in a
``finally``, so a start that fails half-way still releases the engine. Read paths obtain
their collaborators through the dependency helpers below and never construct their own.
"""

import hashlib
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from fastapi import Request
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.api.auth_context import SAFE_METHODS, Principal
from src.api.errors import ApiError
from src.application.evidence_query_service import EvidenceQueryService
from src.application.ingestion_service import IngestionService
from src.application.judgment_query_service import JudgmentQueryService
from src.application.judgment_service import JudgmentService
from src.application.resource_ownership import ResourceOwnershipService, validate_owner_user_id
from src.application.review_judgment import review_judgment_policy
from src.application.review_mock_write import ReviewMockWriteService
from src.application.review_service import ReviewService
from src.application.review_standards import ReviewStandardsService
from src.application.wps_login import COMPANY_ID
from src.domain.extraction.ports import OcrProvider
from src.domain.judgment.types import JudgmentPolicy
from src.infrastructure.db import (
    manual_scan_tables,  # noqa: F401 (registers manual drafts)
    review_tables,  # noqa: F401 (registers M6 tables)
)
from src.infrastructure.ocr.bound_bytes_provider import BoundBytesOcrProvider
from src.infrastructure.ocr.controlled_runner import ControlledTransport, RunnerRequest
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider
from src.infrastructure.ocr.paddle_provider import PaddleOcrProvider, load_default_paddle_engine
from src.infrastructure.ocr.tencent_provider import TencentOcrProvider
from src.infrastructure.ocr.vision_probe_runner import RunnerConfig, VisionProbeRunner
from src.infrastructure.ocr.vision_response_adapter import VisionResponseAdapter
from src.infrastructure.storage.local_storage import LocalStorage
from src.infrastructure.storage.s3_scan_storage import S3ScanStorage, ScanStorage
from src.infrastructure.storage.s3_storage import S3Storage

# Head of the existing migration chain. A demo DB is *initialised* by Alembic and then
# only *verified* here — this module never migrates an existing database.
ALEMBIC_HEAD = "08ac14e6b2d9"  # Unified audit log

# Defaults that must be overridden by the demo environment before an app start (§10.3).
DEFAULT_DB_URL = "sqlite:///./var/inspection.db"
DEFAULT_STORAGE_STR = "var/storage"


def default_judgment_policy() -> JudgmentPolicy:
    """The policy snapshot the judgment unit runs on until it becomes configurable.

    ``unit_table`` / ``unit_dimensions`` are ``None`` on purpose and must stay ``None``:
    that is the same ``None`` the extraction-validation path passes (N-2), so both sides
    resolve units against one table. ``unit_table or {}`` would be a *different* fact —
    "nothing is known about any unit" (P1-3) — and would change both the verdict and the
    ``policy_digest``, i.e. silently fork every already-persisted judgment row.
    """

    return JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table=None,
        unit_dimensions=None,
    )


@dataclass
class AppResources:
    """Everything created in the lifespan and closed on shutdown."""

    settings: Settings
    engine: Engine
    session_factory: sessionmaker[Session]
    storage: LocalStorage | S3ScanStorage
    provider: OcrProvider
    ingestion_service: IngestionService
    query_service: EvidenceQueryService
    judgment_service: JudgmentService
    judgment_query_service: JudgmentQueryService
    review_service: ReviewService
    review_standards: ReviewStandardsService
    review_judgment: JudgmentService
    database_status: str = "unknown"


def _ensure_parent_directory(url: str) -> None:
    """Create the parent directory of a file-backed SQLite URL (never touches memory DBs)."""
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return
    path = url[len(prefix) :]
    if not path or path == ":memory:":
        return
    Path(path).parent.mkdir(parents=True, exist_ok=True)


def migration_version(engine: Engine) -> str | None:
    """Read ``alembic_version``; ``None`` when the table is absent or unusable."""
    try:
        with engine.connect() as connection:
            row = connection.execute(text("SELECT version_num FROM alembic_version")).first()
    except SQLAlchemyError:
        return None
    return None if row is None else str(row[0])


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_vision_probe_binary(binary: str, sha: str) -> None:
    """Refuse ``ocr_provider=vision`` unless the compiled probe exists and matches SHA-256."""
    binary_ok = bool(binary and sha and os.path.isfile(binary) and _sha256_file(binary) == sha)
    if not binary_ok:
        raise RuntimeError(
            "ocr_provider=vision 已显式配置，但 vision_probe_binary 缺失/为空/sha256 不匹配，"
            "拒绝静默回落 SyntheticOcrProvider（将掩盖配置错误）。请修正 binary 路径与 sha256，"
            "或将 ocr_provider 改回 mock 以使用合成 provider。"
        )


def build_ocr_provider(settings: Settings) -> OcrProvider:
    """B4 (step-06) + 返修① (step-08)：OCR provider 装配点。

    默认 ocr_provider == "mock" -> 返回 SyntheticOcrProvider（与改造前行为一致，回退不变）。

    当 ocr_provider == "vision" 已显式配置时：
      - 若 vision_probe_binary 存在、非空且 sha256 匹配 -> 构建真实链路
        VisionResponseAdapter(ControlledTransport(VisionProbeRunner(binary form,
        forbid_real_launch=False)))；
      - 否则**显式失败**（`RuntimeError`），**不静默回落 SyntheticOcrProvider**——
        静默回落会掩盖配置错误（调用方误以为用了真实 vision，实际是 mock）。
        需修正 binary 路径与 sha256，或将 ocr_provider 改回 mock。

    step-16：真实 provider 仅接收摄入服务已校验的不可变页字节，每次创建独立
    runner；不把 image_ref 当路径、不读取存储或任意外部文件。识别结果必须回报相同页的
    SHA-256、Apple Vision 来源与一次实际识别。既有几何校验不变。
    应用装配的验证限已登记样本。正式工作台和生产扫描件另行验收。
    """
    if settings.ocr_provider == "paddle":
        return PaddleOcrProvider(engine=load_default_paddle_engine())
    if settings.ocr_provider == "tencent":
        return TencentOcrProvider(enable_cloud_ocr=settings.enable_cloud_ocr)
    if settings.ocr_provider == "vision":
        binary = settings.vision_probe_binary
        sha = settings.vision_probe_binary_sha256
        validate_vision_probe_binary(binary, sha)
        config = RunnerConfig(
            recognition_seconds=30.0,
            global_seconds=60.0,
            term_grace_seconds=5.0,
            drain_seconds=2.0,
            poll_seconds=0.1,
            raw_output_bytes=2_000_000,
            normalized_output_bytes=2_000_000,
            max_input_bytes=8_000_000,
            root_bytes=8_000_000,
            launch_limit=1,
            perform_limit=1,
        )

        def for_page(data: bytes) -> OcrProvider:
            def input_source(req: RunnerRequest, root: Path) -> tuple[bytes, str]:
                # Identity is opaque; never open image_ref or consult the runner root.
                return data, "recognize"

            runner = VisionProbeRunner(
                probe_binary=binary,
                probe_binary_sha256=sha,
                forbid_real_launch=False,
                require_page_binding=True,
                allow_any_png=True,
                config=config,
                input_source=input_source,
                controlled_root_prefix="codex-vision-ab-run-",
            )
            return VisionResponseAdapter(ControlledTransport(runner))

        return BoundBytesOcrProvider(for_page)
    # 默认 mock（未显式配置 vision）：回落 Synthetic，行为不变
    return SyntheticOcrProvider()


def build_resources(settings: Settings) -> AppResources:
    """Create engine / session factory / storage / services for one app instance.

    Ownership of the engine is **transferred only on a successful return**: from that point
    on the caller (``src.api.main``'s ``lifespan``) releases it through ``close_resources``.
    A build that fails half-way never hands anything over, so the caller's ``finally`` has no
    resources object to close and the engine would leak (scope §10.4). Everything after
    ``create_engine`` therefore runs inside ``try/except``: on any failure the engine is
    disposed here and the original exception is re-raised unchanged — same type, same
    traceback, never wrapped and never swallowed.
    """
    db_url = settings.db_url.get_secret_value()
    _ensure_parent_directory(db_url)
    engine = create_engine(db_url)
    try:
        session_factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
        storage: LocalStorage | S3ScanStorage
        if settings.storage_backend == "s3":
            storage = S3ScanStorage(
                S3Storage(
                    endpoint_url=settings.s3_endpoint_url,
                    bucket=settings.s3_bucket,
                    access_key_id=settings.s3_access_key_id.get_secret_value(),
                    secret_access_key=settings.s3_secret_access_key.get_secret_value(),
                )
            )
        else:
            storage = LocalStorage(Path(settings.storage_local_path))
        provider: OcrProvider = build_ocr_provider(settings)
        ingestion_service = IngestionService(
            settings=settings,
            session_factory=session_factory,
            storage=storage,
            provider=provider,
        )
        query_service = EvidenceQueryService(session_factory)
        # M4-a2: the judgment unit owns its own transactions (N-1), so it only needs the
        # session factory — plus the policy snapshot, injected here because the service
        # itself must never read configuration (§6). One policy object for the whole
        # process: swapping it changes `policy_digest`, i.e. every new judgment row.
        judgment_service = JudgmentService(
            session_factory=session_factory, policy=default_judgment_policy()
        )
        judgment_query_service = JudgmentQueryService(session_factory)
        return AppResources(
            settings=settings,
            engine=engine,
            session_factory=session_factory,
            storage=storage,
            provider=provider,
            ingestion_service=ingestion_service,
            query_service=query_service,
            judgment_service=judgment_service,
            judgment_query_service=judgment_query_service,
            review_service=ReviewService(session_factory),
            review_standards=ReviewStandardsService(session_factory),
            review_judgment=JudgmentService(
                session_factory=session_factory, policy=review_judgment_policy()
            ),
        )
    except BaseException:
        # BaseException on purpose: a build interrupted by KeyboardInterrupt/SystemExit
        # leaks the engine just as much as one interrupted by OSError. `raise` on its own
        # re-raises the active exception object with its original traceback.
        engine.dispose()
        raise


def close_resources(resources: AppResources) -> None:
    """Release the engine and S3 transport. Safe to call twice; never raises to the caller."""
    try:
        if isinstance(resources.storage, S3ScanStorage):
            resources.storage.close()
    finally:
        resources.engine.dispose()


def get_resources(request: Request) -> AppResources:
    resources: AppResources = request.app.state.resources
    return resources


def get_storage(request: Request) -> ScanStorage:
    return get_resources(request).storage


def get_session_factory(request: Request) -> sessionmaker[Session]:
    return get_resources(request).session_factory


def get_ingestion_service(request: Request) -> IngestionService:
    return get_resources(request).ingestion_service


def get_query_service(request: Request) -> EvidenceQueryService:
    return get_resources(request).query_service


def get_judgment_service(request: Request) -> JudgmentService:
    return get_resources(request).judgment_service


def get_judgment_query_service(request: Request) -> JudgmentQueryService:
    return get_resources(request).judgment_query_service


def get_review_service(request: Request) -> ReviewService:
    return get_resources(request).review_service


def get_review_standards(request: Request) -> ReviewStandardsService:
    return get_resources(request).review_standards


def get_review_judgment(request: Request) -> JudgmentService:
    return get_resources(request).review_judgment


def current_principal(request: Request) -> Principal:
    """Only consume the principal installed by AuthGuard, never user declarations."""
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, Principal):
        raise ApiError(503, "AUTH_UNCONFIGURED", "authentication context is unavailable")
    if principal.company_id != COMPANY_ID:
        raise ApiError(401, "SESSION_REQUIRED", "a valid login session is required")
    try:
        validate_owner_user_id(principal.user_id)
    except (TypeError, ValueError):
        raise ApiError(401, "SESSION_REQUIRED", "a valid login session is required") from None
    return principal


def require_batch_access(batch_id: str, request: Request) -> None:
    """Evidence routers opt into tenant-wide reads while preserving ownership for writes."""
    if request.method not in SAFE_METHODS:
        require_owned_batch(batch_id, request)
        return
    principal = current_principal(request)
    ownership = ResourceOwnershipService(get_session_factory(request))
    if not ownership.batch_in_read_scope(
        batch_id=batch_id, owner_user_id=principal.read_owner_user_id
    ):
        raise ApiError(404, "BATCH_NOT_FOUND", "找不到该批次", hint="请返回列表重新选择")


def require_owned_batch(batch_id: str, request: Request) -> None:
    """A router dependency: refuse before business lookup, judgment or file reads."""
    principal = current_principal(request)
    ownership = ResourceOwnershipService(get_session_factory(request))
    if not ownership.owns_batch(batch_id=batch_id, owner_user_id=principal.user_id):
        raise ApiError(404, "BATCH_NOT_FOUND", "找不到该批次", hint="请返回列表重新选择")


def get_review_mock_write(request: Request) -> ReviewMockWriteService:
    resources = get_resources(request)
    mock_root = (
        Path("/tmp/x20-m6-mock-targets")
        if resources.settings.storage_backend == "s3"
        else Path(resources.settings.storage_local_path) / "m6-mock-targets"
    )
    return ReviewMockWriteService(
        resources.session_factory,
        resources.review_service,
        mock_root,
    )
