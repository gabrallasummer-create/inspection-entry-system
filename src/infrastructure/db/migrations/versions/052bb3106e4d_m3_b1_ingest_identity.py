"""m3 b1 ingest identity

Move the ingestion uniqueness key off ``scan_batch.file_digest`` onto a dedicated
``ingest_identity`` column, so that two different PDFs that happen to render into the
same page bundle are no longer classified as the same upload (scope 5.13).

Identity is mode-prefixed so a single NOT NULL column covers both input modes:

* image bundle : ``sha256("img\\x1f" + file_digest)``
* PDF render   : ``sha256("pdf\\x1f" + source_digest + "\\x1f" + render_params_digest)``

``file_digest`` keeps its meaning (page-bundle-v1 bundle digest) and stays the retry
consistency key; it is simply no longer the uniqueness key.

The upgrade order is fixed by scope 5.13 and must not be reordered: the pre-existing
``uq_scan_batch_digest`` is dropped **last**, so a database-level uniqueness guard exists
at every point during the migration.

Revision ID: 052bb3106e4d
Revises: b7c2f1a9d3e4
"""

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "052bb3106e4d"
down_revision: str | Sequence[str] | None = "b7c2f1a9d3e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

IMAGE_PREFIX = b"img\x1f"
PDF_PREFIX = b"pdf\x1f"

TABLE = "scan_batch"
OLD_UNIQUE = "uq_scan_batch_digest"
NEW_UNIQUE = "uq_scan_batch_ingest_identity"

# Kept for callers that must be able to reproduce a PDF identity without importing the
# application layer; the PDF-side identity is written by the render pipeline.
PDF_PREFIX_BYTES = PDF_PREFIX


def _image_identity(file_digest: str) -> str:
    """``ingest_identity`` for an image-mode batch; equal digests must stay equal."""
    return hashlib.sha256(IMAGE_PREFIX + file_digest.encode("ascii")).hexdigest()


def _scalar(bind: sa.engine.Connection, sql: str) -> int:
    value = bind.execute(sa.text(sql)).scalar()
    return int(value or 0)


def upgrade() -> None:
    # 1. Add the three columns, nullable for now: a NOT NULL add would fail on any table
    #    that already holds rows and has no server default.
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.add_column(sa.Column("ingest_identity", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("source_digest", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("render_params_digest", sa.String(length=64), nullable=True))

    # 2. uq_scan_batch_digest is deliberately still in place here (dropped in step 7).

    # 3. Backfill: every pre-existing batch is image-mode, so its identity is derived from
    #    the bundle digest it already carries.
    bind = op.get_bind()
    rows = bind.execute(sa.text(f"SELECT id, file_digest FROM {TABLE}")).fetchall()
    for row_id, file_digest in rows:
        bind.execute(
            sa.text(f"UPDATE {TABLE} SET ingest_identity = :identity WHERE id = :row_id"),
            {"identity": _image_identity(file_digest), "row_id": row_id},
        )

    # 4. Assert before constraining: no NULL may remain, and identities must be distinct
    #    (guaranteed by the old unique constraint, re-checked here rather than assumed).
    remaining_nulls = _scalar(bind, f"SELECT COUNT(*) FROM {TABLE} WHERE ingest_identity IS NULL")
    if remaining_nulls != 0:
        raise RuntimeError(
            f"m3-b1 ingest identity backfill left {remaining_nulls} NULL row(s); "
            "refusing to constrain the column"
        )
    total = _scalar(bind, f"SELECT COUNT(*) FROM {TABLE}")
    distinct = _scalar(bind, f"SELECT COUNT(DISTINCT ingest_identity) FROM {TABLE}")
    if total != distinct:
        raise RuntimeError(
            f"m3-b1 ingest identity is not unique ({total} rows, {distinct} distinct); "
            f"refusing to create {NEW_UNIQUE}"
        )

    # 5-7. Tighten the column, create the new guard, and only then drop the old one.
    #      batch_alter_table is required on SQLite (no ALTER COLUMN / DROP CONSTRAINT) and
    #      degrades to plain ALTER on dialects that support it.
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.alter_column("ingest_identity", nullable=False)
        batch_op.create_unique_constraint(NEW_UNIQUE, ["ingest_identity"])
        batch_op.drop_constraint(OLD_UNIQUE, type_="unique")


def downgrade() -> None:
    # D12: fail closed. Dropping the columns would silently discard the source/render
    # metadata of every PDF batch, which is exactly the provenance M3-b1 introduces.
    bind = op.get_bind()
    pdf_rows = _scalar(bind, f"SELECT COUNT(*) FROM {TABLE} WHERE source_digest IS NOT NULL")
    if pdf_rows != 0:
        raise RuntimeError(
            f"downgrade refused: {pdf_rows} batch row(s) carry PDF source/render metadata. "
            "Migrate, back up or delete those batches explicitly, then re-run downgrade."
        )
    # The old schema cannot represent two batches that share a bundle digest (that is
    # precisely what this migration enables). Without this check the table rebuild would
    # fail with a raw IntegrityError after the old unique constraint is restored, which
    # reports the symptom but not the cause.
    total = _scalar(bind, f"SELECT COUNT(*) FROM {TABLE}")
    distinct_bundles = _scalar(bind, f"SELECT COUNT(DISTINCT file_digest) FROM {TABLE}")
    if total != distinct_bundles:
        raise RuntimeError(
            f"downgrade refused: {total} batch row(s) share only {distinct_bundles} distinct "
            f"file_digest value(s); {OLD_UNIQUE} cannot be restored. Delete the extra "
            "batches explicitly, then re-run downgrade."
        )

    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.drop_constraint(NEW_UNIQUE, type_="unique")
        batch_op.create_unique_constraint(OLD_UNIQUE, ["file_digest"])
        batch_op.alter_column("ingest_identity", nullable=True)
        batch_op.drop_column("ingest_identity")
        batch_op.drop_column("source_digest")
        batch_op.drop_column("render_params_digest")
