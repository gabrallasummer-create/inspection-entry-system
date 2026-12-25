"""Read-only evidence query service for the M3-a3 restricted unit.

Scope: ``docs/reports/M3-a3-WorkBuddy实施范围.md`` §8 (read-only query, original access
and bbox evidence) and §9 (file and access boundaries).

Guarantees enforced here:

* the association chain is ``batch -> document(slot 0) -> page(page_no) ->
  field(page_id)`` over the four existing ORM tables
  (``ScanBatch`` / ``ScanDocument`` / ``ScanPage`` / ``ExtractedField``);
* **nothing is written** — no business row is inserted, updated or deleted, and no
  failure state is back-filled. This module only issues SELECTs;
* every method opens its own session and closes it in a ``finally`` block, on the
  success path and on the exception path alike. No session is held across requests;
* ``attempt_token`` never appears in a view, ``DocumentView`` has no
  ``storage_prefix`` field, and no view carries an absolute path (§9.3). The only
  path-shaped values returned are the two *relative* paths recorded on ``scan_page``
  and they are returned by dedicated accessors;
* numeric evidence keeps its text form: ``normalized_value`` and
  ``value_uncertainty`` are strings (Decimal text) and are never converted to
  ``float``, so ``<0.05`` can never degrade into ``0.05``;
* bbox is reported in the **ORIG** pixel space only; ``locatable`` is the single
  gate the caller must honour (``False`` => draw nothing, §8.4).
"""

import json
import math
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)

# The single bbox space this service reports (§8.3). ``provider_bbox_space`` carries
# whatever the provider declared and is returned unchanged for traceability only.
BBOX_SPACE_ORIG = "ORIG"

# Frontend display buckets (§5.6). ``done``/``reviewing`` are orchestration states,
# never a quality release.
_STATUS_LABELS = {
    "uploaded": "processing",
    "preprocessing": "processing",
    "ocr": "processing",
    "reviewing": "reviewing",
    "done": "done",
    "failed": "failed",
}


@dataclass(frozen=True, slots=True)
class BatchView:
    """Control row of one batch. No ``attempt_token``, no path."""

    batch_id: str
    trace_id: str
    status: str
    source: str
    uploaded_by: str
    file_name: str
    page_count: int
    byte_size: int
    detection_date: date | None
    detection_date_source: str | None
    attempt_count: int
    failed_stage: str | None
    failure_reason: str | None
    digest_protocol: str
    file_digest: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class BatchListItem:
    batch_id: str
    status: str
    status_label: str
    detection_date: date | None
    page_count: int
    created_at: datetime
    created_by: str


@dataclass(frozen=True, slots=True)
class DocumentView:
    """One uploaded document. ``storage_prefix`` is deliberately absent."""

    document_id: str
    slot_no: int
    file_name: str
    mime: str
    extension: str
    byte_size: int
    page_count: int
    digest: str


@dataclass(frozen=True, slots=True)
class PageView:
    """One page, with the flags the frontend needs before it draws anything."""

    page_id: str
    page_no: int
    width: int
    height: int
    dpi: int | None
    layout_type: str
    transform_ref: str
    page_digest: str
    byte_size: int
    has_orig: bool
    has_derived: bool
    field_count: int
    review_field_count: int


@dataclass(frozen=True, slots=True)
class FieldView:
    """One extracted field plus every piece of evidence needed to audit it."""

    field_id: str
    page_no: int
    field_name: str | None
    raw_text: str
    # Decimal text, never a float (§8.2).
    normalized_value: str | None
    unit: str | None
    value_qualifier: str
    value_uncertainty: str | None
    uncertainty_invalid: bool
    confidence: float
    source: str
    provider: str
    provider_version: str
    # False => the caller must not draw any box (§8.4).
    locatable: bool
    bbox: dict[str, float | bool] | None
    bbox_space: str
    provider_bbox_raw: dict[str, float] | None
    provider_bbox_space: str
    transform_ref: str | None
    group_key: str | None
    record_no: int | None
    row_no: int | None
    col_no: int | None
    needs_review: bool
    review_reasons: tuple[str, ...]
    anomalies: tuple[str, ...]
    suggestions: tuple[str, ...]
    model_bound_id: str | None
    model_state: str | None
    model_binding_basis: str | None
    model_template_applied: bool
    model_evidence: str | None
    model_guard: str | None


def status_label(status: str) -> str:
    """Map ``scan_batch.status`` onto the four display buckets of §5.6."""
    return _STATUS_LABELS.get(status, "processing")


def _json_tuple(raw: str) -> tuple[str, ...]:
    """Parse a JSON text column into a tuple of strings; unparsable means empty."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(payload, list):
        return ()
    return tuple(str(item) for item in payload)


def _batch_view(row: ScanBatch) -> BatchView:
    return BatchView(
        batch_id=row.id,
        trace_id=row.trace_id,
        status=row.status,
        source=row.source,
        uploaded_by=row.uploaded_by,
        file_name=row.file_name,
        page_count=row.page_count,
        byte_size=row.byte_size,
        detection_date=row.detection_date,
        detection_date_source=row.detection_date_source,
        attempt_count=row.attempt_count,
        failed_stage=row.failed_stage,
        failure_reason=row.failure_reason,
        digest_protocol=row.digest_protocol,
        file_digest=row.file_digest,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _document_view(row: ScanDocument) -> DocumentView:
    return DocumentView(
        document_id=row.id,
        slot_no=row.slot_no,
        file_name=row.file_name,
        mime=row.mime,
        extension=row.extension,
        byte_size=row.byte_size,
        page_count=row.page_count,
        digest=row.digest,
    )


def _page_view(row: ScanPage, counts: tuple[int, int]) -> PageView:
    field_count, review_field_count = counts
    return PageView(
        page_id=row.id,
        page_no=row.page_no,
        width=row.width,
        height=row.height,
        dpi=row.dpi,
        layout_type=row.layout_type,
        transform_ref=row.transform_ref,
        page_digest=row.page_digest,
        byte_size=row.byte_size,
        has_orig=bool(row.orig_path),
        has_derived=bool(row.derived_path),
        field_count=field_count,
        review_field_count=review_field_count,
    )


def _orig_bbox(row: ExtractedField) -> tuple[dict[str, float | bool] | None, bool]:
    """Return ``(bbox, locatable)`` for the ORIG-space box.

    A missing box yields ``(None, False)``. A present box is returned **as recorded**
    even when degenerate, so the evidence stays auditable; ``locatable`` is then
    ``False`` and the caller must draw nothing rather than guess a box.
    """
    if (
        row.bbox_x is None
        or row.bbox_y is None
        or row.bbox_width is None
        or row.bbox_height is None
    ):
        return None, False
    x = row.bbox_x
    y = row.bbox_y
    width = row.bbox_width
    height = row.bbox_height
    finite = all(math.isfinite(value) for value in (x, y, width, height))
    locatable = finite and width > 0 and height > 0
    return (
        {"x": x, "y": y, "width": width, "height": height, "clipped": row.bbox_clipped},
        locatable,
    )


def _provider_bbox(row: ExtractedField) -> dict[str, float] | None:
    if (
        row.provider_bbox_raw_x is None
        or row.provider_bbox_raw_y is None
        or row.provider_bbox_raw_width is None
        or row.provider_bbox_raw_height is None
    ):
        return None
    return {
        "x": row.provider_bbox_raw_x,
        "y": row.provider_bbox_raw_y,
        "width": row.provider_bbox_raw_width,
        "height": row.provider_bbox_raw_height,
    }


def _field_view(row: ExtractedField, page_no: int) -> FieldView:
    bbox, locatable = _orig_bbox(row)
    return FieldView(
        field_id=row.id,
        page_no=page_no,
        field_name=row.field_name,
        raw_text=row.raw_text,
        normalized_value=row.normalized_value,
        unit=row.unit,
        value_qualifier=row.value_qualifier,
        value_uncertainty=row.value_uncertainty,
        uncertainty_invalid=row.uncertainty_invalid,
        confidence=row.confidence,
        source=row.source,
        provider=row.provider,
        provider_version=row.provider_version,
        locatable=locatable,
        bbox=bbox,
        bbox_space=BBOX_SPACE_ORIG,
        provider_bbox_raw=_provider_bbox(row),
        provider_bbox_space=row.provider_bbox_space,
        transform_ref=row.transform_ref,
        group_key=row.group_key,
        record_no=row.record_no,
        row_no=row.row_no,
        col_no=row.col_no,
        needs_review=row.needs_review,
        review_reasons=_json_tuple(row.review_reasons),
        anomalies=_json_tuple(row.anomalies),
        suggestions=_json_tuple(row.suggestions),
        model_bound_id=row.model_bound_id,
        model_state=row.model_state,
        model_binding_basis=row.model_binding_basis,
        model_template_applied=row.model_template_applied,
        model_evidence=row.model_evidence,
        model_guard=row.model_guard,
    )


def _field_counts(session: Session, page_ids: tuple[str, ...]) -> dict[str, tuple[int, int]]:
    """``page_id -> (field_count, review_field_count)`` in a single grouped read."""
    counts: dict[str, tuple[int, int]] = {}
    if not page_ids:
        return counts
    rows = session.execute(
        select(ExtractedField.page_id, ExtractedField.needs_review, func.count())
        .where(ExtractedField.page_id.in_(page_ids))
        .group_by(ExtractedField.page_id, ExtractedField.needs_review)
    ).all()
    for page_id, needs_review, total in rows:
        previous_total, previous_review = counts.get(page_id, (0, 0))
        amount = int(total)
        counts[page_id] = (
            previous_total + amount,
            previous_review + (amount if needs_review else 0),
        )
    return counts


class EvidenceQueryService:
    """Read-only query side of the upload unit: SELECTs only, one session per call."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    # -- batch -----------------------------------------------------------------------

    def get_batch(self, batch_id: str) -> BatchView | None:
        """Control row of ``batch_id``; ``None`` when the batch does not exist."""
        session = self._session_factory()
        try:
            row = session.get(ScanBatch, batch_id)
            return None if row is None else _batch_view(row)
        finally:
            session.close()

    def list_batches(
        self, *, owner_user_id: str | None, limit: int = 20
    ) -> tuple[BatchListItem, ...]:
        """Recent batches in the caller's owner scope; SELECT only, legacy NULLs excluded."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        from src.application.resource_ownership import batch_owner_filter

        session = self._session_factory()
        try:
            rows = session.scalars(
                select(ScanBatch)
                .where(batch_owner_filter(owner_user_id))
                .order_by(ScanBatch.created_at.desc(), ScanBatch.id.desc())
                .limit(limit)
            ).all()
            return tuple(
                BatchListItem(
                    batch_id=row.id,
                    status=row.status,
                    status_label=status_label(row.status),
                    detection_date=row.detection_date,
                    page_count=row.page_count,
                    created_at=row.created_at,
                    created_by=row.uploaded_by or "未知",
                )
                for row in rows
            )
        finally:
            session.close()

    # -- children --------------------------------------------------------------------

    def list_documents(self, batch_id: str) -> tuple[DocumentView, ...]:
        """Documents of a batch ordered by ``slot_no``; empty when none exist."""
        session = self._session_factory()
        try:
            rows = session.scalars(
                select(ScanDocument)
                .where(ScanDocument.batch_id == batch_id)
                .order_by(ScanDocument.slot_no)
            ).all()
            return tuple(_document_view(row) for row in rows)
        finally:
            session.close()

    def list_pages(self, batch_id: str) -> tuple[PageView, ...]:
        """Pages of a batch ordered by ``page_no``, with per-page field counts."""
        session = self._session_factory()
        try:
            rows = session.scalars(
                select(ScanPage)
                .join(ScanDocument, ScanDocument.id == ScanPage.document_id)
                .where(ScanDocument.batch_id == batch_id)
                .order_by(ScanPage.page_no)
            ).all()
            pages = tuple(rows)
            counts = _field_counts(session, tuple(page.id for page in pages))
            return tuple(_page_view(page, counts.get(page.id, (0, 0))) for page in pages)
        finally:
            session.close()

    def list_fields(self, batch_id: str, page_no: int) -> tuple[FieldView, ...]:
        """Fields of one page; empty when the batch or the page does not exist."""
        session = self._session_factory()
        try:
            page = _find_page(session, batch_id, page_no)
            if page is None:
                return ()
            rows = session.scalars(
                select(ExtractedField)
                .where(ExtractedField.page_id == page.id)
                .order_by(ExtractedField.id)
            ).all()
            return tuple(_field_view(row, page_no) for row in rows)
        finally:
            session.close()

    # -- recorded relative paths (never a client-supplied path) ----------------------

    def get_orig_rel_path(self, batch_id: str, page_no: int) -> str | None:
        """The recorded ``scan_page.orig_path``; ``None`` when the page is unknown."""
        session = self._session_factory()
        try:
            page = _find_page(session, batch_id, page_no)
            return None if page is None else page.orig_path
        finally:
            session.close()

    def get_derived_rel_path(self, batch_id: str, page_no: int) -> str | None:
        """The *currently recorded* ``scan_page.derived_path``; ``None`` when unset.

        Only the artifact the successful attempt actually consumed is referenced
        here (§8.6): history is neither enumerable nor addressable by path.
        """
        session = self._session_factory()
        try:
            page = _find_page(session, batch_id, page_no)
            return None if page is None else page.derived_path
        finally:
            session.close()


def _find_page(session: Session, batch_id: str, page_no: int) -> ScanPage | None:
    """Resolve ``batch_id`` + ``page_no`` through the document chain (slot 0..n)."""
    return session.scalar(
        select(ScanPage)
        .join(ScanDocument, ScanDocument.id == ScanPage.document_id)
        .where(ScanDocument.batch_id == batch_id, ScanPage.page_no == page_no)
    )
