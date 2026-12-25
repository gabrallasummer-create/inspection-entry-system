"""Validate a latest audited WPS plan at one SQLite transaction boundary.

This module never grants send authority or talks to WPS. The result is a
point-in-time observation; a future sender must bind and recheck it at its own
claim/send boundary. Integrity checks are not protection against an attacker
who controls all database rows and the application code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from src.application.review_service import ReviewError, _batch, _snapshot, canonical
from src.application.review_wps_plan import _latest
from src.application.review_wps_preview import ReviewWpsPreviewService
from src.infrastructure.db.review_tables import HumanReview

_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class BoundPlan:
    plan_id: int
    plan_digest: str
    review_digest: str
    # An immutable canonical snapshot, not a ready-to-send WPS request.
    plan_json: str
    execution_eligible: bool = False
    quality_release: bool = False


def validate_current_plan(
    factory: sessionmaker[Session],
    *,
    batch_id: str,
    actor: str,
    expected_revision: int,
    expected_digest: str,
    expected_plan_id: int,
    expected_plan_digest: str,
    field_columns: dict[str, str],
) -> BoundPlan:
    """Recompute and bind the latest saved plan while blocking concurrent SQLite writers.

    This function opens a fresh session. Unsupported engines are rejected rather
    than pretending row locks also protect model/standard rows and phantoms.
    """
    if (
        type(expected_revision) is not int
        or expected_revision < 0
        or type(expected_plan_id) is not int
        or expected_plan_id <= 0
        or not isinstance(expected_digest, str)
        or not _DIGEST.fullmatch(expected_digest)
        or not isinstance(expected_plan_digest, str)
        or not _DIGEST.fullmatch(expected_plan_digest)
        or type(field_columns) is not dict
        or any(type(k) is not str or type(v) is not str for k, v in field_columns.items())
    ):
        raise ReviewError("INVALID_WPS_PLAN_BINDING", 422)
    field_columns = dict(field_columns)
    with factory() as session:
        connection = session.connection()
        if connection.dialect.name != "sqlite":
            raise ReviewError("WPS_PLAN_BINDING_DATABASE_UNSUPPORTED")
        # Must be the first database statement on a fresh transaction. SQLite's
        # reserved write lock prevents changes to review, plans and standard
        # context until this snapshot has been recomputed and compared.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        batch = _batch(session, batch_id, actor)
        state = session.get(HumanReview, batch_id)
        view = _snapshot(session, batch, state)
        if (
            state is None
            or not view["data_confirmed"]
            or view["revision"] != expected_revision
            or view["digest"] != expected_digest
        ):
            raise ReviewError("REVIEW_DIGEST_CHANGED")
        plan = _latest(session, batch_id)
        if plan is None or plan.id != expected_plan_id:
            raise ReviewError("WPS_PLAN_CHANGED")
        if (
            plan.actor != actor
            or plan.review_digest != expected_digest
            or plan.plan_digest != expected_plan_digest
        ):
            raise ReviewError("WPS_PLAN_BINDING_MISMATCH")
        recomputed = ReviewWpsPreviewService.from_snapshot(
            view=view,
            batch_id=batch_id,
            expected_revision=expected_revision,
            expected_digest=expected_digest,
            field_columns=field_columns,
        )
        if (
            not recomputed["mapping_complete"]
            or recomputed["plan_digest"] != expected_plan_digest
            or plan.payload != canonical(recomputed)
        ):
            raise ReviewError("WPS_PLAN_BINDING_MISMATCH")
        return BoundPlan(
            plan_id=plan.id,
            plan_digest=plan.plan_digest,
            review_digest=plan.review_digest,
            plan_json=plan.payload,
        )
