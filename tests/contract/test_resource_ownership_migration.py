"""U3 migration contract: temporary SQLite only, no real database or network."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[2]
OLD = "b5e1c9a4d7f2"
NEW = "e6a2f91c4d83"


def alembic(db, *args):
    env = dict(os.environ, DB_URL=f"sqlite:///{db}", PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-B", "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
    )


def ok(db, *args):
    r = alembic(db, *args)
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def add(connection, key, identity, owner="not-used", *, old=False):
    columns = (
        "id,source,uploaded_by,file_name,file_digest,ingest_identity,digest_protocol,"
        "byte_size,page_count,status,attempt_count,trace_id,attempt_token,created_at,updated_at"
    )
    values = (
        ":key,'upload','legacy','fixture.png',:digest,:identity,'page-bundle-v1',"
        "1,1,'done',1,:key,:key,'2026-01-15 00:00:00','2026-01-15 00:00:00'"
    )
    if not old:
        columns += ",owner_user_id"
        values += ",:owner"
    connection.execute(
        text(f"INSERT INTO scan_batch ({columns}) VALUES ({values})"),
        dict(key=key, digest="a" * 64, identity=identity, owner=owner),
    )


def rows(engine):
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text("SELECT * FROM scan_batch ORDER BY id"))]


def test_upgrade_keeps_all_old_cells_and_leaves_owner_null(tmp_path):
    db = tmp_path / "legacy.sqlite"
    ok(db, "upgrade", OLD)
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        add(c, "legacy", "1" * 64, old=True)
    before = rows(eng)
    ok(db, "upgrade", NEW)
    assert [c["name"] for c in inspect(eng).get_columns("scan_batch")][-1] == "owner_user_id"
    after = rows(eng)
    assert [r[:-1] for r in after] == before
    assert after[0][-1] is None
    with eng.connect() as c:
        assert c.scalar(text("SELECT version_num FROM alembic_version")) == NEW
    # Check the complete current metadata only after asserting this historical migration.
    ok(db, "upgrade", "head")
    ok(db, "check")
    eng.dispose()


def test_both_unique_domains_are_enforced_by_real_inserts(tmp_path):
    db = tmp_path / "unique.sqlite"
    ok(db, "upgrade", NEW)
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        add(c, "A", "1" * 64, "A")
        add(c, "B", "1" * 64, "B")
        add(c, "unknown", "1" * 64, None)
    for key, owner in [("A-again", "A"), ("null-again", None)]:
        with pytest.raises(IntegrityError), eng.begin() as c:
            add(c, key, "1" * 64, owner)
    assert len(rows(eng)) == 3
    constraints = inspect(eng).get_unique_constraints("scan_batch")
    assert any(u["column_names"] == ["owner_user_id", "ingest_identity"] for u in constraints)
    indexes = inspect(eng).get_indexes("scan_batch")
    partial = next(i for i in indexes if i["name"] == "uq_scan_batch_unowned_ingest_identity")
    assert (
        partial["unique"]
        and str(partial["dialect_options"]["sqlite_where"]) == "owner_user_id IS NULL"
    )
    eng.dispose()


def test_conflicting_downgrade_refuses_before_any_schema_or_row_change(tmp_path):
    db = tmp_path / "refused.sqlite"
    ok(db, "upgrade", NEW)
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        add(c, "A", "1" * 64, "A")
        add(c, "B", "1" * 64, "B")
    before = rows(eng)
    with eng.connect() as c:
        ddl_before = list(
            c.execute(text("SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
        )
    failed = alembic(db, "downgrade", OLD)
    assert failed.returncode != 0 and "U3_DOWNGRADE_CONFLICT" in failed.stderr
    assert rows(eng) == before
    with eng.connect() as c:
        assert (
            list(c.execute(text("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")))
            == ddl_before
        )
        assert c.scalar(text("SELECT version_num FROM alembic_version")) == NEW
    eng.dispose()


def test_nonconflicting_round_trip_restores_global_uniqueness(tmp_path):
    db = tmp_path / "roundtrip.sqlite"
    ok(db, "upgrade", NEW)
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        add(c, "A", "1" * 64, "A")
        add(c, "B", "2" * 64, "B")
    before = rows(eng)
    ok(db, "downgrade", OLD)
    assert "owner_user_id" not in {c["name"] for c in inspect(eng).get_columns("scan_batch")}
    with pytest.raises(IntegrityError), eng.begin() as c:
        add(c, "duplicate", "1" * 64, old=True)
    ok(db, "upgrade", NEW)
    assert [r[:-1] for r in rows(eng)] == [r[:-1] for r in before]
    assert all(r[-1] is None for r in rows(eng))
    # Check the complete current metadata only after asserting this historical migration.
    ok(db, "upgrade", "head")
    ok(db, "check")
    eng.dispose()
