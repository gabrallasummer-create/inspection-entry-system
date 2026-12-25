"""Add isolated operator-entered fields, preserving audit history.

Revision ID: e3c7a9f21462
Revises: d2b8c9e44110
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3c7a9f21462"
down_revision: str | Sequence[str] | None = "d2b8c9e44110"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "manual_scan_field",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("draft_id", sa.String(64), sa.ForeignKey("manual_scan_draft.id"), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("value", sa.Text(), nullable=True),
        sa.Column("unit", sa.String(32), nullable=True),
        sa.Column("x", sa.Float(), nullable=False),
        sa.Column("y", sa.Float(), nullable=False),
        sa.Column("width", sa.Float(), nullable=False),
        sa.Column("height", sa.Float(), nullable=False),
    )
    op.create_index("ix_manual_scan_field_draft_id", "manual_scan_field", ["draft_id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM manual_scan_field LIMIT 1")).first():
        raise RuntimeError("MANUAL_FIELD_DOWNGRADE_HAS_EVIDENCE")
    # A missing field row must not permit destructive rollback of its audit.
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM manual_scan_audit WHERE revision > 0 LIMIT 1"))
        .first()
    ):
        raise RuntimeError("MANUAL_FIELD_DOWNGRADE_HAS_EVIDENCE")
    op.drop_index("ix_manual_scan_field_draft_id", table_name="manual_scan_field")
    op.drop_table("manual_scan_field")
