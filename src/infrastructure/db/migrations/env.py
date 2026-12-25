"""Migration bootstrap, without creating any business tables in M1."""

from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import make_url

from config.settings import load_settings
from src.infrastructure.db import (
    audit_tables,  # noqa: F401 (registers unified audit facts)
    extraction_tables,  # noqa: F401  (M3-b1 Tooling Major fix)
    judgment_tables,  # noqa: F401  (registers M4-a2 tables for autogenerate)
    manual_scan_tables,  # noqa: F401 (registers isolated manual drafts)
    model_tables,  # noqa: F401  (registers M2 tables for autogenerate)
    review_tables,  # noqa: F401  (registers M6 human review and audit facts)
    wps_sync_registration,  # noqa: F401  (registers the M5-a sync table for autogenerate)
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.wps_sync_registration import WpsConfirmationBase, WpsSyncBase

url = make_url(load_settings().db_url.get_secret_value())
# Three metadata objects, not one: `WpsSyncBase` (M5-a §11.6) and `WpsConfirmationBase`
# (M5-c §11.6 same shape) are each deliberately independent of `Base`, so their tables never
# appear in `Base.metadata`. Listing all three is what lets autogenerate see those tables as
# "wanted" instead of proposing to drop them. The single assignment below is itself a guard
# (`tests/unit/test_wps_db_isolation.py` G6): a second assignment would silently replace the
# first, and the dropped metadata would turn back into a `remove_table`.
target_metadata = [Base.metadata, WpsSyncBase.metadata, WpsConfirmationBase.metadata]

# Both table modules must be imported before ``target_metadata`` is used. Autogenerate
# compares ``target_metadata`` against the live database, so anything missing from it is
# reported as "in the database but not in the model" — i.e. as a DROP. With only
# ``model_tables`` imported (the pre-fix state) a migrated database was compared against
# metadata holding four M2 tables, and autogenerate proposed dropping scan_batch,
# scan_document, scan_page and extracted_field. Measured with ``alembic check``:
# before the fix it emitted ``('remove_table', Table('scan_batch', ...))``; after it,
# "No new upgrade operations detected". ``upgrade``/``downgrade``/``stamp`` never read
# ``target_metadata``, which is why the defect stayed invisible to the normal chain.

if context.is_offline_mode():
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    if url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:"):
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
