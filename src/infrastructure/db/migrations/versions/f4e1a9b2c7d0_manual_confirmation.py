"""Preserve explicit manual confirmation and its historical snapshot.

Revision ID: f4e1a9b2c7d0
Revises: e3c7a9f21462
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4e1a9b2c7d0"
down_revision: str | Sequence[str] | None = "e3c7a9f21462"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "manual_review_confirmation",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("draft_id", sa.String(64), sa.ForeignKey("manual_scan_draft.id"), nullable=False),
        sa.Column("owner_user_id", sa.String(256), nullable=False),
        sa.Column("operation_key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("candidate_digest", sa.String(64), nullable=False),
        sa.Column("candidate_request", sa.Text(), nullable=False),
        sa.Column("candidate_snapshot", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("edited_by_human", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "owner_user_id", "operation_key", name="uq_manual_confirmation_owner_key"
        ),
    )
    op.create_index(
        "ix_manual_review_confirmation_draft_id", "manual_review_confirmation", ["draft_id"]
    )


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM manual_review_confirmation LIMIT 1")).first():
        raise RuntimeError("MANUAL_CONFIRMATION_DOWNGRADE_HAS_EVIDENCE")
    op.drop_index("ix_manual_review_confirmation_draft_id", table_name="manual_review_confirmation")
    op.drop_table("manual_review_confirmation")
