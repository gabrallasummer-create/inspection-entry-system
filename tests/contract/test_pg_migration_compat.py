"""Contract checks preventing SQLite-only migration patterns from breaking PostgreSQL."""

from __future__ import annotations

import ast
from pathlib import Path

from sqlalchemy.dialects import postgresql, sqlite

from src.infrastructure.db.extraction_tables import ScanBatch

MIGRATIONS_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "infrastructure"
    / "db"
    / "migrations"
    / "versions"
)


def _find_unconditional_recreate_always(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    offenders: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_batch_alter = (isinstance(func, ast.Attribute) and func.attr == "batch_alter_table") or (
            isinstance(func, ast.Name) and func.id == "batch_alter_table"
        )
        if not is_batch_alter:
            continue
        for kw in node.keywords:
            if (
                kw.arg == "recreate"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == "always"
            ):
                offenders.append(node.lineno)
    return offenders


def test_no_migration_uses_unconditional_recreate_always() -> None:
    migration_files = sorted(MIGRATIONS_DIR.glob("*.py"))
    assert migration_files, "expected Alembic migration files"
    offenders: dict[str, list[int]] = {}
    for path in migration_files:
        lines = _find_unconditional_recreate_always(path)
        if lines:
            offenders[path.name] = lines
    assert offenders == {}, (
        "Use dialect-aware recreate ('always' for sqlite, 'auto' otherwise) "
        f"instead of unconditional recreate='always': {offenders}"
    )


def test_scan_batch_unowned_partial_unique_index_declares_sqlite_and_pg_where() -> None:
    matches = [
        idx
        for idx in ScanBatch.__table__.indexes
        if idx.name == "uq_scan_batch_unowned_ingest_identity"
    ]
    assert len(matches) == 1
    index = matches[0]
    assert index.unique is True

    sqlite_where = index.dialect_options["sqlite"]["where"]
    pg_where = index.dialect_options["postgresql"]["where"]
    assert sqlite_where is not None
    assert pg_where is not None
    assert str(sqlite_where.compile(dialect=sqlite.dialect())) == "owner_user_id IS NULL"
    assert str(pg_where.compile(dialect=postgresql.dialect())) == "owner_user_id IS NULL"
