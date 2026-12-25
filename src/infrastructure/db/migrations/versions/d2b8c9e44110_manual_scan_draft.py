"""Add isolated manual image drafts and their audit.

Revision ID: d2b8c9e44110
Revises: c37b9a2e610f
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2b8c9e44110"
down_revision: str | Sequence[str] | None = "c37b9a2e610f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "manual_scan_draft",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("owner_user_id", sa.String(256), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("original_png", sa.LargeBinary(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("owner_user_id", "idempotency_key", name="uq_manual_scan_owner_key"),
    )
    op.create_table(
        "manual_scan_audit",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("draft_id", sa.String(64), sa.ForeignKey("manual_scan_draft.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("before", sa.Text(), nullable=False),
        sa.Column("after", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("edited_by_human", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("draft_id", "revision", name="uq_manual_scan_audit_revision"),
    )


def downgrade() -> None:
    conn = op.get_bind()
    if (
        conn.execute(sa.text("SELECT 1 FROM manual_scan_draft LIMIT 1")).first()
        or conn.execute(sa.text("SELECT 1 FROM manual_scan_audit LIMIT 1")).first()
    ):
        raise RuntimeError("MANUAL_SCAN_DOWNGRADE_HAS_EVIDENCE")
    op.drop_table("manual_scan_audit")
    op.drop_table("manual_scan_draft")
