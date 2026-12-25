"""Persist the exact operator-approved preview without granting send permission."""

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from src.application.review_service import ReviewError, ReviewService, _batch, _snapshot, canonical
from src.application.review_wps_preview import ReviewWpsPreviewService
from src.infrastructure.db.review_tables import HumanReview, HumanWpsPlan


def _latest(session: Session, batch_id: str) -> HumanWpsPlan | None:
    return session.scalars(
        select(HumanWpsPlan)
        .where(HumanWpsPlan.batch_id == batch_id)
        .order_by(HumanWpsPlan.id.desc())
        .limit(1)
    ).first()


def _receipt(row: HumanWpsPlan, view: dict[str, Any]) -> dict[str, Any]:
    return {
        "plan_id": row.id,
        "plan_digest": row.plan_digest,
        "review_digest": row.review_digest,
        "status": "current"
        if view["data_confirmed"] and row.review_digest == view["digest"]
        else "stale_review",
        "actor": row.actor,
        "trace_id": row.trace_id,
        "previous_plan_id": row.previous_plan_id,
        "confirmed_at": row.created_at.isoformat(),
        "plan": json.loads(row.payload),
        "execution_eligible": False,
        "quality_release": False,
    }


class ReviewWpsPlanService:
    def __init__(self, factory: sessionmaker[Session], review: ReviewService):
        self.factory, self.review = factory, review

    def current(self, *, batch_id: str, actor: str) -> dict[str, Any] | None:
        with self.factory() as session:
            batch = _batch(session, batch_id, actor)
            view = _snapshot(session, batch, session.get(HumanReview, batch_id))
            latest = _latest(session, batch_id)
            return _receipt(latest, view) if latest else None

    def confirm(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        expected_digest: str,
        field_columns: dict[str, str],
        expected_plan_digest: str,
        expected_previous_plan_id: int | None,
        acknowledged: bool,
    ) -> dict[str, Any]:
        if acknowledged is not True:
            raise ReviewError("WPS_PLAN_ACKNOWLEDGEMENT_REQUIRED", 422)
        if not actor or len(actor) > 256 or not trace_id or len(trace_id) > 64:
            raise ReviewError("INVALID_AUDIT_IDENTITY", 422)
        plan = ReviewWpsPreviewService(self.review).preview(
            batch_id=batch_id,
            actor=actor,
            expected_revision=expected_revision,
            expected_digest=expected_digest,
            field_columns=field_columns,
        )
        if plan["plan_digest"] != expected_plan_digest:
            raise ReviewError("WPS_PLAN_DIGEST_CHANGED")
        if not plan["mapping_complete"]:
            raise ReviewError("WPS_PLAN_MAPPING_INCOMPLETE")
        with self.factory.begin() as session:
            batch = _batch(session, batch_id, actor)
            # Use the existing review write lock to serialize plan choices and edits.
            # The review itself is unchanged: this separate append-only row is the audit.
            state = ReviewService._claim(session, batch_id, expected_revision)
            view = _snapshot(session, batch, state)
            if view["digest"] != expected_digest or not view["data_confirmed"]:
                raise ReviewError("REVIEW_DIGEST_CHANGED")
            previous = _latest(session, batch_id)
            if (
                previous
                and previous.plan_digest == expected_plan_digest
                and previous.review_digest == expected_digest
            ):
                if expected_previous_plan_id in {previous.id, previous.previous_plan_id}:
                    return _receipt(previous, view)
                raise ReviewError("WPS_PLAN_CHANGED")
            if (previous.id if previous else None) != expected_previous_plan_id:
                raise ReviewError("WPS_PLAN_CHANGED")
            row = HumanWpsPlan(
                batch_id=batch_id,
                review_digest=expected_digest,
                plan_digest=expected_plan_digest,
                payload=canonical(plan),
                previous_plan_id=previous.id if previous else None,
                actor=actor,
                trace_id=trace_id,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
            session.add(row)
            session.flush()
            return _receipt(row, view)
