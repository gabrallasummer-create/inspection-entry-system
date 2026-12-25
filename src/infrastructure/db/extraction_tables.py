"""M3-a2 extraction business tables.

Four tables only (``scan_batch`` / ``scan_document`` / ``scan_page`` /
``extracted_field``). Column style follows M2 (``String(64)`` uuid4 hex primary keys,
``created_at`` / ``updated_at``). History is preserved: rows are never physically
deleted at runtime; physical deletion happens only in a migration ``downgrade``.

Naming discipline (scope v3.1, D8):

* ``file_digest`` is **only** the ``page-bundle-v1`` bundle digest
  (``scan_batch.file_digest`` / ``scan_document.digest``); it is never a physical file
  digest;
* a physical file digest is ``content_digest`` in ``manifest.jsonl``; per role it is
  called ``page_digest`` (``orig``) or ``output_digest`` / ``derived_digest``
  (``derived``).

``attempt_token`` is the ownership-fencing token; ``trace_id`` is the stable batch
trace. The two must never be interchanged.
"""

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base

# The single, frozen content-digest protocol (scope §10.0 / D7).
DIGEST_PROTOCOL = "page-bundle-v1"

# scan_batch.status values (scope §11.5). No other value is written at runtime.
STATUS_UPLOADED = "uploaded"
STATUS_PREPROCESSING = "preprocessing"
STATUS_OCR = "ocr"
STATUS_REVIEWING = "reviewing"
STATUS_DONE = "done"
STATUS_FAILED = "failed"

# Non-terminal statuses a stale-processing recovery may close (scope §11.6.1).
NON_TERMINAL_STATUSES = (STATUS_UPLOADED, STATUS_PREPROCESSING, STATUS_OCR)
TERMINAL_STATUSES = (STATUS_REVIEWING, STATUS_DONE, STATUS_FAILED)

# Fixed ``failure_reason`` for a failed control-state write (scope §11.6.1).
FAILURE_RECORDING_FAILED = "failure_recording_failed"

# ``extracted_field.source`` — the field-location source, NOT an audit origin.
SOURCE_TABLE_CELL = "table_cell"
SOURCE_FORM_FIELD = "form_field"
SOURCE_HEADER = "header"
SOURCE_FOOTNOTE = "footnote"
SOURCE_UNKNOWN = "unknown"


class ScanBatch(Base):
    """Control table; committed in its own transaction, survives a later failure."""

    __tablename__ = "scan_batch"
    # M3-b1: ingestion uniqueness moved from ``file_digest`` to ``ingest_identity`` so that
    # two different PDFs rendering into the same page bundle are not the same upload.
    # ``file_digest`` keeps its meaning (page-bundle-v1 bundle digest) and remains the
    # retry-consistency key; it is simply no longer the uniqueness key.
    # A content identity remains unchanged; uniqueness is scoped to its owner.
    # NULL does not collide under a composite UNIQUE, so legacy rows need an
    # independent partial unique index as well.
    __table_args__ = (
        UniqueConstraint(
            "owner_user_id", "ingest_identity", name="uq_scan_batch_owner_ingest_identity"
        ),
        Index(
            "uq_scan_batch_unowned_ingest_identity",
            "ingest_identity",
            unique=True,
            sqlite_where=text("owner_user_id IS NULL"),
            postgresql_where=text("owner_user_id IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="upload")
    uploaded_by: Mapped[str] = mapped_column(String(64), nullable=False)
    # Opaque authenticated user ID; unknown legacy rows stay NULL, never auto-claimed.
    owner_user_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # ``file_name`` is display-only: it never builds a disk path and never enters the
    # content digest.
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # ``page-bundle-v1`` bundle digest (lowercase hex). NOT any physical file's digest,
    # and (since M3-b1) NOT the uniqueness key — see ``ingest_identity``.
    file_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # The content identity, now owner-scoped for uniqueness:
    # ``sha256("img\x1f" + file_digest)`` for an image
    # bundle, ``sha256("pdf\x1f" + source_digest + "\x1f" + render_params_digest)`` for a
    # rendered PDF. Mode-prefixed so one NOT NULL column covers both input modes.
    ingest_identity: Mapped[str] = mapped_column(String(64), nullable=False)
    # PDF provenance; both NULL for the image path, both set for the PDF path.
    source_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    render_params_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    digest_protocol: Mapped[str] = mapped_column(
        String(32), nullable=False, default=DIGEST_PROTOCOL
    )
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=STATUS_UPLOADED)
    # Batch-level processing attempt count, inclusive of the first run (first = 1).
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    failed_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    detection_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    detection_date_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Stable batch/business-chain trace, fixed at creation and never changed by
    # retry or recovery. It is NOT an HTTP request trace and never an ownership token.
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Ownership-fencing token. Written on create / retry claim / recover_stale. Only
    # used for the control-state CAS; never a trace and never a request id.
    attempt_token: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ScanDocument(Base):
    """One uploaded document (a single bundle == one document, slot 0)."""

    __tablename__ = "scan_document"
    __table_args__ = (UniqueConstraint("batch_id", "slot_no", name="uq_scan_document"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64), ForeignKey("scan_batch.id"), nullable=False)
    slot_no: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Directory prefix relative to the storage root: ``<batch_id>/doc-<slot_no>/``.
    # It is NOT a file and NOT the manifest; page paths live on ``scan_page``.
    storage_prefix: Mapped[str] = mapped_column(String(512), nullable=False)
    mime: Mapped[str] = mapped_column(String(64), nullable=False)
    extension: Mapped[str] = mapped_column(String(16), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Equals ``scan_batch.file_digest`` (the bundle digest), NOT a physical file digest.
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ScanPage(Base):
    """One page of a document; carries the authoritative physical file paths."""

    __tablename__ = "scan_page"
    __table_args__ = (UniqueConstraint("document_id", "page_no", name="uq_scan_page"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("scan_document.id"), nullable=False
    )
    page_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # Relative path of the read-only original, e.g. ``orig/page-1.png``.
    orig_path: Mapped[str] = mapped_column(String(512), nullable=False)
    # SHA-256 of the original page bytes == the ``orig`` manifest ``content_digest``.
    page_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Derived path ``derived/page-<n>.<params_digest>.<output_digest>.<ext>``. Only the
    # artifact the *successful* attempt actually consumed is referenced here.
    derived_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # SHA-256 of the derived bytes == path ``output_digest`` == the ``derived`` manifest
    # ``content_digest``. Not required to equal ``page_digest``.
    derived_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    params_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dpi: Mapped[int | None] = mapped_column(Integer, nullable=True)
    width: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    height: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    layout_type: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    preprocess_params: Mapped[str | None] = mapped_column(Text, nullable=True)
    transform_ref: Mapped[str] = mapped_column(String(64), nullable=False, default="identity")
    page_group_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ExtractedField(Base):
    """One extracted value with every piece of evidence needed to audit it later."""

    __tablename__ = "extracted_field"
    __table_args__ = (
        Index("ix_extracted_field_page", "page_id"),
        Index("ix_extracted_field_record", "page_id", "group_key", "record_no"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    page_id: Mapped[str] = mapped_column(String(64), ForeignKey("scan_page.id"), nullable=False)
    field_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # ``raw_text`` is never overwritten; a parse failure keeps it with value NULL.
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    # NumericValue.value rendered as TEXT (never via float).
    normalized_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    value_qualifier: Mapped[str] = mapped_column(String(8), nullable=False, default="none")
    value_uncertainty: Mapped[str | None] = mapped_column(Text, nullable=True)
    uncertainty_invalid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # ORIG-space box plus the clipped flag; a non-locatable box stays NULL.
    bbox_x: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_y: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_width: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_height: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_clipped: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Provider's raw box, the space it lives in, and the mapping transform id.
    provider_bbox_raw_x: Mapped[float | None] = mapped_column(Float, nullable=True)
    provider_bbox_raw_y: Mapped[float | None] = mapped_column(Float, nullable=True)
    provider_bbox_raw_width: Mapped[float | None] = mapped_column(Float, nullable=True)
    provider_bbox_raw_height: Mapped[float | None] = mapped_column(Float, nullable=True)
    provider_bbox_space: Mapped[str] = mapped_column(String(8), nullable=False, default="ORIG")
    transform_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # Field-location source (table_cell / form_field / header / ...), NOT an audit origin.
    source: Mapped[str] = mapped_column(String(32), nullable=False, default=SOURCE_UNKNOWN)
    # Record ownership (five columns): page_id above + these four.
    group_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    row_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    col_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Review state (never a quality verdict). JSON lists are stdlib ``json`` text.
    needs_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    review_reasons: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    anomalies: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    suggestions: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # Model binding evidence (scope §6). ``model_bound_id`` is NULL when not bound.
    model_bound_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_binding_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_template_applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    model_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_guard: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
