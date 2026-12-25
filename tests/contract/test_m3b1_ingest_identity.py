"""M3-b1 ingestion-identity contract tests, on a database built by the **real migration**.

Why this file exists separately from ``test_ingestion_pipeline.py``: that file builds its
schema with ``Base.metadata.create_all``, which would happily create whatever the ORM
happens to declare today. A migration-backed database is the only thing that can prove
the new head is actually usable — the previous round moved ``ALEMBIC_HEAD`` and made
``ingest_identity`` NOT NULL while the service still wrote the old columns, and
``create_all`` would have papered over exactly that mismatch.

Everything here is SYNTHETIC: the database file and the storage root live under
``tmp_path``; ``var/inspection.db`` and ``docs/samples/`` are never touched.
"""

import hashlib
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.api.deps import ALEMBIC_HEAD, migration_version
from src.api.main import verify_database
from src.application.ingestion_service import (
    CONFLICT_DUPLICATE_CONTENT_CONTEXT,
    IngestionRequest,
    IngestionService,
    PageInput,
)
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.model_tables import ModelFieldTemplate, ModelMaster
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider
from src.infrastructure.storage.local_storage import LocalStorage

ROOT = Path(__file__).resolve().parents[2]
FIXED_NOW = datetime(2026, 1, 15, 12, 0, 0)
DETECTION_DATE = date(2026, 1, 15)
MODEL_ID = "syn-model-1"
PAGE_BYTES = b"ABC"


# -- independent recomputation (no application code) ---------------------------------


def _bundle_digest(pages: tuple[tuple[int, bytes], ...]) -> str:
    """Recompute the ``page-bundle-v1`` digest from first principles."""
    parts = [b"page-bundle-v1\n"]
    for page_no, data in sorted(pages, key=lambda item: item[0]):
        parts.append(f"{page_no}:{len(data)}:{hashlib.sha256(data).hexdigest()}\n".encode())
    return hashlib.sha256(b"".join(parts)).hexdigest()


def _expected_image_identity(file_digest: str) -> str:
    """The M3-b1 image identity: ``sha256("img\\x1f" + file_digest)``."""
    return hashlib.sha256(b"img\x1f" + file_digest.encode("ascii")).hexdigest()


# -- harness --------------------------------------------------------------------------


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True
    )


def _migrated(tmp_path: Path):
    """A throw-away SQLite database that only Alembic has ever written to."""
    db_path = tmp_path / "synth-migrated.db"
    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    engine = create_engine(f"sqlite:///{db_path}")
    return engine, sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _seed_model(factory: sessionmaker[Session]) -> None:
    with factory() as session:
        session.add(
            ModelMaster(
                id=MODEL_ID,
                model_code="SYN-A100",
                name="SYNTHETIC SYN-A100",
                category="cell",
                status="enabled",
                effective_from=date(2024, 1, 1),
                effective_to=None,
                source="synthetic",
                created_by="synth-tester",
                created_at=FIXED_NOW,
                updated_at=FIXED_NOW,
            )
        )
        for index, field_name in enumerate(("field_1", "field_2", "field_3")):
            session.add(
                ModelFieldTemplate(
                    id=f"{MODEL_ID}-tpl-{index}",
                    model_id=MODEL_ID,
                    field_name=field_name,
                    field_type="numeric",
                    unit="mm",
                    required=False,
                    sort_order=index,
                    source="synthetic",
                    created_by="synth-tester",
                    created_at=FIXED_NOW,
                    updated_at=FIXED_NOW,
                )
            )
        session.commit()


def _service(
    settings: Settings, factory: sessionmaker[Session], storage_root: Path
) -> IngestionService:
    return IngestionService(
        settings=settings,
        session_factory=factory,
        storage=LocalStorage(storage_root, now=lambda: FIXED_NOW),
        provider=SyntheticOcrProvider(),  # type: ignore[arg-type]
        clock=lambda: FIXED_NOW,
    )


def _request(
    *,
    file_name: str = "syn.png",
    detection_date: date | None = DETECTION_DATE,
    source_digest: str | None = None,
    render_params_digest: str | None = None,
) -> IngestionRequest:
    return IngestionRequest(
        pages=(
            PageInput(
                page_no=1,
                data=PAGE_BYTES,
                extension="png",
                image_ref="SYNTHETIC-PAGE-1",
                dpi=None,
                layout_hint="table",
                width=0,
                height=0,
            ),
        ),
        file_name=file_name,
        uploaded_by="synth-user",
        detection_date=detection_date,
        detection_date_source="manual",
        source_digest=source_digest,
        render_params_digest=render_params_digest,
    )


def _batch(factory: sessionmaker[Session], batch_id: str) -> ScanBatch | None:
    with factory() as session:
        return session.get(ScanBatch, batch_id)


# -- tests ----------------------------------------------------------------------------


def test_startup_migration_check_passes_on_a_migrated_database(tmp_path: Path) -> None:
    """Alembic's own head and the production ``ALEMBIC_HEAD`` are the same revision."""
    engine, _factory = _migrated(tmp_path)
    try:
        assert migration_version(engine) == ALEMBIC_HEAD
        verify_database(engine)  # raises if the two ever drift apart again
    finally:
        engine.dispose()


def test_image_ingest_on_migrated_head_writes_the_image_identity(
    tmp_path: Path, settings: Settings
) -> None:
    """1) ingest succeeds, 2) ``ingest_identity`` is non-NULL, 3) it is the image formula."""
    engine, factory = _migrated(tmp_path)
    try:
        _seed_model(factory)
        service = _service(settings, factory, tmp_path / "storage")
        outcome = service.ingest(_request())
        assert outcome.batch_id, outcome
        assert outcome.failed_stage is None, outcome.failure_reason

        batch = _batch(factory, outcome.batch_id)
        assert batch is not None
        expected_digest = _bundle_digest(((1, PAGE_BYTES),))
        assert batch.file_digest == expected_digest
        assert batch.ingest_identity is not None, "ingest_identity must never be NULL"
        assert batch.ingest_identity == _expected_image_identity(expected_digest)
        assert len(batch.ingest_identity) == 64
        # image mode carries no PDF provenance
        assert batch.source_digest is None
        assert batch.render_params_digest is None
    finally:
        engine.dispose()


def test_duplicate_image_ingest_on_migrated_head_is_reused(
    tmp_path: Path, settings: Settings
) -> None:
    """4) a second identical image is still reused, and a context change still conflicts."""
    engine, factory = _migrated(tmp_path)
    try:
        _seed_model(factory)
        service = _service(settings, factory, tmp_path / "storage")

        first = service.ingest(_request())
        second = service.ingest(_request(file_name="renamed.png"))
        assert second.reused is True
        assert second.batch_id == first.batch_id

        with factory() as session:
            rows = list(session.scalars(select(ScanBatch)).all())
        assert len(rows) == 1, "the unique constraint must still reject a second batch"
        assert rows[0].ingest_identity == _expected_image_identity(rows[0].file_digest)

        other = service.ingest(_request(detection_date=date(2026, 5, 1)))
        assert other.conflict is True
        assert other.conflict_reason == CONFLICT_DUPLICATE_CONTENT_CONTEXT
        assert other.existing_batch_id == first.batch_id
    finally:
        engine.dispose()


def test_incomplete_pdf_provenance_is_refused_before_any_transaction(
    tmp_path: Path, settings: Settings
) -> None:
    """Half a provenance pair would silently degrade to the wrong identity."""
    with pytest.raises(ValueError, match="must be supplied together"):
        _request(source_digest="a" * 64)
    with pytest.raises(ValueError, match="must be supplied together"):
        _request(render_params_digest="b" * 64)
    # Both present is accepted at construction time (the PDF path itself is not this round).
    assert _request(source_digest="a" * 64, render_params_digest="b" * 64).source_digest == "a" * 64
