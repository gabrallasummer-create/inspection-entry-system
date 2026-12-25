"""m3 extraction tables

Revision ID: b7c2f1a9d3e4
Revises: e41da4aaa1e2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7c2f1a9d3e4"
down_revision: str | Sequence[str] | None = "e41da4aaa1e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DIGEST_PROTOCOL = "page-bundle-v1"


def upgrade() -> None:
    op.create_table(
        "scan_batch",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("uploaded_by", sa.String(length=64), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("file_digest", sa.String(length=64), nullable=False),
        sa.Column(
            "digest_protocol", sa.String(length=32), nullable=False, server_default=DIGEST_PROTOCOL
        ),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("failed_stage", sa.String(length=32), nullable=True),
        sa.Column("failure_reason", sa.String(length=512), nullable=True),
        sa.Column("detection_date", sa.Date(), nullable=True),
        sa.Column("detection_date_source", sa.String(length=32), nullable=True),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("attempt_token", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("file_digest", name="uq_scan_batch_digest"),
    )
    op.create_table(
        "scan_document",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("batch_id", sa.String(length=64), nullable=False),
        sa.Column("slot_no", sa.Integer(), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("storage_prefix", sa.String(length=512), nullable=False),
        sa.Column("mime", sa.String(length=64), nullable=False),
        sa.Column("extension", sa.String(length=16), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["scan_batch.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("batch_id", "slot_no", name="uq_scan_document"),
    )
    op.create_table(
        "scan_page",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("page_no", sa.Integer(), nullable=False),
        sa.Column("orig_path", sa.String(length=512), nullable=False),
        sa.Column("page_digest", sa.String(length=64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("derived_path", sa.String(length=512), nullable=True),
        sa.Column("derived_digest", sa.String(length=64), nullable=True),
        sa.Column("params_digest", sa.String(length=64), nullable=True),
        sa.Column("dpi", sa.Integer(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("layout_type", sa.String(length=16), nullable=False),
        sa.Column("preprocess_params", sa.Text(), nullable=True),
        sa.Column("transform_ref", sa.String(length=64), nullable=False),
        sa.Column("page_group_ref", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["scan_document.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "page_no", name="uq_scan_page"),
    )
    op.create_table(
        "extracted_field",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("page_id", sa.String(length=64), nullable=False),
        sa.Column("field_name", sa.String(length=128), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=False),
        sa.Column("normalized_value", sa.Text(), nullable=True),
        sa.Column("unit", sa.String(length=32), nullable=True),
        sa.Column("value_qualifier", sa.String(length=8), nullable=False),
        sa.Column("value_uncertainty", sa.Text(), nullable=True),
        sa.Column("uncertainty_invalid", sa.Boolean(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("bbox_x", sa.Float(), nullable=True),
        sa.Column("bbox_y", sa.Float(), nullable=True),
        sa.Column("bbox_width", sa.Float(), nullable=True),
        sa.Column("bbox_height", sa.Float(), nullable=True),
        sa.Column("bbox_clipped", sa.Boolean(), nullable=False),
        sa.Column("provider_bbox_raw_x", sa.Float(), nullable=True),
        sa.Column("provider_bbox_raw_y", sa.Float(), nullable=True),
        sa.Column("provider_bbox_raw_width", sa.Float(), nullable=True),
        sa.Column("provider_bbox_raw_height", sa.Float(), nullable=True),
        sa.Column("provider_bbox_space", sa.String(length=8), nullable=False),
        sa.Column("transform_ref", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("provider_version", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("group_key", sa.String(length=64), nullable=True),
        sa.Column("record_no", sa.Integer(), nullable=True),
        sa.Column("row_no", sa.Integer(), nullable=True),
        sa.Column("col_no", sa.Integer(), nullable=True),
        sa.Column("needs_review", sa.Boolean(), nullable=False),
        sa.Column("review_reasons", sa.Text(), nullable=False),
        sa.Column("anomalies", sa.Text(), nullable=False),
        sa.Column("suggestions", sa.Text(), nullable=False),
        sa.Column("model_bound_id", sa.String(length=64), nullable=True),
        sa.Column("model_state", sa.String(length=32), nullable=True),
        sa.Column("model_binding_basis", sa.String(length=32), nullable=True),
        sa.Column("model_template_applied", sa.Boolean(), nullable=False),
        sa.Column("model_evidence", sa.Text(), nullable=True),
        sa.Column("model_guard", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["page_id"], ["scan_page.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_extracted_field_page", "extracted_field", ["page_id"])
    op.create_index(
        "ix_extracted_field_record", "extracted_field", ["page_id", "group_key", "record_no"]
    )


def downgrade() -> None:
    op.drop_index("ix_extracted_field_record", table_name="extracted_field")
    op.drop_index("ix_extracted_field_page", table_name="extracted_field")
    op.drop_table("extracted_field")
    op.drop_table("scan_page")
    op.drop_table("scan_document")
    op.drop_table("scan_batch")
