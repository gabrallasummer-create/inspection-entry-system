"""m4 a2 judgment access

Create the four M4-a2 persistence tables (scope §10):

* ``spec_version``  — one published standard version;
* ``spec_item``     — one standard item, criterion stored as canonical JSON text;
* ``judgment_record`` — record-level verdict, carrying the two columns
  (``quality_status`` / ``workflow_status``);
* ``judgment_item``   — one row per ``Judgment``, with the audit columns.

Two constraints are load-bearing and are asserted by contract tests:

* ``uq_judgment_record_identity`` (``batch_id``, ``record_key``, ``spec_version``,
  ``policy_version``) is the idempotency key (§15.3): re-running with the same parameters
  conflicts and the existing row is reused, changing a version writes a new row beside it;
* every Decimal column is ``Text`` — never ``Float`` — including ``judgment_item.measured``.

``spec_item.spec_version`` is a logical foreign key to ``spec_version.spec_version`` and is
intentionally not a physical FK, so retired versions keep their items.

Revision ID: 9d3e5c7b1f80
Revises: 052bb3106e4d
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9d3e5c7b1f80"
down_revision: str | Sequence[str] | None = "052bb3106e4d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "spec_version",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("spec_version", sa.String(length=64), nullable=False),
        sa.Column("model_id", sa.String(length=64), nullable=False),
        sa.Column("version_no", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("published_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("spec_version", name="uq_spec_version_business_key"),
    )
    op.create_index("ix_spec_version_model", "spec_version", ["model_id"])
    op.create_table(
        "spec_item",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("spec_item_id", sa.String(length=64), nullable=False),
        # Logical foreign key to spec_version.spec_version; no physical FK by design.
        sa.Column("spec_version", sa.String(length=64), nullable=False),
        sa.Column("standard_kind", sa.String(length=16), nullable=False),
        sa.Column("item_code", sa.String(length=128), nullable=False),
        sa.Column("item_name", sa.String(length=255), nullable=False),
        sa.Column("unit", sa.String(length=32), nullable=True),
        sa.Column("is_ctq", sa.Boolean(), nullable=False),
        sa.Column("compare_target", sa.String(length=16), nullable=False),
        sa.Column("criterion_type", sa.String(length=32), nullable=False),
        sa.Column("criterion_payload", sa.Text(), nullable=False),
        sa.Column("criterion_digest", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "spec_version", "item_code", "standard_kind", name="uq_spec_item_version_code"
        ),
    )
    op.create_table(
        "judgment_record",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("record_key", sa.String(length=128), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("spec_version", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("quality_status", sa.String(length=16), nullable=False),
        sa.Column("workflow_status", sa.String(length=16), nullable=False),
        sa.Column("duplicate", sa.Boolean(), nullable=False),
        sa.Column("ctq_veto", sa.Boolean(), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["scan_batch.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "batch_id",
            "record_key",
            "spec_version",
            "policy_version",
            name="uq_judgment_record_identity",
        ),
    )
    op.create_index("ix_judgment_record_batch", "judgment_record", ["batch_id"])
    op.create_table(
        "judgment_item",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("record_id", sa.String(length=64), nullable=False),
        sa.Column("spec_item_id", sa.String(length=64), nullable=False),
        sa.Column("spec_version", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("standard_kind", sa.String(length=16), nullable=False),
        sa.Column("compare_target", sa.String(length=16), nullable=False),
        sa.Column("judgment_type", sa.String(length=32), nullable=False),
        sa.Column("is_ctq", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        # Decimal as decimal text — never Float (§9.2).
        sa.Column("measured", sa.Text(), nullable=True),
        sa.Column("measured_low", sa.Text(), nullable=True),
        sa.Column("measured_high", sa.Text(), nullable=True),
        sa.Column("measured_low_closed", sa.Boolean(), nullable=False),
        sa.Column("measured_high_closed", sa.Boolean(), nullable=False),
        sa.Column("allowed_low", sa.Text(), nullable=True),
        sa.Column("allowed_high", sa.Text(), nullable=True),
        sa.Column("allowed_low_closed", sa.Boolean(), nullable=False),
        sa.Column("allowed_high_closed", sa.Boolean(), nullable=False),
        sa.Column("nominal", sa.Text(), nullable=True),
        sa.Column("deviation", sa.Text(), nullable=True),
        sa.Column("usl", sa.Text(), nullable=True),
        sa.Column("lsl", sa.Text(), nullable=True),
        sa.Column("exception_type", sa.String(length=32), nullable=True),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["record_id"], ["judgment_record.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_judgment_item_record", "judgment_item", ["record_id"])


def downgrade() -> None:
    op.drop_index("ix_judgment_item_record", table_name="judgment_item")
    op.drop_table("judgment_item")
    op.drop_index("ix_judgment_record_batch", table_name="judgment_record")
    op.drop_table("judgment_record")
    op.drop_table("spec_item")
    op.drop_index("ix_spec_version_model", table_name="spec_version")
    op.drop_table("spec_version")
