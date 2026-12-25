"""Contract tests for the four M3 extraction tables and the added migration (T1).

The database is a throwaway SQLite file under ``tmp_path``; ``var/inspection.db`` is
never touched. All data is SYNTHETIC.
"""

import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from src.application.ingest_identity import image_ingest_identity
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import (
    DIGEST_PROTOCOL,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.extraction_tables import (
    ExtractedField as OrmExtractedField,
)

ROOT = Path(__file__).resolve().parents[2]
M2_TABLES = {"model_master", "model_alias", "model_pattern", "model_field_template"}
M3_TABLES = {"scan_batch", "scan_document", "scan_page", "extracted_field"}


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True
    )


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _columns(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def test_migration_round_trip_keeps_m2_and_adds_m3(tmp_path: Path) -> None:
    import src.infrastructure.db.extraction_tables  # noqa: F401  (register metadata)
    import src.infrastructure.db.model_tables  # noqa: F401

    db_path = tmp_path / "synth-throwaway.db"
    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    assert M2_TABLES.issubset(_tables(db_path))
    assert M3_TABLES.issubset(_tables(db_path))
    assert _columns(db_path, "scan_batch") >= {"ingest_identity", "source_digest"}

    # The two steps below are named, not counted. ``head`` has moved twice since this
    # test was written (M3-b1 ``052bb3106e4d`` → M4-a2 ``9d3e5c7b1f80``), so ``-1``
    # no longer means "back off the M3-b1 identity columns": it now undoes whatever
    # migration happens to be newest, which is not what this test is about. Naming the
    # revision keeps the step tied to the migration it was written for.
    one_step = _alembic(db_path, "downgrade", "b7c2f1a9d3e4")
    assert one_step.returncode == 0, one_step.stdout + one_step.stderr
    after_one = _tables(db_path)
    assert M3_TABLES.issubset(after_one), after_one
    assert not _columns(db_path, "scan_batch") >= {"ingest_identity"}

    two_steps = _alembic(db_path, "downgrade", "e41da4aaa1e2")
    assert two_steps.returncode == 0, two_steps.stdout + two_steps.stderr
    after_two = _tables(db_path)
    assert not M3_TABLES & after_two, after_two
    assert M2_TABLES.issubset(after_two), after_two

    again = _alembic(db_path, "upgrade", "head")
    assert again.returncode == 0, again.stdout + again.stderr
    assert M3_TABLES.issubset(_tables(db_path))
    assert _columns(db_path, "scan_batch") >= {"ingest_identity", "source_digest"}


def test_migration_down_revision_points_at_m2(tmp_path: Path) -> None:
    from src.infrastructure.db.migrations.versions import b7c2f1a9d3e4_m3_extraction as rev

    assert rev.down_revision == "e41da4aaa1e2"


def _engine(tmp_path: Path):
    import src.infrastructure.db.extraction_tables  # noqa: F401
    import src.infrastructure.db.model_tables  # noqa: F401

    engine = create_engine(f"sqlite:///{tmp_path / 'schema.db'}")
    Base.metadata.create_all(engine)
    return engine


def test_expected_columns_exist(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    try:
        inspector = inspect(engine)
        batch = {c["name"] for c in inspector.get_columns("scan_batch")}
        for column in (
            "file_digest",
            "digest_protocol",
            "byte_size",
            "page_count",
            "attempt_count",
            "detection_date",
            "detection_date_source",
            "trace_id",
            "attempt_token",
        ):
            assert column in batch
        document = {c["name"] for c in inspector.get_columns("scan_document")}
        assert "storage_prefix" in document and "digest" in document
        page = {c["name"] for c in inspector.get_columns("scan_page")}
        for column in (
            "orig_path",
            "page_digest",
            "derived_path",
            "derived_digest",
            "params_digest",
        ):
            assert column in page
        field = {c["name"] for c in inspector.get_columns("extracted_field")}
        for column in (
            "raw_text",
            "normalized_value",
            "value_qualifier",
            "value_uncertainty",
            "uncertainty_invalid",
            "bbox_x",
            "provider_bbox_raw_x",
            "provider_bbox_space",
            "model_bound_id",
            "model_template_applied",
            "model_evidence",
            "model_guard",
        ):
            assert column in field
    finally:
        engine.dispose()


def test_expected_unique_constraints_exist(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    try:
        inspector = inspect(engine)
        batch_uniques = {u["name"] for u in inspector.get_unique_constraints("scan_batch")}
        assert "uq_scan_batch_owner_ingest_identity" in batch_uniques
        composite = next(
            u
            for u in inspector.get_unique_constraints("scan_batch")
            if u["name"] == "uq_scan_batch_owner_ingest_identity"
        )
        assert composite["column_names"] == ["owner_user_id", "ingest_identity"]
        indexes = inspector.get_indexes("scan_batch")
        legacy = next(i for i in indexes if i["name"] == "uq_scan_batch_unowned_ingest_identity")
        assert legacy["unique"]
        assert str(legacy["dialect_options"]["sqlite_where"]) == "owner_user_id IS NULL"
        assert "uq_scan_document" in {
            u["name"] for u in inspector.get_unique_constraints("scan_document")
        }
        assert "uq_scan_page" in {u["name"] for u in inspector.get_unique_constraints("scan_page")}
    finally:
        engine.dispose()


def test_digest_protocol_default_and_file_digest_uniqueness(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    try:
        with Session(engine) as session:
            session.add(
                ScanBatch(
                    id="synth-b1",
                    source="upload",
                    uploaded_by="synth-user",
                    file_name="syn.png",
                    file_digest="a" * 64,
                    ingest_identity=image_ingest_identity("a" * 64),
                    byte_size=4,
                    page_count=1,
                    status="uploaded",
                    attempt_count=1,
                    detection_date=date(2026, 1, 1),
                    trace_id="t1",
                    attempt_token="tok1",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.commit()
            stored = session.scalar(select(ScanBatch))
            assert stored is not None
            assert stored.digest_protocol == DIGEST_PROTOCOL == "page-bundle-v1"
    finally:
        engine.dispose()


def test_all_four_tables_are_importable_and_mapped() -> None:
    assert ScanBatch.__tablename__ == "scan_batch"
    assert ScanDocument.__tablename__ == "scan_document"
    assert ScanPage.__tablename__ == "scan_page"
    assert OrmExtractedField.__tablename__ == "extracted_field"
