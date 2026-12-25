"""Add versioned human review and audit facts without changing existing rows.

Revision ID: a25e6b4c901d
Revises: e6a2f91c4d83
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a25e6b4c901d"
down_revision: str | Sequence[str] | None = "e6a2f91c4d83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "human_review",
        sa.Column("batch_id", sa.String(64), sa.ForeignKey("scan_batch.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("identity_payload", sa.Text(), nullable=False),
        sa.Column("confirmed_digest", sa.String(64), nullable=True),
        sa.Column("confirmed_by", sa.String(256), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "human_review_audit",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("batch_id", sa.String(64), sa.ForeignKey("scan_batch.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("before", sa.Text(), nullable=False),
        sa.Column("after", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("edited_by_human", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("batch_id", "revision", name="uq_review_audit_revision"),
    )
    op.create_table(
        "human_standard_draft",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("owner_user_id", sa.String(256), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    # Never silently discard human changes or audit evidence on a downgrade.
    for name in ("human_review_audit", "human_review", "human_standard_draft"):
        if op.get_bind().execute(sa.text(f"SELECT 1 FROM {name} LIMIT 1")).first():
            raise RuntimeError("M6_DOWNGRADE_HAS_REVIEW_EVIDENCE")
    op.drop_table("human_review_audit")
    op.drop_table("human_review")
    op.drop_table("human_standard_draft")
