"""Read side of the M4-a2 judgment access layer (scope §9.3 / §10.3 / §10.4).

Scope: ``docs/reports/M4-a2-WorkBuddy实施范围.md`` §9 (two columns reach the application
layer) and §10.3 / §10.4 (the two persisted judgment tables).

Guarantees enforced here:

* **nothing is written** — this module only issues SELECTs. Every method opens its own
  session and closes it in a ``finally`` block, on the success path and on the exception
  path alike (``evidence_query_service.py:335-340`` is the precedent; no ``with``);
* **the two columns stay two columns** — ``quality_status`` (the objective fact) and
  ``workflow_status`` (the disposition) are read, carried and returned side by side. No
  synthesised ``status`` and no ``fail_pending``-shaped folding exists anywhere here;
* **the batch roll-up is not re-implemented** — it is recomputed with the sealed kernel's
  ``rollup_batch`` (§9.1 "不要重算" / §9.2 "可由记录级聚合复现"), so an empty batch rolls
  up to ``NOT_JUDGED`` / ``NOT_JUDGED`` instead of a silent ``PASS``, and
  ``FAIL + PENDING_REVIEW`` stays reachable (D-9);
* **a batch without any judgment row is not a missing batch** — :meth:`get` answers
  ``None`` only when ``scan_batch`` has no such row; a batch that exists but has not been
  judged yet answers a view whose two columns are ``not_judged`` and whose ``records`` is
  empty. Turning that into a 404 is the router's job, never this module's;
* **the current result is pointed at, never picked by sorting** (首轮返修 P1-5). A batch can
  carry the rows of several runs — an old ``spec_version``, an old policy, a run that was
  blocked. :meth:`get` rolls up **the run whose ``is_current`` is True** and nothing else;
  the older runs stay readable through :meth:`get_run`. There is no "order by finished_at
  and take the last one" anywhere: that would make "current" a ranking, which is exactly
  what the review refuses;
* every Decimal keeps its text form: all ``judgment_item`` audit columns are stored and
  returned as ``str`` (§10.4 "Decimal 一律 Text"), never parsed into ``float``;
* **no pydantic** — the service emits frozen dataclass views; the view → response
  conversion lives in the router (``evidence_query_service`` is the precedent).
"""

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session, sessionmaker

from src.domain.judgment.engine import RecordJudgment, rollup_batch
from src.domain.judgment.types import QualityStatus, WorkflowStatus
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import (
    RUN_STATUS_OK,
    JudgmentItem,
    JudgmentRecord,
    JudgmentRun,
)

if TYPE_CHECKING:
    from src.application.judgment_diff import RunDifference


@dataclass(frozen=True, slots=True)
class JudgmentItemView:
    """One item-level verdict, as recorded (§10.4). Decimals stay text."""

    spec_item_id: str
    spec_version: str
    policy_version: str
    standard_kind: str
    compare_target: str
    judgment_type: str
    is_ctq: bool
    # Rule-layer verdict: one of pass / fail / indeterminate / not_judged.
    status: str
    measured: str | None
    measured_low: str | None
    measured_high: str | None
    measured_low_closed: bool
    measured_high_closed: bool
    allowed_low: str | None
    allowed_high: str | None
    allowed_low_closed: bool
    allowed_high_closed: bool
    nominal: str | None
    deviation: str | None
    usl: str | None
    lsl: str | None
    exception_type: str | None
    severity: str
    reason_code: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class JudgmentRunView:
    """One judgment run, as recorded (首轮返修新增的 ``judgment_run``).

    The two columns are **not** here: a run carries the *facts of the invocation*
    (which version, which policy, which input, blocked or not, how many rows it wrote),
    while the verdict is carried by its ``judgment_record`` rows. Keeping them apart is
    what makes a blocked run representable at all — a run with no verdict is still a run.
    """

    run_id: str
    batch_id: str
    # None when the run was blocked before a version could be selected.
    spec_version: str | None
    policy_version: str
    input_digest: str
    status: str
    blocked_code: str | None
    blocked_detail: str | None
    record_count: int
    is_current: bool
    started_at: datetime
    finished_at: datetime


@dataclass(frozen=True, slots=True)
class JudgmentRecordView:
    """One record-level verdict: the two columns plus the item rows behind them."""

    record_key: str
    run_id: str
    spec_version: str
    policy_version: str
    # The two columns, side by side and never derived from one another.
    quality_status: str
    workflow_status: str
    duplicate: bool
    ctq_veto: bool
    reason_code: str | None
    reason: str
    items: tuple[JudgmentItemView, ...]


@dataclass(frozen=True, slots=True)
class BatchJudgmentView:
    """Batch roll-up. ``None`` is never used for "judged but empty" — see :meth:`get`."""

    batch_id: str
    quality_status: str
    workflow_status: str
    ctq_veto: bool
    reason_code: str | None
    reason: str
    records: tuple[JudgmentRecordView, ...]


@dataclass(frozen=True, slots=True)
class JudgmentAlertCandidate:
    run_id: str
    alert_key: str
    trigger: Literal["ctq_failed", "batch_failed"]
    failed_records: int
    ctq_failed_records: int
    duplicate_records: int


@dataclass(frozen=True, slots=True)
class JudgmentAlertPreview:
    batch_id: str
    status: Literal["candidate", "no_failure", "unavailable"]
    candidate: JudgmentAlertCandidate | None = None


# Recorded status text back into the sealed enums. A value outside the literals is
# corruption in the row: NOT_JUDGED is the only reading that cannot become a release.
_QUALITY_BY_VALUE: dict[str, QualityStatus] = {item.value: item for item in QualityStatus}
_WORKFLOW_BY_VALUE: dict[str, WorkflowStatus] = {item.value: item for item in WorkflowStatus}


def status_value(status: QualityStatus | WorkflowStatus) -> str:
    """Fold a sealed enum into its ``str`` value (``evidence_query_service.py:154`` precedent).

    ``QualityStatus`` / ``WorkflowStatus`` deliberately do not inherit ``str``, so neither
    an application view nor a response model ever carries the enum itself.
    """
    return str(status.value)


def _quality(value: str) -> QualityStatus:
    return _QUALITY_BY_VALUE.get(value, QualityStatus.NOT_JUDGED)


def _workflow(value: str) -> WorkflowStatus:
    return _WORKFLOW_BY_VALUE.get(value, WorkflowStatus.NOT_JUDGED)


def _item_view(row: JudgmentItem) -> JudgmentItemView:
    return JudgmentItemView(
        spec_item_id=row.spec_item_id,
        spec_version=row.spec_version,
        policy_version=row.policy_version,
        standard_kind=row.standard_kind,
        compare_target=row.compare_target,
        judgment_type=row.judgment_type,
        is_ctq=row.is_ctq,
        status=row.status,
        measured=row.measured,
        measured_low=row.measured_low,
        measured_high=row.measured_high,
        measured_low_closed=row.measured_low_closed,
        measured_high_closed=row.measured_high_closed,
        allowed_low=row.allowed_low,
        allowed_high=row.allowed_high,
        allowed_low_closed=row.allowed_low_closed,
        allowed_high_closed=row.allowed_high_closed,
        nominal=row.nominal,
        deviation=row.deviation,
        usl=row.usl,
        lsl=row.lsl,
        exception_type=row.exception_type,
        severity=row.severity,
        reason_code=row.reason_code,
        reason=row.reason,
    )


def _items_by_record(
    session: Session, record_ids: tuple[str, ...]
) -> dict[str, tuple[JudgmentItemView, ...]]:
    """``record_id -> items`` in one read, ordered by ``id`` (scope §17.10: no paging)."""
    grouped: dict[str, list[JudgmentItemView]] = {}
    if not record_ids:
        return {}
    rows = session.scalars(
        select(JudgmentItem).where(JudgmentItem.record_id.in_(record_ids)).order_by(JudgmentItem.id)
    ).all()
    for row in rows:
        grouped.setdefault(row.record_id, []).append(_item_view(row))
    return {key: tuple(value) for key, value in grouped.items()}


def _record_view(row: JudgmentRecord, items: tuple[JudgmentItemView, ...]) -> JudgmentRecordView:
    return JudgmentRecordView(
        record_key=row.record_key,
        run_id=row.run_id,
        spec_version=row.spec_version,
        policy_version=row.policy_version,
        quality_status=row.quality_status,
        workflow_status=row.workflow_status,
        duplicate=row.duplicate,
        ctq_veto=row.ctq_veto,
        reason_code=row.reason_code,
        reason=row.reason,
        items=items,
    )


def _rollup_input(view: JudgmentRecordView) -> RecordJudgment:
    """Project a persisted record onto the kernel's roll-up input.

    ``rollup_batch`` reads exactly these six fields; the item level is **not** re-fed into
    the kernel on purpose. The record-level two columns were decided at write time and
    re-deriving them here from a partial item set would silently replace a recorded
    disposition (``duplicate_record``, say) with whatever the surviving items happen to
    imply — which is the P1-7 defect the kernel comments warn about.
    """
    return RecordJudgment(
        quality_status=_quality(view.quality_status),
        workflow_status=_workflow(view.workflow_status),
        judgments=(),
        ctq_veto=view.ctq_veto,
        reason_code=view.reason_code,
        reason=view.reason,
    )


def _run_view(row: JudgmentRun) -> JudgmentRunView:
    return JudgmentRunView(
        run_id=row.id,
        batch_id=row.batch_id,
        spec_version=row.spec_version,
        policy_version=row.policy_version,
        input_digest=row.input_digest,
        status=row.status,
        blocked_code=row.blocked_code,
        blocked_detail=row.blocked_detail,
        record_count=int(row.record_count),
        is_current=bool(row.is_current),
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _records_of_run(session: Session, batch_id: str, run_id: str) -> tuple[JudgmentRecordView, ...]:
    """Every record row **of one run**, in the stable order (scope §17.10: no paging).

    The filter is ``(batch_id, run_id)`` — not ``batch_id`` alone. That pair is the whole
    point of the rework: a batch holds the rows of every run it ever had, and only the
    ``run_id`` says which of them belong together.
    """
    rows = session.scalars(
        select(JudgmentRecord)
        .where(JudgmentRecord.batch_id == batch_id, JudgmentRecord.run_id == run_id)
        .order_by(JudgmentRecord.record_key, JudgmentRecord.id)
    ).all()
    records = tuple(rows)
    items = _items_by_record(session, tuple(row.id for row in records))
    return tuple(_record_view(row, items.get(row.id, ())) for row in records)


def _batch_view(batch_id: str, records: tuple[JudgmentRecordView, ...]) -> BatchJudgmentView:
    """Aggregate with the sealed kernel: empty ⇒ ``NOT_JUDGED``, never ``PASS`` (§8)."""
    rolled = rollup_batch(tuple(_rollup_input(record) for record in records))
    return BatchJudgmentView(
        batch_id=batch_id,
        quality_status=status_value(rolled.quality_status),
        workflow_status=status_value(rolled.workflow_status),
        ctq_veto=rolled.ctq_veto,
        reason_code=rolled.reason_code,
        reason=rolled.reason,
        records=records,
    )


class JudgmentQueryService:
    """Read-only query side of the judgment unit: SELECTs only, one session per call."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def _view_for_run(self, session: Session, batch_id: str, run: JudgmentRun) -> BatchJudgmentView:
        return _batch_view(batch_id, _records_of_run(session, batch_id, run.id))

    def get(self, batch_id: str) -> BatchJudgmentView | None:
        """Roll-up of the **current** run of ``batch_id``; ``None`` when the batch is gone.

        A batch that exists but has no current run — never judged, or judged only by runs
        that were later superseded — is *not* ``None``: it answers two ``not_judged``
        columns and an empty ``records`` (scope §8 / §19 #8). The verdict of an older run
        is still reachable through :meth:`get_run`; it just is not "the current result".

        The current run is found by the ``is_current`` pointer, which is a fact written by
        the write side, not a ranking computed here.
        """
        session = self._session_factory()
        try:
            if session.get(ScanBatch, batch_id) is None:
                return None
            run = self._current_run(session, batch_id)
            if run is None:
                # No current run ⇒ no current result. Two `not_judged` columns, never a
                # fallback to "the newest run" — picking one by ordering would turn
                # "current" into a ranking, which is what the review refuses.
                return _batch_view(batch_id, ())
            return self._view_for_run(session, batch_id, run)
        finally:
            session.close()

    def preview_alert(self, batch_id: str) -> JudgmentAlertPreview:
        """Preview one alert for a complete current verdict, using persisted roll-up facts."""
        record = JudgmentRecord
        run = JudgmentRun
        failed = record.quality_status == QualityStatus.FAIL.value
        belongs = and_(
            record.spec_version == run.spec_version,
            record.policy_version == run.policy_version,
            record.input_digest == run.input_digest,
        )
        stmt = (
            select(
                run.id,
                run.status,
                run.spec_version,
                run.policy_version,
                run.input_digest,
                run.record_count,
                func.count(record.id).label("rows_found"),
                func.count(func.distinct(record.record_key)).label("unique_records"),
                func.count(case((belongs, 1))).label("matching_records"),
                func.count(case((failed, 1))).label("failed_records"),
                func.count(case((and_(failed, record.ctq_veto.is_(True)), 1))).label(
                    "ctq_failed_records"
                ),
                func.count(case((record.duplicate.is_(True), 1))).label("duplicate_records"),
                func.count(
                    case((record.quality_status.in_([status.value for status in QualityStatus]), 1))
                ).label("known_records"),
            )
            .select_from(run)
            .outerjoin(record, and_(record.batch_id == run.batch_id, record.run_id == run.id))
            .where(run.batch_id == batch_id, run.is_current.is_(True))
            .group_by(
                run.id,
                run.status,
                run.spec_version,
                run.policy_version,
                run.input_digest,
                run.record_count,
            )
            .limit(2)
        )
        with self._session_factory() as session, session.no_autoflush:
            rows = session.execute(stmt).all()
        if len(rows) != 1:
            return JudgmentAlertPreview(batch_id, "unavailable")
        [result] = rows
        if (
            result.status != RUN_STATUS_OK
            or not result.spec_version
            or not result.policy_version
            or not result.input_digest
            or not 0
            < result.record_count
            == result.rows_found
            == result.unique_records
            == result.matching_records
            == result.known_records
        ):
            return JudgmentAlertPreview(batch_id, "unavailable")
        if result.failed_records == 0:
            return JudgmentAlertPreview(batch_id, "no_failure")

        # run_id is retained when the judgment service reuses the same saved verdict.
        identity = json.dumps(["x20-judgment-alert-v1", batch_id, result.id], separators=(",", ":"))
        return JudgmentAlertPreview(
            batch_id,
            "candidate",
            JudgmentAlertCandidate(
                result.id,
                sha256(identity.encode("utf-8")).hexdigest(),
                "ctq_failed" if result.ctq_failed_records else "batch_failed",
                result.failed_records,
                result.ctq_failed_records,
                result.duplicate_records,
            ),
        )

    def get_run(self, batch_id: str, run_id: str) -> BatchJudgmentView | None:
        """Roll-up of **one named run**; ``None`` when that run (or the batch) is unknown.

        This is the read side of "history stays readable": an old run keeps its own rows
        and can be inspected without them leaking into :meth:`get`.

        A blocked run answers an empty roll-up (two ``not_judged`` columns, no records) —
        it exists, it simply produced nothing.
        """
        session = self._session_factory()
        try:
            if session.get(ScanBatch, batch_id) is None:
                return None
            run = session.get(JudgmentRun, run_id)
            # The run_id alone is not enough: it must belong to *this* batch. Without the
            # second check a token from another batch would answer that batch's numbers.
            if run is None or run.batch_id != batch_id:
                return None
            return self._view_for_run(session, batch_id, run)
        finally:
            session.close()

    def list_runs(self, batch_id: str) -> tuple[JudgmentRunView, ...]:
        """Every run of a batch, oldest first (the history list). Empty for no runs.

        Ordering by ``finished_at`` is *presentation* here: this method answers all runs
        and the caller picks. It is never used to decide which one is current —
        ``is_current`` is carried in each view so the client can see the pointer itself.
        """
        session = self._session_factory()
        try:
            rows = session.scalars(
                select(JudgmentRun)
                .where(JudgmentRun.batch_id == batch_id)
                .order_by(JudgmentRun.finished_at, JudgmentRun.id)
            ).all()
            return tuple(_run_view(row) for row in rows)
        finally:
            session.close()

    def diff_runs(
        self, *, batch_id: str, from_run_id: str, to_run_id: str
    ) -> "RunDifference | None":
        """Compare immutable stored run snapshots; never rejudge or write history."""
        from src.application.judgment_diff import diff_runs

        return diff_runs(
            self._session_factory,
            batch_id=batch_id,
            from_run_id=from_run_id,
            to_run_id=to_run_id,
        )

    @staticmethod
    def _current_run(session: Session, batch_id: str) -> JudgmentRun | None:
        """The batch's current run, by the explicit pointer.

        At most one row per batch may carry ``is_current=True`` (the write side keeps that
        invariant). The ``order_by`` below is a tie-break for the *illegal* case of two
        True rows so the answer stays deterministic; it is not how "current" is chosen.
        """
        return session.scalars(
            select(JudgmentRun)
            .where(JudgmentRun.batch_id == batch_id, JudgmentRun.is_current.is_(True))
            .order_by(JudgmentRun.finished_at, JudgmentRun.id)
            .limit(1)
        ).first()
