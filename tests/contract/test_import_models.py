"""Contract tests for ``scripts/import_models.py``.

Every fixture is SYNTHETIC: the CSVs carry invented model codes, and the database is
a throwaway SQLite file under ``tmp_path``. ``var/inspection.db`` is never touched.
"""

import csv
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.infrastructure.db.base import Base
from src.infrastructure.db.model_tables import ModelAlias, ModelMaster, ModelPattern

ROOT = Path(__file__).resolve().parents[2]

MASTER_HEADER = ["id", "model_code", "name", "category", "status", "effective_from", "effective_to"]
MASTER_ROWS = [
    ["syn-m-1", "SYNTHETIC-A100", "SYNTHETIC model A100", "cell", "enabled", "2024-01-01", ""],
    ["syn-m-2", "SYNTHETIC-B200", "SYNTHETIC model B200", "cell", "enabled", "2024-01-01", ""],
]
ALIAS_HEADER = ["id", "alias", "model_id"]
ALIAS_ROWS = [["syn-a-1", "SYNTHETIC-A100-CUSTOMER", "syn-m-1"]]
PATTERN_HEADER = ["id", "model_id", "pattern", "priority", "kind"]
PATTERN_ROWS = [["syn-p-1", "syn-m-1", r"SYNTHETIC-A\d{3}", "10", "regex"]]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """Throwaway SQLite file with the M2 schema already created."""
    path = tmp_path / "synth-contract.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    return path


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def _run(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"
    return subprocess.run(
        [sys.executable, "-m", "scripts.import_models", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def _rows(db_path: Path, model: type) -> list[object]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with Session(engine) as session:
            return list(session.scalars(select(model)).all())
    finally:
        engine.dispose()


def test_dry_run_reports_the_batch_without_writing(db_path: Path, tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    result = _run(db_path, "--file", str(csv_path), "--kind", "master")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mode=dry-run" in result.stdout
    assert "inserted=2" in result.stdout
    assert "skipped=0" in result.stdout
    assert _rows(db_path, ModelMaster) == []


def test_apply_writes_rows_and_fills_audit_columns(db_path: Path, tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    result = _run(
        db_path,
        "--file",
        str(csv_path),
        "--kind",
        "master",
        "--apply",
        "--source",
        "synthetic-csv",
        "--actor",
        "synthetic-tester",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    stored = _rows(db_path, ModelMaster)
    assert len(stored) == 2
    for row in stored:
        assert row.source == "synthetic-csv"  # type: ignore[attr-defined]
        assert row.created_by == "synthetic-tester"  # type: ignore[attr-defined]
        assert row.created_at is not None  # type: ignore[attr-defined]


def test_identical_content_is_skipped_and_never_duplicated(db_path: Path, tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(csv_path), "--kind", "master", "--apply").returncode == 0
    again = _run(db_path, "--file", str(csv_path), "--kind", "master", "--apply")
    assert again.returncode == 0, again.stdout + again.stderr
    assert "inserted=0" in again.stdout
    assert "skipped=2" in again.stdout
    assert len(_rows(db_path, ModelMaster)) == 2


def test_different_content_is_a_conflict_and_is_not_overwritten(
    db_path: Path, tmp_path: Path
) -> None:
    csv_path = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(csv_path), "--kind", "master", "--apply").returncode == 0

    changed = [list(row) for row in MASTER_ROWS]
    changed[0][2] = "SYNTHETIC renamed A100"
    conflict_path = _write_csv(tmp_path / "synthetic-master-changed.csv", MASTER_HEADER, changed)
    result = _run(db_path, "--file", str(conflict_path), "--kind", "master", "--apply")
    assert result.returncode != 0
    assert "conflicts=1" in result.stdout
    assert "code=conflict" in result.stdout
    stored = {row.id: row.name for row in _rows(db_path, ModelMaster)}  # type: ignore[attr-defined]
    assert stored["syn-m-1"] == "SYNTHETIC model A100"


def test_alias_duplicate_inside_one_batch_is_rejected(db_path: Path, tmp_path: Path) -> None:
    master = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(master), "--kind", "master", "--apply").returncode == 0

    duplicated = [
        ["syn-a-1", "SYNTHETIC-A100-CUSTOMER", "syn-m-1"],
        ["syn-a-2", "SYNTHETIC-A100-CUSTOMER", "syn-m-2"],
    ]
    alias_path = _write_csv(tmp_path / "synthetic-alias.csv", ALIAS_HEADER, duplicated)
    result = _run(db_path, "--file", str(alias_path), "--kind", "alias", "--apply")
    assert result.returncode != 0
    assert "duplicate_key" in result.stdout
    assert _rows(db_path, ModelAlias) == []


def test_alias_already_pointing_at_another_model_is_a_conflict(
    db_path: Path, tmp_path: Path
) -> None:
    master = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(master), "--kind", "master", "--apply").returncode == 0
    alias = _write_csv(tmp_path / "synthetic-alias.csv", ALIAS_HEADER, ALIAS_ROWS)
    assert _run(db_path, "--file", str(alias), "--kind", "alias", "--apply").returncode == 0

    second = _write_csv(
        tmp_path / "synthetic-alias-2.csv",
        ALIAS_HEADER,
        [["syn-a-2", "SYNTHETIC-A100-CUSTOMER", "syn-m-2"]],
    )
    result = _run(db_path, "--file", str(second), "--kind", "alias", "--apply")
    assert result.returncode != 0
    assert "alias_conflict" in result.stdout
    assert len(_rows(db_path, ModelAlias)) == 1


def test_uncompilable_pattern_is_rejected_before_any_write(db_path: Path, tmp_path: Path) -> None:
    master = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(master), "--kind", "master", "--apply").returncode == 0

    broken = _write_csv(
        tmp_path / "synthetic-pattern.csv",
        PATTERN_HEADER,
        [["syn-p-1", "syn-m-1", "SYN-[A", "10", "regex"]],
    )
    dry_run = _run(db_path, "--file", str(broken), "--kind", "pattern")
    assert "bad_regex" in dry_run.stdout
    assert _rows(db_path, ModelPattern) == []
    assert _run(db_path, "--file", str(broken), "--kind", "pattern", "--apply").returncode != 0
    assert _rows(db_path, ModelPattern) == []


def test_missing_columns_block_the_batch(db_path: Path, tmp_path: Path) -> None:
    partial = _write_csv(
        tmp_path / "synthetic-partial.csv", ["id", "model_code"], [["syn-m-1", "SYNTHETIC-A100"]]
    )
    result = _run(db_path, "--file", str(partial), "--kind", "master", "--apply")
    assert result.returncode != 0
    assert "missing_columns" in result.stdout


def test_unknown_model_id_is_rejected(db_path: Path, tmp_path: Path) -> None:
    orphan = _write_csv(
        tmp_path / "synthetic-alias-orphan.csv",
        ALIAS_HEADER,
        [["syn-a-1", "SYNTHETIC-A100-CUSTOMER", "syn-does-not-exist"]],
    )
    result = _run(db_path, "--file", str(orphan), "--kind", "alias", "--apply")
    assert result.returncode != 0
    assert "missing_model_id" in result.stdout
    assert _rows(db_path, ModelAlias) == []


def test_v2_alias_conflict_is_detected_after_normalisation(db_path: Path, tmp_path: Path) -> None:
    """SYNTHETIC: `A-100`, `A100` and the full-width `ａ１００` are the same alias."""
    master = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(master), "--kind", "master", "--apply").returncode == 0
    first = _write_csv(
        tmp_path / "synthetic-alias-a.csv", ALIAS_HEADER, [["syn-a-1", "A-100", "syn-m-1"]]
    )
    assert _run(db_path, "--file", str(first), "--kind", "alias", "--apply").returncode == 0

    for variant in ("A100", "ａ１００", "a 100"):
        second = _write_csv(
            tmp_path / f"synthetic-alias-{abs(hash(variant))}.csv",
            ALIAS_HEADER,
            [["syn-a-2", variant, "syn-m-2"]],
        )
        result = _run(db_path, "--file", str(second), "--kind", "alias", "--apply")
        assert result.returncode != 0, variant
        assert "alias_conflict" in result.stdout, variant
    assert len(_rows(db_path, ModelAlias)) == 1


def test_v2_alias_colliding_inside_one_batch_is_rejected(db_path: Path, tmp_path: Path) -> None:
    master = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(master), "--kind", "master", "--apply").returncode == 0
    batch = _write_csv(
        tmp_path / "synthetic-alias-batch.csv",
        ALIAS_HEADER,
        [
            ["syn-a-1", "SYN-A100", "syn-m-1"],
            ["syn-a-2", "SYN-A-100", "syn-m-2"],
        ],
    )
    result = _run(db_path, "--file", str(batch), "--kind", "alias", "--apply")
    assert result.returncode != 0
    assert "duplicate_key" in result.stdout
    assert _rows(db_path, ModelAlias) == []


def test_v5_allow_update_writes_audit_columns(db_path: Path, tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(csv_path), "--kind", "master", "--apply").returncode == 0

    changed = [list(row) for row in MASTER_ROWS]
    changed[0][2] = "SYNTHETIC renamed A100"
    changed_path = _write_csv(tmp_path / "synthetic-master-changed.csv", MASTER_HEADER, changed)
    result = _run(
        db_path,
        "--file",
        str(changed_path),
        "--kind",
        "master",
        "--apply",
        "--allow-update",
        "--source",
        "synthetic-csv-v2",
        "--actor",
        "synthetic-maintainer",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "updated=1" in result.stdout
    stored = {row.id: row for row in _rows(db_path, ModelMaster)}  # type: ignore[attr-defined]
    assert stored["syn-m-1"].name == "SYNTHETIC renamed A100"
    assert stored["syn-m-1"].source == "synthetic-csv-v2"
    assert stored["syn-m-1"].created_by == "synthetic-maintainer"
    assert stored["syn-m-1"].created_at is not None
    assert stored["syn-m-1"].updated_at >= stored["syn-m-1"].created_at


def test_v5_one_bad_row_rolls_the_whole_batch_back(db_path: Path, tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "synthetic-master.csv", MASTER_HEADER, MASTER_ROWS)
    assert _run(db_path, "--file", str(csv_path), "--kind", "master", "--apply").returncode == 0

    mixed = [
        [
            "syn-m-1",
            "SYNTHETIC-A100",
            "SYNTHETIC renamed A100",
            "cell",
            "enabled",
            "2024-01-01",
            "",
        ],
        [
            "syn-m-2",
            "SYNTHETIC-B200",
            "SYNTHETIC renamed B200",
            "cell",
            "enabled",
            "not-a-date",
            "",
        ],
    ]
    mixed_path = _write_csv(tmp_path / "synthetic-master-mixed.csv", MASTER_HEADER, mixed)
    result = _run(
        db_path, "--file", str(mixed_path), "--kind", "master", "--apply", "--allow-update"
    )
    assert result.returncode != 0
    assert "bad_value" in result.stdout
    stored = {row.id: row.name for row in _rows(db_path, ModelMaster)}  # type: ignore[attr-defined]
    # Row 1 was valid, but the batch failed: no half-written state.
    assert stored == {"syn-m-1": "SYNTHETIC model A100", "syn-m-2": "SYNTHETIC model B200"}


def test_overlapping_effective_ranges_are_rejected(db_path: Path, tmp_path: Path) -> None:
    overlapping = [
        [
            "syn-m-1",
            "SYNTHETIC-A100",
            "SYNTHETIC model A100",
            "cell",
            "enabled",
            "2024-01-01",
            "2024-12-31",
        ],
        [
            "syn-m-2",
            "SYNTHETIC-A100",
            "SYNTHETIC model A100 v2",
            "cell",
            "enabled",
            "2024-06-01",
            "",
        ],
    ]
    path = _write_csv(tmp_path / "synthetic-overlap.csv", MASTER_HEADER, overlapping)
    result = _run(db_path, "--file", str(path), "--kind", "master", "--apply")
    assert result.returncode != 0
    assert "overlapping_range" in result.stdout
    assert _rows(db_path, ModelMaster) == []
