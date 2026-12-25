"""Migration round trip on a throwaway SQLite database (V7).

SYNTHETIC: the database lives under ``tmp_path``; ``var/inspection.db`` is never
touched by this test.
"""

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect

ROOT = Path(__file__).resolve().parents[2]
MODEL_TABLES = {"model_master", "model_alias", "model_pattern", "model_field_template"}
# The M2 revision is no longer ``head`` once M3-a2 adds a later migration, so this
# M2 round-trip test targets the M2 revision explicitly instead of ``head``.
M2_REVISION = "e41da4aaa1e2"


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_upgrade_downgrade_upgrade_round_trip_on_a_temp_database(tmp_path: Path) -> None:
    db_path = tmp_path / "synth-migration.db"
    assert not db_path.exists()

    upgraded = _alembic(db_path, "upgrade", M2_REVISION)
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    assert MODEL_TABLES.issubset(_tables(db_path))

    downgraded = _alembic(db_path, "downgrade", "-1")
    assert downgraded.returncode == 0, downgraded.stdout + downgraded.stderr
    assert not MODEL_TABLES & _tables(db_path)

    again = _alembic(db_path, "upgrade", M2_REVISION)
    assert again.returncode == 0, again.stdout + again.stderr
    assert MODEL_TABLES.issubset(_tables(db_path))

    current = _alembic(db_path, "current")
    assert current.returncode == 0
    assert M2_REVISION in current.stdout


def test_the_dev_database_is_not_touched_by_this_test() -> None:
    """Guard: the round trip must never run against var/inspection.db."""
    dev_db = ROOT / "var" / "inspection.db"
    if not dev_db.exists():
        return
    assert "sqlite:///./var/inspection.db" not in " ".join(
        str(value) for value in os.environ.values()
    )
