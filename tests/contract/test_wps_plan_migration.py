"""Additive plan schema and downgrade refusal preserve confirmation evidence."""

from sqlalchemy import create_engine, inspect, text

from tests.contract.test_resource_ownership_migration import add, alembic, ok, rows

OLD = "a25e6b4c901d"
NEW = "c37b9a2e610f"


def test_upgrade_keeps_existing_records_and_matches_metadata(tmp_path):
    db = tmp_path / "plan.sqlite"
    ok(db, "upgrade", OLD)
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as connection:
            add(connection, "fixture-batch", "a" * 64, "fixture-owner")
        before = rows(engine)
        ok(db, "upgrade", "head")
        assert rows(engine) == before
        assert "human_wps_plan" in inspect(engine).get_table_names()
        ok(db, "check")
        ok(db, "downgrade", OLD)
        assert rows(engine) == before
        assert "human_wps_plan" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_downgrade_with_plan_evidence_refuses_without_dropping_table(tmp_path):
    db = tmp_path / "evidence.sqlite"
    ok(db, "upgrade", NEW)
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as connection:
            add(connection, "fixture-batch", "a" * 64, "fixture-owner")
            connection.execute(
                text(
                    "INSERT INTO human_wps_plan "
                    "(batch_id,review_digest,plan_digest,payload,actor,trace_id,created_at) "
                    "VALUES ('fixture-batch','a','b','{}','fixture-owner','trace',"
                    "'2026-01-15 00:00:00')"
                )
            )
        result = alembic(db, "downgrade", OLD)
        assert result.returncode != 0 and "WPS_PLAN_DOWNGRADE_HAS_EVIDENCE" in result.stderr
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM human_wps_plan")) == 1
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == NEW
    finally:
        engine.dispose()
