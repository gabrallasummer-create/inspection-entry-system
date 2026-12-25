"""M6 additive migration and evidence-preserving downgrade on temporary SQLite."""

from conftest import ALEMBIC_HEAD
from sqlalchemy import create_engine, inspect, text

from tests.contract.test_resource_ownership_migration import add, alembic, ok, rows

OLD = "e6a2f91c4d83"
NEW = "a25e6b4c901d"


def test_review_upgrade_preserves_batch_and_matches_registered_metadata(tmp_path):
    db = tmp_path / "review.sqlite"
    ok(db, "upgrade", OLD)
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as connection:
            add(connection, "fixture-batch", "a" * 64, "fixture-owner")
        before = rows(engine)
        ok(db, "upgrade", "head")
        assert rows(engine) == before
        assert {"human_review", "human_review_audit", "human_standard_draft"} <= set(
            inspect(engine).get_table_names()
        )
        with engine.connect() as connection:
            assert (
                connection.scalar(text("SELECT version_num FROM alembic_version")) == ALEMBIC_HEAD
            )
        ok(db, "check")
        ok(db, "downgrade", OLD)
        assert rows(engine) == before
    finally:
        engine.dispose()


def test_review_downgrade_keeps_evidence_and_schema_when_nonempty(tmp_path):
    db = tmp_path / "evidence.sqlite"
    ok(db, "upgrade", NEW)
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO human_standard_draft (id,owner_user_id,payload,created_at) "
                    "VALUES ('draft','fixture-owner','{}','2026-01-15 00:00:00')"
                )
            )
        tables = set(inspect(engine).get_table_names())
        failed = alembic(db, "downgrade", OLD)
        assert failed.returncode != 0
        assert "M6_DOWNGRADE_HAS_REVIEW_EVIDENCE" in failed.stderr
        assert set(inspect(engine).get_table_names()) == tables
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM human_standard_draft")) == 1
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == NEW
    finally:
        engine.dispose()
