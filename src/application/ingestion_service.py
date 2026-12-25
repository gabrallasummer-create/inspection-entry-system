"""Eight-stage ingestion orchestration over the synthetic M3 pipeline.

Pipeline stages (frozen order, scope §10.1): ``load -> preprocess -> layout -> extract ->
resolve-model -> normalize -> validate -> persist`` with a skip allow-list, three-layer
transactions, an attempt model inclusive of the first run, a ``detection_date`` safety
gate, template-consumption detection, duplicate-content processing-context handling, an
atomic retry claim and ``attempt_token`` CAS fencing.

The ``layout`` stage runs **before** ``extract`` and never consumes OCR tokens: it uses
page-bundle metadata only — a trusted ``declared_layout`` (legal skip) or a synthetic
per-page ``layout_hint``; with neither it emits ``unknown`` (routed to human review, never
guessed). Real layout analysis is out of scope for this unit.

Transaction model (scope §11.1):

* **control transaction** — the ``scan_batch`` row is written and committed on its own,
  so it survives a later business failure;
* **business transaction** — ``scan_document`` / ``scan_page`` / ``extracted_field``;
* **success commit** — business rows + the terminal status update go in the *same*
  transaction, guarded by an ``attempt_token`` CAS (rowcount 1) or fully rolled back;
* **failure** — roll back the business transaction, then a separate control transaction
  writes ``failed`` (+ ``failed_stage`` / ``failure_reason``) with the same CAS;
* **failure of the failure write** — surfaced to the caller; the stale-processing
  recovery (``recover_stale``) closes the resulting window.

``attempt_token`` is the ownership-fencing token (create / retry claim / recovery each
write a new value); ``trace_id`` is the stable batch trace and never changes.
"""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import TypeVar
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.application.ingest_identity import ingest_identity, require_trusted_digest
from src.application.model_recognition_service import ModelRecognitionService, load_catalog
from src.application.resource_ownership import validate_owner_user_id
from src.domain.extraction.parsers import parse_numeric
from src.domain.extraction.ports import OcrInputError, OcrProvider, PageBytesOcrProvider
from src.domain.extraction.transform import IDENTITY_REF, Transform
from src.domain.extraction.types import (
    REASON_BBOX_DEGENERATE,
    REASON_BBOX_OFF_PAGE,
    REASON_UNRESOLVED_RECORD,
    BBox,
    BBoxSpace,
    ExtractedField,
    FieldSource,
    OcrPageInput,
    OcrResult,
    Qualifier,
)
from src.domain.extraction.validation import (
    ValidationContext,
    ValidationOutcome,
    ValidationResult,
    validate_field,
)
from src.domain.model.types import Resolution, ResolutionState
from src.infrastructure.db.extraction_tables import (
    FAILURE_RECORDING_FAILED,
    NON_TERMINAL_STATUSES,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_PREPROCESSING,
    STATUS_REVIEWING,
    STATUS_UPLOADED,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.extraction_tables import (
    ExtractedField as OrmExtractedField,
)
from src.infrastructure.db.model_tables import ModelFieldTemplate, ModelMaster
from src.infrastructure.ocr.layout_mock import LAYOUT_UNKNOWN, resolve_layout
from src.infrastructure.ocr.page_bundle import (
    ALLOWED_EXTENSIONS,
    BundleError,
    PageBundle,
    load_bundle,
    mime_for_extension,
    page_digest,
)
from src.infrastructure.storage.local_storage import LocalStorage, StorageError
from src.infrastructure.storage.s3_scan_storage import ScanStorage

# -- stages ---------------------------------------------------------------------------

STAGE_LOAD = "load"
STAGE_PREPROCESS = "preprocess"
STAGE_EXTRACT = "extract"
STAGE_LAYOUT = "layout"
STAGE_RESOLVE = "resolve-model"
STAGE_NORMALIZE = "normalize"
STAGE_VALIDATE = "validate"
STAGE_PERSIST = "persist"

STAGES: tuple[str, ...] = (
    STAGE_LOAD,
    STAGE_PREPROCESS,
    STAGE_LAYOUT,
    STAGE_EXTRACT,
    STAGE_RESOLVE,
    STAGE_NORMALIZE,
    STAGE_VALIDATE,
    STAGE_PERSIST,
)

# Only these stages may auto-retry *within* one batch attempt (scope §11.3).
STAGE_RETRY_ALLOW_LIST = frozenset({STAGE_LOAD, STAGE_LAYOUT, STAGE_EXTRACT})

# The only stages whose skip is ever legal (scope §10.1).
SKIP_ALLOW_LIST = frozenset({STAGE_PREPROCESS, STAGE_LAYOUT})

REASON_PROVIDER_TRANSIENT = "provider_transient"
REASON_IO_ERROR = "io_error"
RETRYABLE_REASONS = frozenset({REASON_PROVIDER_TRANSIENT, REASON_IO_ERROR})
REASON_VALIDATION_FAILED = "validation_failed"
REASON_ILLEGAL_SKIP = "illegal_skip"
REASON_PATH_ESCAPE = "path_escape"
REASON_OWNERSHIP_LOST = "ownership_lost"
REASON_PERSIST_FAILED = "persist_failed"
# R1: explicit retry-side refusal reasons for context drift.
REASON_RETRY_CONTENT_CHANGED = "retry_content_changed"
REASON_RETRY_CONTEXT_CHANGED = "retry_context_changed"

GUARD_DETECTION_DATE_REQUIRED = "detection_date_required"
GUARD_MODEL_NOT_FOUND = "model_not_found"
GUARD_MODEL_DISABLED = "model_disabled"
GUARD_MODEL_NOT_EFFECTIVE = "model_not_effective"

BINDING_BASIS_AUTO = "auto_safe_gate"

CONFLICT_DUPLICATE_CONTENT_CONTEXT = "duplicate_content_context_conflict"

DEFAULT_SKIP_DPI = 300

_MODEL_TEXT = re.compile(r"^[A-Za-z][A-Za-z0-9][A-Za-z0-9\-_/. ]{1,}$")

# Synthetic transform registry for the fixture adapter that returns PROC-space boxes.
_SYNTHETIC_TRANSFORMS: dict[str, Transform] = {
    "synthetic-mock-b/scale-2x": Transform.scaling(0.5, 0.5, ref="synthetic-mock-b/scale-2x"),
}


class StageError(Exception):
    """A stage failed; ``retryable`` decides whether that stage may auto-retry."""

    def __init__(self, stage: str, reason: str, *, retryable: bool = False) -> None:
        self.stage = stage
        self.reason = reason
        self.retryable = retryable
        super().__init__(f"{stage}: {reason}")


class IngestionControlError(Exception):
    """The failure or terminal control write itself failed (scope §11.1 step 5)."""


# -- value objects --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PageInput:
    """One synthetic page handed to the pipeline (bytes only; no path is opened).

    ``layout_hint`` is a *fixture-level* layout declaration carried by the page metadata,
    consumed by the ``layout`` stage without any OCR token; real layout analysis is out
    of scope. ``width``/``height`` are used to clip/off-page-check provider boxes.
    """

    page_no: int
    data: bytes
    extension: str
    image_ref: str = ""
    width: int = 0
    height: int = 0
    dpi: int | None = None
    layout_hint: str | None = None


@dataclass(frozen=True, slots=True)
class IngestionRequest:
    """Input to one ingestion request."""

    pages: tuple[PageInput, ...]
    file_name: str
    uploaded_by: str
    detection_date: date | None = None
    detection_date_source: str | None = None
    slot_no: int = 0
    declared_layout: str | None = None
    layout_hint: str | None = None
    skip_request: tuple[str, ...] = ()
    # M3-b1 ingestion identity metadata (plumbing only). Both stay ``None`` for the image
    # path; the PDF path must supply both so the batch keeps its source provenance and the
    # identity can be derived from the source instead of the rendered bytes.
    source_digest: str | None = None
    render_params_digest: str | None = None
    # None is only the trusted internal legacy namespace; HTTP always supplies an ID.
    owner_user_id: str | None = None

    def __post_init__(self) -> None:
        validate_owner_user_id(self.owner_user_id, allow_none=True)
        # Incomplete provenance would silently degrade to a wrong identity, so refuse at
        # request construction — i.e. before any transaction opens.
        if (self.source_digest is None) != (self.render_params_digest is None):
            raise ValueError("source_digest and render_params_digest must be supplied together")
        # Both provenance values are computed by the server (review note N2): a client is
        # never allowed to declare them. Rejecting a malformed value here — before any
        # transaction opens, and before it could be hashed into a second, divergent
        # identity for the same source — is the request-layer half of that rule. The
        # derivation layer enforces the same rule independently.
        if self.source_digest is not None:
            require_trusted_digest(self.source_digest, "source_digest")
            require_trusted_digest(self.render_params_digest, "render_params_digest")


@dataclass(frozen=True, slots=True)
class ContextDifference:
    """A preserved first value plus the value this request asked for (A-class diff)."""

    field_name: str
    retained: str
    requested: str


@dataclass(frozen=True, slots=True)
class IngestionOutcome:
    """Result of an ingestion attempt (or a duplicate/conflict short-circuit)."""

    batch_id: str | None = None
    status: str | None = None
    reused: bool = False
    conflict: bool = False
    conflict_reason: str | None = None
    existing_batch_id: str | None = None
    existing_detection_date: date | None = None
    requested_detection_date: date | None = None
    failed_stage: str | None = None
    failure_reason: str | None = None
    differences: tuple[ContextDifference, ...] = ()
    # Server-generated ownership token (R5). ``prepare`` stamps the token it
    # wrote into the control row so the creator does not need to re-read it
    # from the database (which could otherwise race with a recovery).
    attempt_token: str | None = None


@dataclass(frozen=True, slots=True)
class ModelBinding:
    """Consumed model-binding evidence (scope §6.2)."""

    state: str | None
    model_id: str | None
    model_code: str | None
    binding_basis: str | None
    template_applied: bool
    guard: str | None
    evidence: str


@dataclass(frozen=True, slots=True)
class ClaimOutcome:
    """Outcome of an atomic retry claim."""

    claimed: bool
    rows_affected: int
    attempt_count: int | None = None
    attempt_token: str | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class RecoveryOutcome:
    """Outcome of a stale-processing recovery."""

    recovered: bool
    rows_affected: int
    recovery_token: str | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ValidationEntry:
    """A field paired with its validation result, for the pure mapping step."""

    field_obj: ExtractedField
    validation: ValidationResult
    # C2: per-field consumption — True iff this field's ``field_name`` had a
    # matching template row (regardless of whether *all* template rows are
    # matched by any field). The batch-level ``ModelBinding.template_applied``
    # remains the "every template row is consumed" gate for ``_is_clean``; the
    # per-row flag is what gets persisted to ``extracted_field.model_template_applied``.
    template_applied: bool = False


@dataclass(frozen=True, slots=True)
class DerivedArtifact:
    """A written derived-page artifact."""

    rel_path: str
    output_digest: str
    params_digest: str
    byte_size: int


@dataclass(frozen=True, slots=True)
class _StageContext:
    """Per-attempt state threaded through the pipeline."""

    request: IngestionRequest
    bundle: PageBundle
    file_digest: str
    batch_id: str
    slot_no: int
    derived: tuple[DerivedArtifact | None, ...] = ()
    tokens: tuple[OcrResult, ...] = ()
    layouts: tuple[str, ...] = ()
    fields: tuple[ExtractedField, ...] = ()


T = TypeVar("T")


def _rowcount(result: object) -> int:
    """Affected-row count of an UPDATE/DELETE, ``0`` when unavailable."""
    return int(getattr(result, "rowcount", 0) or 0)


def _at_1based(values: tuple[T, ...], page_no: int) -> T | None:
    """1-based lookup into a per-page tuple, bounded on **both** ends.

    ``page_no`` is 1-based, so every consumer indexes with ``page_no - 1``. That
    arithmetic is only safe if the lower bound holds: Python reads a negative index as
    "counting from the end", so ``page_no = 0`` makes ``values[-1]`` hand back the **last**
    page's layout / derived artifact / transform reference as if it belonged to this page,
    and a large negative raises ``IndexError``. Checking only ``page_no - 1 < len(values)``
    (an upper bound) does not catch either case.

    Today a non-positive ``page_no`` cannot reach this far — ``validate_bundle`` refuses it
    as ``bad_page_no`` during the load stage — but that guard lives in a different module
    (and in a frozen one), so the consumers keep their own bound rather than depending on
    a validator one layer away staying put.
    """
    index = page_no - 1
    if index < 0 or index >= len(values):
        return None
    return values[index]


def _now_utc() -> datetime:
    # Naive UTC to match the timezone-unaware DateTime columns (as in M2).
    return datetime.now(UTC).replace(tzinfo=None)


class IngestionService:
    """Drives the synthetic eight-stage pipeline and the control-state machine."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker[Session],
        storage: LocalStorage | ScanStorage,
        provider: OcrProvider,
        clock: Callable[[], datetime] = _now_utc,
        bundle_loader: Callable[..., PageBundle] = load_bundle,
        transform_resolver: Callable[[str], Transform] | None = None,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._storage = storage
        self._provider = provider
        self._clock = clock
        self._bundle_loader = bundle_loader
        self._transform_resolver = transform_resolver or self._default_transform
        # R5: server-side token factory. Tests inject a deterministic one;
        # business callers cannot influence the value.
        self._token_factory = token_factory or (lambda: uuid4().hex)

    # -- configuration helpers -------------------------------------------------------

    @staticmethod
    def _default_transform(ref: str) -> Transform:
        return _SYNTHETIC_TRANSFORMS.get(ref, Transform.identity(ref=ref))

    @property
    def _max_batch_attempts(self) -> int:
        return self._settings.ingestion_max_batch_attempts

    @property
    def _max_stage_attempts(self) -> int:
        return self._settings.ingestion_max_stage_attempts

    # -- public entry points ---------------------------------------------------------

    def ingest(self, request: IngestionRequest) -> IngestionOutcome:
        """Create (or reuse) a batch and, for the creator, run the pipeline once."""
        prepared = self.prepare(request)
        if prepared.conflict or prepared.reused or prepared.batch_id is None:
            return prepared
        # R5: creator uses the token it produced in the create transaction, never
        # a token re-read from the database (which could race with a recovery).
        if prepared.attempt_token is None:
            return prepared
        return self._run_pipeline(
            request, prepared.batch_id, prepared.attempt_token, STATUS_UPLOADED
        )

    def retry(self, batch_id: str, request: IngestionRequest) -> IngestionOutcome:
        """Explicitly retry a ``failed`` batch after an atomic claim.

        R5: the new ownership token is generated server-side; business callers
        cannot supply it. Tests can still inject a deterministic factory via
        ``IngestionService(..., token_factory=...)`` so the retry path stays
        testable without opening a side door to a hostile caller.

        R1: the new request must reproduce the original batch's *content*
        (page-bundle file_digest) and *processing context* (detection_date).
        Anything else — a different file digest, a different date — is refused
        with zero writes (no CAS, no business rows, no file writes) so that
        retry can never silently replace what the original creator produced.
        ``file_name`` / ``uploaded_by`` / ``detection_date_source`` differences
        are non-semantic (A-class) and are returned as ``differences`` after
        the retry succeeds.

        F1: the retry request's A-class fields (``file_name``, ``uploaded_by``,
        ``detection_date_source``) MUST NOT flow into field-level
        ``model_evidence``: only the *persisted* batch values do. We rebuild
        a frozen request from the post-claim batch row and pass that to the
        pipeline; the user-supplied differences are reported back on the
        outcome so the caller can detect the drift without the row identity
        ever being silently rewritten.
        """
        # R1: verify content + processing-context consistency BEFORE any CAS.
        # Doing it here (before claim_retry) guarantees zero-write semantics:
        # the control row, attempt_count, attempt_token, business rows and
        # filesystem are all unaffected.
        consistency = self._check_retry_consistency(batch_id, request)
        if consistency is not None:
            return consistency
        session = self._session_factory()
        try:
            # F3: the token is generated server-side by ``claim_retry`` and
            # returned on the ClaimOutcome. We MUST reuse that token in the
            # downstream pipeline; if we generated a separate token here it
            # would not match the value persisted by the claim.
            claim = self.claim_retry(session, batch_id, owner_user_id=request.owner_user_id)
            if claim.claimed:
                session.commit()
            else:
                session.rollback()
        except SQLAlchemyError:
            session.rollback()
            raise
        finally:
            session.close()
        if not claim.claimed:
            return IngestionOutcome(
                batch_id=batch_id, status=STATUS_FAILED, failure_reason=claim.reason
            )
        token = claim.attempt_token
        assert token is not None  # claimed=True implies a new token was written
        # F1: re-read the persisted batch (post-claim) and freeze its A-class
        # identity into the request that the pipeline will see. Field-level
        # model_evidence must reflect the *batch's* recorded
        # detection_date_source — never the retry request's.
        frozen, differences = self._freeze_request_from_batch(batch_id, request)
        outcome = self._run_pipeline(frozen, batch_id, token, STATUS_PREPROCESSING)
        # Surface the A-class drift on the outcome so the caller can see that
        # the persisted first values won, even if the pipeline path suppressed
        # differences for the non-reused case.
        if differences:
            outcome = replace(outcome, differences=differences)
        return outcome

    def _check_retry_consistency(
        self, batch_id: str, request: IngestionRequest
    ) -> IngestionOutcome | None:
        """Return a refusal ``IngestionOutcome`` if the retry would change the
        original batch's content or processing context, otherwise ``None``.

        This is the R1 gate. We validate before any CAS so the rejection path
        truly leaves attempt_count / attempt_token / control row / business
        rows / file writes untouched.
        """
        session = self._session_factory()
        try:
            existing = session.scalar(
                select(ScanBatch).where(
                    ScanBatch.id == batch_id, ScanBatch.owner_user_id == request.owner_user_id
                )
            )
            if existing is None:
                return IngestionOutcome(
                    batch_id=batch_id, status=STATUS_FAILED, failure_reason="batch_not_found"
                )
            try:
                bundle = self._validate_bundle(request)
            except BundleError as exc:
                return IngestionOutcome(
                    batch_id=batch_id,
                    status=STATUS_FAILED,
                    failed_stage=STAGE_LOAD,
                    failure_reason=exc.reason,
                )
            new_digest = bundle.file_digest()
            if new_digest != existing.file_digest:
                return IngestionOutcome(
                    batch_id=batch_id,
                    status=STATUS_FAILED,
                    failure_reason=REASON_RETRY_CONTENT_CHANGED,
                )
            if existing.detection_date != request.detection_date:
                return IngestionOutcome(
                    batch_id=batch_id,
                    status=STATUS_FAILED,
                    failure_reason=REASON_RETRY_CONTEXT_CHANGED,
                )
            return None
        finally:
            session.close()

    # -- control transaction: create / duplicate handling ----------------------------

    def prepare(self, request: IngestionRequest) -> IngestionOutcome:
        """Control transaction: write the batch, or classify a duplicate upload.

        Creates the control row with ``attempt_count=1`` and the creator's own
        ``attempt_token``. On a ``unique violation`` the request is a *loser*: it never
        gets ownership, and its processing context is compared (scope §4.1 / §11.6.3).
        """
        session = self._session_factory()
        try:
            bundle = self._validate_bundle(request)
            file_digest = bundle.file_digest()
            # M3-b1: ``file_digest`` is still written (bundle digest + retry key), but the
            # uniqueness key is now ``ingest_identity``; provenance columns follow the mode.
            identity = ingest_identity(
                file_digest, request.source_digest, request.render_params_digest
            )
            batch_id = uuid4().hex
            token = uuid4().hex
            now = self._clock()
            row = ScanBatch(
                id=batch_id,
                source="upload",
                uploaded_by=request.uploaded_by,
                owner_user_id=request.owner_user_id,
                file_name=request.file_name,
                file_digest=file_digest,
                ingest_identity=identity,
                source_digest=request.source_digest,
                render_params_digest=request.render_params_digest,
                byte_size=bundle.byte_size,
                page_count=bundle.page_count,
                status=STATUS_UPLOADED,
                attempt_count=1,
                detection_date=request.detection_date,
                detection_date_source=request.detection_date_source,
                trace_id=uuid4().hex,
                attempt_token=token,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            session.commit()
            # R5: surface the token the create transaction just stamped, so
            # ``ingest`` can pass it straight into ``_run_pipeline`` without a
            # second session round-trip (which could otherwise observe a
            # recovery-fresh token).
            return IngestionOutcome(batch_id=batch_id, status=STATUS_UPLOADED, attempt_token=token)
        except BundleError as exc:
            session.rollback()
            return IngestionOutcome(failed_stage=STAGE_LOAD, failure_reason=exc.reason)
        except SQLAlchemyError:
            session.rollback()
            return self._resolve_duplicate(session, request)
        finally:
            session.close()

    def _resolve_duplicate(self, session: Session, request: IngestionRequest) -> IngestionOutcome:
        """After a ``unique violation``: reuse, or fail closed on a context conflict."""
        bundle = self._validate_bundle(request)
        identity = ingest_identity(
            bundle.file_digest(), request.source_digest, request.render_params_digest
        )
        existing = session.scalar(
            select(ScanBatch).where(
                ScanBatch.ingest_identity == identity,
                ScanBatch.owner_user_id == request.owner_user_id,
            )
        )
        if existing is None:
            raise IngestionControlError("unique violation without an existing batch")
        if existing.detection_date != request.detection_date:
            return IngestionOutcome(
                conflict=True,
                conflict_reason=CONFLICT_DUPLICATE_CONTENT_CONTEXT,
                existing_batch_id=existing.id,
                existing_detection_date=existing.detection_date,
                requested_detection_date=request.detection_date,
                status=existing.status,
            )
        return IngestionOutcome(
            batch_id=existing.id,
            status=existing.status,
            reused=True,
            differences=self._non_semantic_differences(existing, request),
        )

    @staticmethod
    def _non_semantic_differences(
        existing: ScanBatch, request: IngestionRequest
    ) -> tuple[ContextDifference, ...]:
        """A-class differences: preserved first values reported back, never overwritten.

        F1: `detection_date_source` is also an A-class non-semantic input. The frozen
        first value lives on the batch; a retry that supplies a different source keeps
        the original on disk and reports the drift here, so the field's model_evidence
        can never disagree with the persisted batch identity.
        """
        differences: list[ContextDifference] = []
        if existing.file_name != request.file_name:
            differences.append(
                ContextDifference("file_name", existing.file_name, request.file_name)
            )
        if existing.uploaded_by != request.uploaded_by:
            differences.append(
                ContextDifference("uploaded_by", existing.uploaded_by, request.uploaded_by)
            )
        if existing.detection_date_source != request.detection_date_source:
            differences.append(
                ContextDifference(
                    "detection_date_source",
                    existing.detection_date_source or "",
                    request.detection_date_source or "",
                )
            )
        return tuple(differences)

    def _freeze_request_from_batch(
        self, batch_id: str, request: IngestionRequest
    ) -> tuple[IngestionRequest, tuple[ContextDifference, ...]]:
        """Return a copy of ``request`` whose A-class fields are pinned to the
        batch's persisted first values, plus the A-class drift as a tuple of
        :class:`ContextDifference`.

        F1: ``detection_date_source`` is part of batch identity. The retry
        request can supply a different value, but the *evidence* must agree
        with the row. We freeze the request to the row and report the drift
        back to the caller. The drift is measured against the **original**
        request (what the caller asked for), not against the frozen copy,
        otherwise the pinned values would always be "equal" to the row.

        The function does NOT change ``pages`` / ``detection_date`` / layouts:
        those are content and B-class processing context — content changes are
        caught by ``_check_retry_consistency`` and date changes are refused
        before this function is called.
        """
        session = self._session_factory()
        try:
            existing = session.scalar(
                select(ScanBatch).where(
                    ScanBatch.id == batch_id, ScanBatch.owner_user_id == request.owner_user_id
                )
            )
            if existing is None:
                # Defensive: claim_retry already required the row to exist,
                # but if a recovery / delete raced us, fall back to the request.
                return request, ()
            frozen = replace(
                request,
                file_name=existing.file_name,
                uploaded_by=existing.uploaded_by,
                detection_date_source=existing.detection_date_source,
            )
            # Drift is measured against the ORIGINAL request — the frozen
            # copy would always be "equal" to the row by construction.
            differences = self._non_semantic_differences(existing, request)
            return frozen, differences
        finally:
            session.close()

    # -- retry claim (atomic) --------------------------------------------------------

    def claim_retry(
        self, session: Session, batch_id: str, *, owner_user_id: str | None = None
    ) -> ClaimOutcome:
        """Atomically transition ``(failed, n) -> (preprocessing, n+1, new token)``.

        Only ``rows_affected == 1`` means the claim succeeded and the caller may enter
        the pipeline; any other value refuses with zero writes.

        F3: the new ownership token is generated *server-side* by ``_token_factory``.
        Business callers cannot pass a token in (a hostile caller that supplies its
        own token would defeat the fencing guarantee: it could land on the persisted
        row and observe another worker's claim as if it were theirs). Tests inject a
        deterministic factory via ``IngestionService(..., token_factory=...)`` so the
        race path stays testable without exposing any business-side door.
        """
        validate_owner_user_id(owner_user_id, allow_none=True)
        batch = session.scalar(
            select(ScanBatch).where(
                ScanBatch.id == batch_id, ScanBatch.owner_user_id == owner_user_id
            )
        )
        if batch is None:
            return ClaimOutcome(False, 0, reason="batch_not_found")
        if batch.status != STATUS_FAILED:
            return ClaimOutcome(False, 0, reason="status_not_failed")
        if batch.failure_reason not in RETRYABLE_REASONS:
            return ClaimOutcome(False, 0, reason="reason_not_retryable")
        if batch.attempt_count >= self._max_batch_attempts:
            return ClaimOutcome(False, 0, reason="attempts_exhausted")
        if any(self._business_counts(session, batch_id)):
            return ClaimOutcome(False, 0, reason="business_rows_present")
        token = self._token_factory()
        stmt = (
            update(ScanBatch)
            .where(
                ScanBatch.id == batch_id,
                ScanBatch.owner_user_id == owner_user_id,
                ScanBatch.status == STATUS_FAILED,
                ScanBatch.attempt_count == batch.attempt_count,
            )
            .values(
                status=STATUS_PREPROCESSING,
                attempt_count=batch.attempt_count + 1,
                attempt_token=token,
                updated_at=self._clock(),
            )
        )
        rows = _rowcount(session.execute(stmt))
        if rows != 1:
            return ClaimOutcome(False, 0, reason="cas_missed")
        return ClaimOutcome(True, rows, attempt_count=batch.attempt_count + 1, attempt_token=token)

    # -- recovery (fencing) ----------------------------------------------------------

    def recover_stale(
        self, session: Session, batch_id: str, stale_before: datetime
    ) -> RecoveryOutcome:
        """Close a stuck non-terminal batch with ``failed`` + ``failure_recording_failed``.

        Requires three business tables empty and ``attempt_count >= 1``; the CAS needs
        the current ``attempt_token`` and ``updated_at <= stale_before``. Writes a new
        fencing token so any in-flight old worker loses its submit right.
        """
        if any(self._business_counts(session, batch_id)):
            return RecoveryOutcome(False, 0, reason="business_rows_present")
        batch = session.get(ScanBatch, batch_id)
        if batch is None:
            return RecoveryOutcome(False, 0, reason="batch_not_found")
        if batch.status not in NON_TERMINAL_STATUSES:
            return RecoveryOutcome(False, 0, reason="status_terminal")
        if batch.attempt_count < 1:
            return RecoveryOutcome(False, 0, reason="never_started")
        token = uuid4().hex
        stmt = (
            update(ScanBatch)
            .where(
                ScanBatch.id == batch_id,
                ScanBatch.status.in_(NON_TERMINAL_STATUSES),
                ScanBatch.attempt_token == batch.attempt_token,
                ScanBatch.updated_at <= stale_before,
            )
            .values(
                status=STATUS_FAILED,
                failed_stage=None,
                failure_reason=FAILURE_RECORDING_FAILED,
                attempt_token=token,
                updated_at=self._clock(),
            )
        )
        rows = _rowcount(session.execute(stmt))
        if rows != 1:
            return RecoveryOutcome(False, 0, reason="cas_missed")
        return RecoveryOutcome(True, rows, recovery_token=token)

    # -- terminal CAS -----------------------------------------------------------------

    def cas_status(
        self,
        session: Session,
        batch_id: str,
        token: str,
        *,
        expected: str | tuple[str, ...],
        target_status: str,
        values: dict[str, object] | None = None,
    ) -> int:
        """Token-guarded status update; rowcount ``1`` means this attempt still owns it."""
        statuses = (expected,) if isinstance(expected, str) else expected
        payload: dict[str, object] = {"status": target_status, "updated_at": self._clock()}
        if values:
            payload.update(values)
        stmt = (
            update(ScanBatch)
            .where(
                ScanBatch.id == batch_id,
                ScanBatch.attempt_token == token,
                ScanBatch.status.in_(statuses),
            )
            .values(**payload)
        )
        return _rowcount(session.execute(stmt))

    def commit_success(
        self,
        session: Session,
        batch_id: str,
        token: str,
        *,
        expected_status: str,
        target_status: str,
        business_rows: Sequence[object],
    ) -> bool:
        """Commit business rows and the terminal update in one transaction via CAS."""
        # Flush parents before children so strict FK engines (e.g. PostgreSQL) never
        # see an extracted_field or scan_page inserted before its parent row, and keep
        # business flushes ahead of the CAS check within the same transaction.
        documents: list[object] = []
        pages: list[object] = []
        fields: list[object] = []
        others: list[object] = []
        for row in business_rows:
            if isinstance(row, ScanDocument):
                documents.append(row)
            elif isinstance(row, ScanPage):
                pages.append(row)
            elif isinstance(row, OrmExtractedField):
                fields.append(row)
            else:
                others.append(row)
        for group in (documents, pages, fields):
            if group:
                for row in group:
                    session.add(row)
                session.flush()
        for row in others:
            session.add(row)
        if (
            self.cas_status(
                session, batch_id, token, expected=expected_status, target_status=target_status
            )
            != 1
        ):
            session.rollback()
            return False
        session.commit()
        return True

    # -- business-row counting -------------------------------------------------------

    @staticmethod
    def _business_counts(session: Session, batch_id: str) -> tuple[int, int, int]:
        doc_ids = select(ScanDocument.id).where(ScanDocument.batch_id == batch_id)
        page_ids = select(ScanPage.id).where(ScanPage.document_id.in_(doc_ids))
        docs = int(
            session.scalar(
                select(func.count())
                .select_from(ScanDocument)
                .where(ScanDocument.batch_id == batch_id)
            )
            or 0
        )
        pages = int(
            session.scalar(
                select(func.count()).select_from(ScanPage).where(ScanPage.document_id.in_(doc_ids))
            )
            or 0
        )
        fields = int(
            session.scalar(
                select(func.count())
                .select_from(OrmExtractedField)
                .where(OrmExtractedField.page_id.in_(page_ids))
            )
            or 0
        )
        return docs, pages, fields

    # -- the pipeline -----------------------------------------------------------------

    def _validate_bundle(self, request: IngestionRequest) -> PageBundle:
        pages = tuple((page.page_no, page.data, page.extension) for page in request.pages)
        return self._bundle_loader(
            pages,
            slot_no=request.slot_no,
            file_name=request.file_name,
            allowed_extensions=ALLOWED_EXTENSIONS,
            max_pages=self._settings.ingestion_max_pages,
            max_file_bytes=self._settings.ingestion_max_file_bytes,
        )

    def _run_pipeline(
        self, request: IngestionRequest, batch_id: str, token: str, expected_status: str
    ) -> IngestionOutcome:
        session = self._session_factory()
        try:
            context = self._execute_stages(request, batch_id)
            binding = self._resolve_model(session, request, context.fields)
            entries = self._normalize_and_validate(session, context.fields, binding)
            target_status = (
                STATUS_DONE if self._is_clean(binding, entries, context) else STATUS_REVIEWING
            )
            business_rows = self._build_rows(context, entries, binding)
            try:
                ok = self.commit_success(
                    session,
                    batch_id,
                    token,
                    expected_status=expected_status,
                    target_status=target_status,
                    business_rows=business_rows,
                )
            except SQLAlchemyError:
                # Business persistence itself failed: rollback the (unsaved) transaction,
                # then record ``failed`` through a fresh control transaction guarded by
                # token CAS. This is NOT the "control-write failed" recovery window
                # (that one opens only when even the failure recording itself errors).
                session.rollback()
                try:
                    self._record_failure(batch_id, token, STAGE_PERSIST, REASON_PERSIST_FAILED)
                except IngestionControlError:
                    raise
                return IngestionOutcome(
                    batch_id=batch_id,
                    status=STATUS_FAILED,
                    failed_stage=STAGE_PERSIST,
                    failure_reason=REASON_PERSIST_FAILED,
                )
            if not ok:
                return IngestionOutcome(
                    batch_id=batch_id, status=None, failure_reason=REASON_OWNERSHIP_LOST
                )
            return IngestionOutcome(batch_id=batch_id, status=target_status)
        except StageError as exc:
            session.rollback()
            self._record_failure(batch_id, token, exc.stage, exc.reason)
            return IngestionOutcome(
                batch_id=batch_id,
                status=STATUS_FAILED,
                failed_stage=exc.stage,
                failure_reason=exc.reason,
            )
        finally:
            session.close()

    def _execute_stages(self, request: IngestionRequest, batch_id: str) -> _StageContext:
        self._check_skips(request)
        bundle = self._validate_bundle(request)
        context = _StageContext(
            request=request,
            bundle=bundle,
            file_digest=bundle.file_digest(),
            batch_id=batch_id,
            slot_no=request.slot_no,
        )
        context = self._stage_load(context)
        context = self._stage_preprocess(context)
        context = self._stage_layout(context)
        context = self._stage_extract(context)
        return replace(context, fields=tuple(self._build_fields(context)))

    def _build_fields(self, context: _StageContext) -> list[ExtractedField]:
        """Map the provider results to ORIG-space domain fields (after layout is known)."""
        fields: list[ExtractedField] = []
        for result in context.tokens:
            layout_type = _at_1based(context.layouts, result.page_no) or LAYOUT_UNKNOWN
            width = self._page_dimension(context, result.page_no, "width")
            height = self._page_dimension(context, result.page_no, "height")
            fields.extend(
                map_tokens_to_fields(
                    result,
                    layout_type,
                    self._transform_resolver,
                    page_width=width,
                    page_height=height,
                )
            )
        return fields

    def _check_skips(self, request: IngestionRequest) -> None:
        for stage in request.skip_request:
            allowed, _ = self._can_skip(stage, request)
            if stage not in SKIP_ALLOW_LIST or not allowed:
                raise StageError(stage, REASON_ILLEGAL_SKIP, retryable=False)

    def _can_skip(self, stage: str, request: IngestionRequest) -> tuple[bool, str]:
        if stage == STAGE_PREPROCESS:
            if request.pages and all(
                page.dpi is not None and page.dpi >= DEFAULT_SKIP_DPI for page in request.pages
            ):
                return True, "dpi_above_threshold"
            return False, "dpi_below_threshold"
        if stage == STAGE_LAYOUT:
            if request.declared_layout is not None:
                return True, "declared_layout"
            return False, "layout_not_declared"
        return False, "not_in_allow_list"

    def _run_stage(self, stage: str, func: Callable[[], T]) -> T:
        attempts = self._max_stage_attempts if stage in STAGE_RETRY_ALLOW_LIST else 1
        last: StageError | None = None
        for _ in range(attempts):
            try:
                return func()
            except StageError as exc:
                if not exc.retryable:
                    raise
                last = exc
        assert last is not None
        raise last

    def _stage_load(self, context: _StageContext) -> _StageContext:
        def run() -> _StageContext:
            try:
                for page in context.bundle.pages:
                    self._storage.write_orig(
                        context.batch_id, context.slot_no, page.page_no, page.extension, page.data
                    )
            except StorageError as exc:
                reason = REASON_PATH_ESCAPE if "refused" in str(exc) else REASON_IO_ERROR
                raise StageError(STAGE_LOAD, reason, retryable=False) from exc
            return context

        return self._run_stage(STAGE_LOAD, run)

    def _stage_preprocess(self, context: _StageContext) -> _StageContext:
        request = context.request
        skip, _ = self._can_skip(STAGE_PREPROCESS, request)
        if skip and STAGE_PREPROCESS in request.skip_request:
            return replace(context, derived=tuple(None for _ in context.bundle.pages))
        params_digest = _params_digest({"op": "passthrough", "version": 1})
        artifacts: list[DerivedArtifact | None] = []
        for page in context.bundle.pages:
            # M3-a2 has no real image algorithm: the derived artifact is the same bytes
            # tagged with a params digest, stored once per (params_digest, output_digest).
            stored = self._storage.write_derived(
                context.batch_id,
                context.slot_no,
                page.page_no,
                page.extension,
                page.data,
                params_digest,
            )
            artifacts.append(
                DerivedArtifact(
                    rel_path=stored.rel_path,
                    output_digest=stored.content_digest,
                    params_digest=params_digest,
                    byte_size=stored.byte_size,
                )
            )
        return replace(context, derived=tuple(artifacts))

    def _stage_extract(self, context: _StageContext) -> _StageContext:
        def run() -> _StageContext:
            results: list[OcrResult] = []
            for page in context.bundle.pages:
                page_input = OcrPageInput(
                    page_no=page.page_no,
                    image_ref=self._image_ref(context, page.page_no),
                    width=self._page_dimension(context, page.page_no, "width"),
                    height=self._page_dimension(context, page.page_no, "height"),
                    dpi=self._page_dpi(context, page.page_no),
                )
                try:
                    if isinstance(self._provider, PageBytesOcrProvider):
                        result = self._provider.extract_bytes(page_input, page.data)
                    else:
                        result = self._provider.extract(page_input)
                except OcrInputError:
                    raise StageError(STAGE_EXTRACT, "ocr_input_invalid", retryable=False) from None
                results.append(result)
            return replace(context, tokens=tuple(results))

        return self._run_stage(STAGE_EXTRACT, run)

    def _stage_layout(self, context: _StageContext) -> _StageContext:
        """Resolve layout from page-bundle metadata only — never from OCR tokens.

        Legal skip: a trusted ``declared_layout`` broadcast to every page (scope §10.1).
        Otherwise each page's fixture-level ``layout_hint`` (page-level overrides the
        bundle-level hint); with neither, ``unknown`` (human review, never guessed).
        """
        request = context.request
        skip, _ = self._can_skip(STAGE_LAYOUT, request)
        declared = (
            request.declared_layout if (skip and STAGE_LAYOUT in request.skip_request) else None
        )

        def run() -> _StageContext:
            layouts = tuple(
                resolve_layout(
                    declared_layout=declared,
                    hint=self._layout_hint(context, page.page_no),
                )
                for page in context.bundle.pages
            )
            return replace(context, layouts=layouts)

        return self._run_stage(STAGE_LAYOUT, run)

    def _layout_hint(self, context: _StageContext, page_no: int) -> str | None:
        """Per-page hint, falling back to the bundle-level hint, else ``None``."""
        for page in context.request.pages:
            if page.page_no == page_no and page.layout_hint is not None:
                return page.layout_hint
        return context.request.layout_hint

    def _image_ref(self, context: _StageContext, page_no: int) -> str:
        for page in context.request.pages:
            if page.page_no == page_no:
                return page.image_ref
        return ""

    def _page_dimension(self, context: _StageContext, page_no: int, name: str) -> int:
        for page in context.request.pages:
            if page.page_no == page_no:
                return int(getattr(page, name))
        return 0

    def _page_dpi(self, context: _StageContext, page_no: int) -> int | None:
        for page in context.request.pages:
            if page.page_no == page_no:
                return page.dpi
        return None

    # -- resolve / normalize / validate ----------------------------------------------

    def _resolve_model(
        self, session: Session, request: IngestionRequest, fields: tuple[ExtractedField, ...]
    ) -> ModelBinding:
        model_text = _pick_model_text(fields)
        catalog = load_catalog(session)
        service = ModelRecognitionService.from_settings(self._settings, catalog)
        resolution = service.resolve(model_text, detection_date=request.detection_date)
        binding = self._bind_model(session, request, resolution)
        return self._apply_template_consumption(session, fields, binding)

    def _bind_model(
        self, session: Session, request: IngestionRequest, resolution: Resolution
    ) -> ModelBinding:
        evidence = _resolution_evidence(resolution, request)
        if resolution.state is not ResolutionState.AUTO or resolution.selected_model_id is None:
            return ModelBinding(
                state=resolution.state.value,
                model_id=None,
                model_code=resolution.selected_model_code,
                binding_basis=None,
                template_applied=False,
                guard=None,
                evidence=evidence,
            )
        guard = self._date_guard(session, request, resolution.selected_model_id)
        if guard is not None:
            return ModelBinding(
                state=resolution.state.value,
                model_id=None,
                model_code=resolution.selected_model_code,
                binding_basis=None,
                template_applied=False,
                guard=guard,
                evidence=evidence,
            )
        return ModelBinding(
            state=resolution.state.value,
            model_id=resolution.selected_model_id,
            model_code=resolution.selected_model_code,
            binding_basis=BINDING_BASIS_AUTO,
            template_applied=False,
            guard=None,
            evidence=evidence,
        )

    def _apply_template_consumption(
        self, session: Session, fields: tuple[ExtractedField, ...], binding: ModelBinding
    ) -> ModelBinding:
        """``model_template_applied`` is true only when every template row is actually
        consumed by a matching extracted field.

        Per T15 (v3.1.8 §6.2 / R2 返修):
        - a template row exists but no extracted field matches it ⇒ ``False``;
        - *any* template row left unmatched ⇒ ``False`` (forbidden by R2 to mark the
          whole batch as applied just because a single field name hit);
        - no template rows at all ⇒ ``False`` (and per-field rules fall back to
          ``not_validated``).

        ``rows`` therefore must be non-empty AND fully covered by the extracted
        field names. The ``any`` over the outer comprehension in earlier code was
        the R2 defect — it converted a single hit into "all applied".
        """
        if binding.model_id is None:
            return binding
        rows = session.scalars(
            select(ModelFieldTemplate).where(ModelFieldTemplate.model_id == binding.model_id)
        ).all()
        if not rows:
            return replace(binding, template_applied=False)
        matched_names = {field_obj.field_name for field_obj in fields if field_obj.field_name}
        consumed = all(row.field_name in matched_names for row in rows)
        return replace(binding, template_applied=consumed)

    def _date_guard(self, session: Session, request: IngestionRequest, model_id: str) -> str | None:
        """Independent re-check of the consumed model version (scope §6.4)."""
        if request.detection_date is None:
            # ``effective_from`` is NOT NULL, so an unknown date cannot be proven effective.
            return GUARD_DETECTION_DATE_REQUIRED
        master = session.get(ModelMaster, model_id)
        if master is None:
            return GUARD_MODEL_NOT_FOUND
        if master.status != "enabled":
            return GUARD_MODEL_DISABLED
        target = request.detection_date
        if master.effective_from is not None and master.effective_from > target:
            return GUARD_MODEL_NOT_EFFECTIVE
        if master.effective_to is not None and target > master.effective_to:
            return GUARD_MODEL_NOT_EFFECTIVE
        return None

    def _normalize_and_validate(
        self,
        session: Session,
        fields: tuple[ExtractedField, ...],
        binding: ModelBinding,
    ) -> tuple[ValidationEntry, ...]:
        normalized = tuple(self._normalize_field(field_obj) for field_obj in fields)
        # C1: ``seen_keys`` MUST be position-aligned with ``normalized``: the
        # index ``i`` of ``seen_keys`` corresponds to ``normalized[i]``. The
        # earlier implementation filtered out unnamed fields, which made the
        # two indices diverge and caused unnamed-then-unique to misfire as a
        # duplicate. We now keep the same length and use ``None`` as a sentinel
        # for unnamed positions — a None key never matches any tuple key, so
        # unnamed fields neither cross-wire into named fields nor fabricate
        # duplicates of themselves.
        seen_keys: list[tuple[int, str | None, int | None, str | None] | None] = [
            None
            if item.field_name is None
            else (item.page_no, item.group_key, item.record_no, item.field_name)
            for item in normalized
        ]
        # Per-field template rules (scope §6.2 / §11.5). When the binding points at a
        # known model we read the model's template rows and inject ``target_unit``
        # into the ValidationContext so dimension rules fire against the row's
        # declared contract. Range rules remain uninjectable on the frozen
        # ``model_field_template`` schema — that is the interface limitation
        # explicitly disclosed in 返修报告 §R2 / §10.
        #
        # C3: ``require_unit`` MUST NOT be derived from ``template.required``.
        # ``required`` is a "field is mandatory" policy (presence at record
        # level), not a "unit is mandatory" policy. The frozen schema has no
        # column expressing the latter, so the framework has no opinion —
        # ``require_unit`` stays ``None`` and the unit rule reports
        # ``not_validated``. We do not synthesise a unit-mandatory policy.
        template_rules: dict[str, ModelFieldTemplate] = {}
        if binding.model_id is not None:
            for row in session.scalars(
                select(ModelFieldTemplate).where(ModelFieldTemplate.model_id == binding.model_id)
            ):
                template_rules[row.field_name] = row
        entries: list[ValidationEntry] = []
        for own_idx, item in enumerate(normalized):
            # Position-aligned ``other_keys``: drop ONLY this entity's own slot.
            # Two identical entities on the same logical slot both still see
            # the other as a duplicate; unnamed fields see each other as
            # ``None`` keys (which the duplicate rule treats as no-op).
            other_keys = tuple(seen_keys[i] for i in range(len(seen_keys)) if i != own_idx)
            template = template_rules.get(item.field_name) if item.field_name else None
            target_unit = template.unit if template is not None else None
            context = ValidationContext(
                confidence_threshold=self._settings.ocr_confidence_threshold,
                seen_keys=other_keys,
                target_unit=target_unit,
                # C3: never inject ``require_unit`` from ``template.required``.
                require_unit=None,
            )
            # C2: per-field consumption — True iff THIS field has a matching
            # template row. Unnamed fields cannot consume a template (no name
            # to look up) and therefore stay False regardless of batch state.
            template_applied = template is not None
            entries.append(
                ValidationEntry(
                    item, validate_field(item, context), template_applied=template_applied
                )
            )
        return tuple(entries)

    @staticmethod
    def _normalize_field(field_obj: ExtractedField) -> ExtractedField:
        """Model-independent normalisation; text stays text, never a fake number.

        The parser's own review flags are *merged* with any geometric/suspension reasons
        already on the field (e.g. ``bbox_off_page``) so that a numeric parse never hides
        why a field was suspended — a locatable box is never fabricated back.
        """
        parsed = parse_numeric(field_obj.raw_text)
        is_numeric = (
            parsed.numeric.value is not None
            or parsed.numeric.unit is not None
            or parsed.numeric.qualifier is not Qualifier.NONE
            or parsed.numeric.uncertainty is not None
            or bool(parsed.suggestions)
        )
        reasons = tuple(dict.fromkeys((*field_obj.review_reasons, *parsed.reasons)))
        if not is_numeric:
            return replace(
                field_obj,
                numeric=None,
                needs_review=field_obj.needs_review,
                review_reasons=reasons,
                suggestions=(),
            )
        return replace(
            field_obj,
            numeric=parsed.numeric,
            needs_review=field_obj.needs_review or parsed.needs_review,
            review_reasons=reasons,
            suggestions=parsed.suggestions,
        )

    def _is_clean(
        self, binding: ModelBinding, entries: tuple[ValidationEntry, ...], context: _StageContext
    ) -> bool:
        """A batch reaches ``done`` only with a bound model, a consumed template and no
        field-level review item.

        ``not_validated`` is a *review* verdict on the field: the rule had no opinion
        (scope §11.5 — rules deferred to M4) and an honest clean verdict requires every
        rule that was injected from the template to have actually fired. Residual
        ``not_validated`` therefore forces ``reviewing`` / ``needs_review`` — that is
        why the ``test_t2a_happy_path_reaches_done`` test had to be re-cast as
        ``test_t2a_happy_path_is_reviewing_until_range_columns_exist`` (R2 返修 + 接口
        限制披露: ``model_field_template`` 在 v3.1.8 冻结的列集中没有
        ``range_min`` / ``range_max``，无法向 ``ValidationContext`` 注入范围规则).
        """
        if binding.model_id is None or not binding.template_applied:
            return False
        if any(layout == LAYOUT_UNKNOWN for layout in context.layouts):
            return False
        for entry in entries:
            if entry.field_obj.needs_review:
                return False
            if entry.validation.outcome is ValidationOutcome.ANOMALY:
                return False
            if entry.validation.not_validated:
                return False
        return True

    # -- persistence ------------------------------------------------------------------

    def _build_rows(
        self,
        context: _StageContext,
        entries: tuple[ValidationEntry, ...],
        binding: ModelBinding,
    ) -> list[object]:
        now = self._clock()
        document_id = uuid4().hex
        rows: list[object] = [
            ScanDocument(
                id=document_id,
                batch_id=context.batch_id,
                slot_no=context.slot_no,
                file_name=context.request.file_name,
                storage_prefix=self._storage.storage_prefix(context.batch_id, context.slot_no),
                mime=mime_for_extension(context.bundle.extension),
                extension=context.bundle.extension,
                byte_size=context.bundle.byte_size,
                page_count=context.bundle.page_count,
                digest=context.file_digest,
                created_at=now,
                updated_at=now,
            )
        ]
        page_ids: dict[int, str] = {}
        for page in context.bundle.pages:
            page_id = uuid4().hex
            page_ids[page.page_no] = page_id
            artifact = _at_1based(context.derived, page.page_no)
            layout_type = _at_1based(context.layouts, page.page_no) or LAYOUT_UNKNOWN
            rows.append(
                ScanPage(
                    id=page_id,
                    document_id=document_id,
                    page_no=page.page_no,
                    orig_path=self._storage.orig_rel_path(
                        context.batch_id, context.slot_no, page.page_no, page.extension
                    ),
                    page_digest=page_digest(page.data),
                    byte_size=page.byte_length,
                    derived_path=artifact.rel_path if artifact else None,
                    derived_digest=artifact.output_digest if artifact else None,
                    params_digest=artifact.params_digest if artifact else None,
                    dpi=self._page_dpi(context, page.page_no),
                    width=self._page_dimension(context, page.page_no, "width"),
                    height=self._page_dimension(context, page.page_no, "height"),
                    layout_type=layout_type,
                    preprocess_params=json.dumps(
                        {"skipped": artifact is None}
                        if artifact is None
                        else {"params_digest": artifact.params_digest}
                    ),
                    transform_ref=self._page_transform_ref(context, page.page_no),
                    created_at=now,
                    updated_at=now,
                )
            )
        for entry in entries:
            page_id = page_ids[entry.field_obj.page_no]
            rows.append(
                map_extracted_field(
                    entry.field_obj,
                    field_id=uuid4().hex,
                    page_id=page_id,
                    binding=binding,
                    validation=entry.validation,
                    # C2: per-field template consumption lives on the
                    # entry, not on the batch-level binding. Unmatched
                    # template rows now correctly leave their fields False.
                    template_applied=entry.template_applied,
                    now=now,
                )
            )
        return rows

    @staticmethod
    def _page_transform_ref(context: _StageContext, page_no: int) -> str:
        token = _at_1based(context.tokens, page_no)
        if token is None:
            return IDENTITY_REF
        return token.transform_ref or IDENTITY_REF

    # -- failure recording ------------------------------------------------------------

    def _record_failure(self, batch_id: str, token: str, stage: str, reason: str) -> None:
        session = self._session_factory()
        try:
            rows = self.cas_status(
                session,
                batch_id,
                token,
                expected=NON_TERMINAL_STATUSES,
                target_status=STATUS_FAILED,
                values={"failed_stage": stage, "failure_reason": reason},
            )
            if rows != 1:
                session.rollback()
                raise IngestionControlError(f"failure control write CAS missed for {batch_id}")
            session.commit()
        except SQLAlchemyError as exc:
            session.rollback()
            raise IngestionControlError("failure control write failed") from exc
        finally:
            session.close()


# -- box mapping (application helper) -------------------------------------------------


def map_provider_bbox(
    bbox: BBox,
    result: OcrResult,
    resolver: Callable[[str], Transform],
    *,
    page_width: int | None = None,
    page_height: int | None = None,
) -> BBox | None:
    """Map a provider box to ORIG space, or ``None`` when it cannot be located.

    Page dimensions (when positive) let a partially out-of-page box be clipped
    (``clipped=True``) and a fully out-of-page box be dropped (``None``); a box is never
    fabricated. A non-positive dimension means "unknown" and disables the page check.
    """
    if result.bbox_space is BBoxSpace.PROC and result.transform_ref is None:
        return None  # PROC boxes without a transform cannot be located in ORIG space
    transform = (
        Transform.identity()
        if result.bbox_space is BBoxSpace.ORIG
        else resolver(result.transform_ref or "")
    )
    width = page_width if page_width is not None and page_width > 0 else None
    height = page_height if page_height is not None and page_height > 0 else None
    return transform.apply_bbox(bbox, page_width=width, page_height=height)


# -- pure mapping ---------------------------------------------------------------------


def map_extracted_field(
    field_obj: ExtractedField,
    *,
    field_id: str,
    page_id: str,
    binding: ModelBinding,
    validation: ValidationResult,
    template_applied: bool,
    now: datetime,
) -> OrmExtractedField:
    """Map a domain :class:`ExtractedField` to an (unpersisted) ORM row.

    Pure: builds the row object only, never touches a session. Record ownership, both
    bounding boxes, provider evidence and numeric semantics are copied through without
    loss; review reasons combine the domain reasons with the validation outcome
    (``not_validated`` recorded as evidence, anomalies mark ``needs_review``).

    C2: ``template_applied`` is per-field — True iff this field had a matching
    template row. Previously the batch-level ``binding.template_applied`` was
    copied to every field, so a single matched row could mark all fields
    applied; we now write the actual per-field consumption.
    """
    numeric = field_obj.numeric
    reasons = list(field_obj.review_reasons)
    if validation.outcome is ValidationOutcome.ANOMALY:
        reasons.extend(anomaly.kind for anomaly in validation.anomalies)
    reasons.extend(f"not_validated:{item}" for item in validation.not_validated)
    # ``not_validated`` is a per-rule verdict of "the framework had no opinion"
    # (scope §11.5). It is recorded as evidence via ``review_reasons`` AND it
    # forces ``needs_review`` — a residual rule with no firing must not be
    # silently promoted to PASS.  M2's map_extracted_field previously only
    # promoted needs_review on ANOMALY; R2 返修 widens the trigger so the field
    # survives review even when the rule row was simply absent from the template.
    needs_review = (
        field_obj.needs_review
        or validation.outcome is ValidationOutcome.ANOMALY
        or bool(validation.not_validated)
    )

    bbox = field_obj.bbox
    provider_bbox = field_obj.provider_bbox_raw
    return OrmExtractedField(
        id=field_id,
        page_id=page_id,
        field_name=field_obj.field_name,
        raw_text=field_obj.raw_text,
        normalized_value=(
            str(numeric.value) if numeric is not None and numeric.value is not None else None
        ),
        unit=numeric.unit if numeric is not None else None,
        value_qualifier=(numeric.qualifier.value if numeric is not None else Qualifier.NONE.value),
        value_uncertainty=(
            str(numeric.uncertainty)
            if numeric is not None and numeric.uncertainty is not None
            else None
        ),
        uncertainty_invalid=(numeric.uncertainty_invalid if numeric is not None else False),
        confidence=field_obj.confidence,
        bbox_x=bbox.x if bbox else None,
        bbox_y=bbox.y if bbox else None,
        bbox_width=bbox.width if bbox else None,
        bbox_height=bbox.height if bbox else None,
        bbox_clipped=bbox.clipped if bbox else False,
        provider_bbox_raw_x=provider_bbox.x if provider_bbox else None,
        provider_bbox_raw_y=provider_bbox.y if provider_bbox else None,
        provider_bbox_raw_width=provider_bbox.width if provider_bbox else None,
        provider_bbox_raw_height=provider_bbox.height if provider_bbox else None,
        provider_bbox_space=field_obj.provider_bbox_space.value,
        transform_ref=field_obj.transform_ref,
        provider=field_obj.provider,
        provider_version=field_obj.provider_version,
        source=field_obj.source.value,
        group_key=field_obj.group_key,
        record_no=field_obj.record_no,
        row_no=field_obj.row_no,
        col_no=field_obj.col_no,
        needs_review=needs_review,
        review_reasons=json.dumps(reasons, ensure_ascii=False),
        anomalies=json.dumps([a.kind for a in field_obj.anomalies], ensure_ascii=False),
        suggestions=json.dumps([s.suggested for s in field_obj.suggestions], ensure_ascii=False),
        model_bound_id=binding.model_id,
        model_state=binding.state,
        model_binding_basis=binding.binding_basis,
        model_template_applied=template_applied,
        model_evidence=binding.evidence,
        model_guard=binding.guard,
        created_at=now,
        updated_at=now,
    )


# -- helpers --------------------------------------------------------------------------


def source_for_layout(layout_type: str) -> FieldSource:
    """Field-location source for a given layout type."""
    mapping = {
        "table": FieldSource.TABLE_CELL,
        "form": FieldSource.FORM_FIELD,
    }
    return mapping.get(layout_type, FieldSource.UNKNOWN)


def unresolved_ownership_field(field_obj: ExtractedField) -> ExtractedField:
    """Mark a field whose record ownership could not be resolved (caller helper)."""
    return replace(
        field_obj,
        needs_review=True,
        review_reasons=tuple(dict.fromkeys((*field_obj.review_reasons, REASON_UNRESOLVED_RECORD))),
    )


def _pick_model_text(fields: tuple[ExtractedField, ...]) -> str:
    """First field whose text looks like a model code (letters + digits + separators)."""
    for field_obj in fields:
        text = field_obj.raw_text.strip()
        if _MODEL_TEXT.match(text) and any(char.isdigit() for char in text):
            return text
    return ""


def _params_digest(params: dict[str, object]) -> str:
    from hashlib import sha256

    return sha256(json.dumps(params, sort_keys=True).encode("utf-8")).hexdigest()


def _resolution_evidence(resolution: Resolution, request: IngestionRequest) -> str:
    return json.dumps(
        {
            "state": resolution.state.value,
            "reason": resolution.reason,
            "selected_model_id": resolution.selected_model_id,
            "selected_model_code": resolution.selected_model_code,
            "effective_confidence": resolution.effective_confidence,
            "candidates": [
                {
                    "model_id": candidate.model_id,
                    "model_code": candidate.model_code,
                    "score": candidate.score,
                    "source": candidate.source.value,
                    "invalid_reason": candidate.invalid_reason,
                    "confirmed": candidate.confirmed,
                }
                for candidate in resolution.candidates
            ],
            "detection_date": (
                request.detection_date.isoformat() if request.detection_date is not None else None
            ),
            "detection_date_source": request.detection_date_source,
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def map_tokens_to_fields(
    result: OcrResult,
    layout_type: str,
    resolver: Callable[[str], Transform],
    *,
    page_width: int | None = None,
    page_height: int | None = None,
) -> list[ExtractedField]:
    """Turn one provider result into ORIG-space domain fields (fixture-level mapping).

    A field whose ORIG box cannot be located keeps its raw text and provider box and is
    suspended with a reason code — ``bbox_degenerate`` for a zero-area/non-finite box,
    ``bbox_off_page`` for a box that maps entirely outside the page. A locatable box is
    never fabricated.
    """
    source = source_for_layout(layout_type)
    fields: list[ExtractedField] = []
    for index, token in enumerate(result.tokens, start=1):
        provider_bbox = token.bbox
        orig_bbox = map_provider_bbox(
            provider_bbox, result, resolver, page_width=page_width, page_height=page_height
        )
        needs_review = False
        review_reasons: tuple[str, ...] = ()
        if orig_bbox is None and result.bbox_space is BBoxSpace.ORIG:
            # An ORIG-space box the page check could not locate: only a real defect is
            # reported (a truly degenerate provider box), never a fabricated box.
            if provider_bbox.is_degenerate():
                needs_review = True
                review_reasons = (REASON_BBOX_DEGENERATE,)
        elif orig_bbox is None:
            # A mapped-away box: degenerate provider box vs a box fully off the page.
            needs_review = True
            reason = (
                REASON_BBOX_DEGENERATE if provider_bbox.is_degenerate() else REASON_BBOX_OFF_PAGE
            )
            review_reasons = (reason,)
        fields.append(
            ExtractedField(
                page_no=result.page_no,
                raw_text=token.text,
                source=source,
                confidence=token.confidence,
                provider=result.provider,
                provider_version=result.provider_version,
                field_name=f"field_{index}",
                bbox=orig_bbox,
                provider_bbox_raw=provider_bbox,
                provider_bbox_space=result.bbox_space,
                transform_ref=result.transform_ref or IDENTITY_REF,
                needs_review=needs_review,
                review_reasons=review_reasons,
            )
        )
    return fields
