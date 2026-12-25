"""m4 a2 judgment run audit

首轮返修的两条缺口，各落在这一段迁移里：

1. **阻断不留痕**（复核方判「不通过」的第一条理由）：阻断只在 HTTP 层返回错误码，
   库里什么都不写 ⇒ 「当时喂进去的是什么、按哪份策略跑的、为什么没出结论」事后
   无从复查。新增的 ``judgment_run`` 让**每一次**运行 —— 成功**和**阻断 —— 都留一枚
   独立行：``status`` / ``blocked_code`` / ``blocked_detail`` / ``input_digest`` /
   ``record_count``，外加一个**明确的当前运行指针** ``is_current``（同批次只允许一条
   为 True —— 复核方要求「当前结果必须有明确指向，不能通过任意排序选一条」）。
2. **幂等键不含输入**：``uq_judgment_record_identity`` 原来是四列，改了读数重跑仍然
   命中同一个键 ⇒ 服务端会「复用」一个其实已经过期的结论。给它加第五列
   ``input_digest``。

SQLite 上改唯一约束**没有** ``ALTER TABLE DROP CONSTRAINT``：``drop_constraint`` 会直接
失败。所以 ``judgment_record`` 的两处改动走 ``batch_alter_table`` 重建表（照
``052bb3106e4d`` 那一枚迁移的先例）。新增列先带 ``server_default=""`` 建出来（否则
NOT NULL 列在已存在的表上建不出来），紧接着 ``alter_column`` 把默认值摘掉 —— 库里留
着默认值会与 ORM 声明不一致，``alembic check`` 会把它报成 drift。

``downgrade()`` 反向清干净：删索引 → 删表 → 把唯一键与 ``input_digest`` 列退回去。

Revision ID: f3c9a1d7b84e
Revises: 9d3e5c7b1f80
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3c9a1d7b84e"
down_revision: str | Sequence[str] | None = "9d3e5c7b1f80"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "judgment_run",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        # NULL is legal: a block that happens before version selection has no version.
        sa.Column("spec_version", sa.String(length=64), nullable=True),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("input_digest", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("blocked_code", sa.String(length=64), nullable=True),
        sa.Column("blocked_detail", sa.Text(), nullable=True),
        sa.Column("record_count", sa.Integer(), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        # naive UTC, written by the application layer — deliberately no server_default.
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["scan_batch.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_judgment_run_batch_current", "judgment_run", ["batch_id", "is_current"])
    op.create_index("ix_judgment_run_batch_finished", "judgment_run", ["batch_id", "finished_at"])

    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    with op.batch_alter_table("judgment_record", recreate=recreate_mode) as batch_op:
        batch_op.add_column(
            sa.Column("input_digest", sa.String(length=64), nullable=False, server_default="")
        )
        # Drop the default again: it was only needed to create a NOT NULL column on a
        # table that already has rows. Leaving it behind makes `alembic check` report a
        # server-default diff against the ORM declaration.
        batch_op.alter_column("input_digest", server_default=None)
        batch_op.drop_constraint("uq_judgment_record_identity", type_="unique")
        batch_op.create_unique_constraint(
            "uq_judgment_record_identity",
            ["batch_id", "record_key", "spec_version", "policy_version", "input_digest"],
        )
        batch_op.create_index("ix_judgment_record_run", ["run_id"])


def downgrade() -> None:
    recreate_mode = "always" if op.get_context().dialect.name == "sqlite" else "auto"
    with op.batch_alter_table("judgment_record", recreate=recreate_mode) as batch_op:
        batch_op.drop_index("ix_judgment_record_run")
        batch_op.drop_constraint("uq_judgment_record_identity", type_="unique")
        batch_op.create_unique_constraint(
            "uq_judgment_record_identity",
            ["batch_id", "record_key", "spec_version", "policy_version"],
        )
        batch_op.drop_column("input_digest")

    op.drop_index("ix_judgment_run_batch_finished", table_name="judgment_run")
    op.drop_index("ix_judgment_run_batch_current", table_name="judgment_run")
    op.drop_table("judgment_run")
