"""m5 c wps confirmation record

Revision ID: b5e1c9a4d7f2
Revises: c4d0d8b4cfd2

**只**新增 `wps_confirmation_record` 一张表（含两个命名索引与五个命名 CHECK）。
`upgrade` 不回写任何旧表；`downgrade` **只**撤本表。撤销路径的往返验证只在临时 SQLite
副本里执行（合同第 3 节第 1 条），本单元不声称已在生产方言上演练。

列定义与 `src/adapters/wps/confirmation_record.py` 的 ORM 逐列同口径 —— 这两处必须一致，
否则 `alembic check` 会报 drift；`tests/contract/test_migrations_autogenerate.py` 正是钉
这一条的常驻守卫。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5e1c9a4d7f2"
down_revision: str | Sequence[str] | None = "c4d0d8b4cfd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "wps_confirmation_record",
        sa.Column("record_id", sa.String(length=64), nullable=False),
        sa.Column("event_kind", sa.String(length=8), nullable=False),
        sa.Column("confirmation_kind", sa.String(length=32), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("principal_id", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("file_ref", sa.String(length=128), nullable=False),
        sa.Column("sheet_id", sa.String(length=64), nullable=False),
        sa.Column("judgment_run_id", sa.String(length=64), nullable=False),
        sa.Column("input_digest", sa.String(length=64), nullable=False),
        sa.Column("record_key", sa.String(length=128), nullable=False),
        sa.Column("op_kind", sa.String(length=32), nullable=False),
        sa.Column(
            "operation_discriminator",
            sa.String(length=64),
            nullable=False,
        ),
        sa.Column("mapping_version", sa.String(length=64), nullable=False),
        sa.Column("payload_digest", sa.String(length=64), nullable=False),
        sa.Column("subject_digest", sa.String(length=64), nullable=False),
        sa.Column("scope_json", sa.Text(), nullable=False),
        sa.Column("confirmation_policy_version", sa.String(length=64), nullable=False),
        sa.Column("risk_reasons_json", sa.Text(), nullable=True),
        sa.Column("risk_reasons_digest", sa.String(length=64), nullable=True),
        sa.Column("candidate_key_digest", sa.String(length=64), nullable=True),
        sa.Column("candidate_batch_value", sa.Text(), nullable=True),
        sa.Column("candidate_package_value", sa.Text(), nullable=True),
        sa.Column("candidate_column_config", sa.String(length=128), nullable=True),
        sa.Column("candidate_policy_version", sa.String(length=64), nullable=True),
        sa.Column("actor_id", sa.String(length=64), nullable=False),
        sa.Column("actor_source", sa.String(length=32), nullable=False),
        sa.Column("authenticated_at", sa.DateTime(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revokes_record_id", sa.String(length=64), nullable=True),
        sa.Column("record_digest", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "event_kind IN ('confirm', 'revoke')",
            name="ck_wps_confirmation_event_kind",
        ),
        sa.CheckConstraint(
            "confirmation_kind IN ('model_risk', 'duplicate_candidate')",
            name="ck_wps_confirmation_domain",
        ),
        sa.CheckConstraint(
            "(event_kind = 'confirm' AND revokes_record_id IS NULL)"
            " OR (event_kind = 'revoke' AND revokes_record_id IS NOT NULL)",
            name="ck_wps_confirmation_revoke_link",
        ),
        sa.CheckConstraint(
            "(confirmation_kind = 'model_risk' AND risk_reasons_json IS NOT NULL"
            " AND risk_reasons_digest IS NOT NULL AND candidate_key_digest IS NULL"
            " AND candidate_batch_value IS NULL AND candidate_package_value IS NULL"
            " AND candidate_column_config IS NULL AND candidate_policy_version IS NULL)"
            " OR (confirmation_kind = 'duplicate_candidate'"
            " AND candidate_key_digest IS NOT NULL AND candidate_batch_value IS NOT NULL"
            " AND candidate_package_value IS NOT NULL"
            " AND candidate_column_config IS NOT NULL"
            " AND candidate_policy_version IS NOT NULL"
            " AND risk_reasons_json IS NULL AND risk_reasons_digest IS NULL)",
            name="ck_wps_confirmation_domain_shape",
        ),
        sa.CheckConstraint(
            "(candidate_batch_value IS NULL AND candidate_package_value IS NULL"
            " AND candidate_column_config IS NULL AND candidate_policy_version IS NULL)"
            " OR (candidate_batch_value IS NOT NULL AND candidate_package_value IS NOT NULL"
            " AND candidate_column_config IS NOT NULL"
            " AND candidate_policy_version IS NOT NULL)",
            name="ck_wps_confirmation_candidate_all_or_none",
        ),
        sa.PrimaryKeyConstraint("record_id"),
    )
    op.create_index(
        "ix_wps_confirmation_subject_lookup",
        "wps_confirmation_record",
        ["subject_digest", "event_kind", "confirmation_kind", "recorded_at"],
    )
    op.create_index(
        "ix_wps_confirmation_revokes",
        "wps_confirmation_record",
        ["revokes_record_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_wps_confirmation_revokes", table_name="wps_confirmation_record")
    op.drop_index("ix_wps_confirmation_subject_lookup", table_name="wps_confirmation_record")
    op.drop_table("wps_confirmation_record")
