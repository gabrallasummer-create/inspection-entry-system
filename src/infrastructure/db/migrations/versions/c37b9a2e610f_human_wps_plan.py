"""Add immutable operator WPS plans; existing review evidence stays unchanged.

Revision ID: c37b9a2e610f
Revises: a25e6b4c901d
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c37b9a2e610f"
down_revision: str | Sequence[str] | None = "a25e6b4c901d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "human_wps_plan",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("batch_id", sa.String(64), sa.ForeignKey("scan_batch.id"), nullable=False),
        sa.Column("review_digest", sa.String(64), nullable=False),
        sa.Column("plan_digest", sa.String(64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column(
            "previous_plan_id", sa.Integer(), sa.ForeignKey("human_wps_plan.id"), nullable=True
        ),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_human_wps_plan_batch_id", "human_wps_plan", ["batch_id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM human_wps_plan LIMIT 1")).first():
        raise RuntimeError("WPS_PLAN_DOWNGRADE_HAS_EVIDENCE")
    op.drop_index("ix_human_wps_plan_batch_id", table_name="human_wps_plan")
    op.drop_table("human_wps_plan")
