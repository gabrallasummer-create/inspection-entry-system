"""Add append-only application audit facts.

Revision ID: 08ac14e6b2d9
Revises: f4e1a9b2c7d0
"""

import sqlalchemy as sa
from alembic import op

revision = "08ac14e6b2d9"
down_revision = "f4e1a9b2c7d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("company_id", sa.String(256), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("owner_user_id", sa.String(256)),
        sa.Column("batch_id", sa.String(64)),
        sa.Column("resource_type", sa.String(32), nullable=False),
        sa.Column("resource_id", sa.String(256), nullable=False),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('login', 'model_confirm', 'field_edit', 'judgment_recalc', "
            "'wps_writeback', 'alert_push')",
            name="ck_audit_log_event_type",
        ),
    )
    op.create_index(
        "ix_audit_log_scope_time", "audit_log", ["company_id", "owner_user_id", "created_at", "id"]
    )
    dialect = op.get_context().dialect.name
    if dialect == "sqlite":
        for action in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER audit_log_no_{action.lower()} BEFORE {action} ON audit_log "
                "BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END"
            )
        # REPLACE can delete the conflicting row without firing DELETE triggers.
        op.execute(
            "CREATE TRIGGER audit_log_no_replace BEFORE INSERT ON audit_log "
            "WHEN EXISTS (SELECT 1 FROM audit_log WHERE id = NEW.id) "
            "BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END"
        )
    elif dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION audit_log_refuse_mutation() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN RAISE EXCEPTION 'audit_log is append-only'; END; $$"
        )
        op.execute(
            "CREATE TRIGGER audit_log_no_mutation BEFORE UPDATE OR DELETE OR TRUNCATE "
            "ON audit_log FOR EACH STATEMENT EXECUTE FUNCTION audit_log_refuse_mutation()"
        )
    else:
        raise RuntimeError("unsupported audit_log database")


def downgrade() -> None:
    op.drop_table("audit_log")
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION audit_log_refuse_mutation()")
