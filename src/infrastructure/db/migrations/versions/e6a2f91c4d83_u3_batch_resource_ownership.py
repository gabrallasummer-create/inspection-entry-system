"""Scope ingestion uniqueness to authenticated batch owners.

Revision ID: e6a2f91c4d83
Revises: b5e1c9a4d7f2
Legacy rows remain unowned; no data is assigned, deleted or rehashed.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e6a2f91c4d83"
down_revision: str | Sequence[str] | None = "b5e1c9a4d7f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    with op.batch_alter_table("scan_batch", recreate=recreate_mode) as batch:
        batch.add_column(sa.Column("owner_user_id", sa.String(256), nullable=True))
        batch.drop_constraint("uq_scan_batch_ingest_identity", type_="unique")
        batch.create_unique_constraint(
            "uq_scan_batch_owner_ingest_identity", ["owner_user_id", "ingest_identity"]
        )
    op.create_index(
        "uq_scan_batch_unowned_ingest_identity",
        "scan_batch",
        ["ingest_identity"],
        unique=True,
        sqlite_where=sa.text("owner_user_id IS NULL"),
        postgresql_where=sa.text("owner_user_id IS NULL"),
    )


def downgrade() -> None:
    # Detect conflict BEFORE any DDL. Never pick a winner or rewrite source identities.
    conflict = (
        op.get_bind()
        .execute(
            sa.text("SELECT 1 FROM scan_batch GROUP BY ingest_identity HAVING COUNT(*) > 1 LIMIT 1")
        )
        .first()
    )
    if conflict is not None:
        raise RuntimeError("U3_DOWNGRADE_CONFLICT: old global uniqueness cannot preserve all rows")
    op.drop_index("uq_scan_batch_unowned_ingest_identity", table_name="scan_batch")
    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    with op.batch_alter_table("scan_batch", recreate=recreate_mode) as batch:
        batch.drop_constraint("uq_scan_batch_owner_ingest_identity", type_="unique")
        batch.create_unique_constraint("uq_scan_batch_ingest_identity", ["ingest_identity"])
        batch.drop_column("owner_user_id")
