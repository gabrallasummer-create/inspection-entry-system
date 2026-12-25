"""Append audit facts in the caller's transaction and query tenant-scoped evidence."""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from src.application.review_judgment import review_judgment_policy
from src.application.wps_login import COMPANY_ID
from src.domain.extraction.types import Qualifier
from src.domain.extraction.units import canonical_unit
from src.infrastructure.db.audit_tables import AuditLog, AuditSummary
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.observability import trace_id_context


class AuditEvent(StrEnum):
    LOGIN = "login"
    MODEL_CONFIRM = "model_confirm"
    FIELD_EDIT = "field_edit"
    JUDGMENT_RECALC = "judgment_recalc"
    WPS_WRITEBACK = "wps_writeback"
    ALERT_PUSH = "alert_push"


# Payloads are scalar projections of known business fields. In particular login
# accepts one server-defined action and never copies an OAuth or session object.
_SUMMARY_KEYS: dict[AuditEvent, frozenset[str]] = {
    AuditEvent.LOGIN: frozenset({"action"}),
    AuditEvent.MODEL_CONFIRM: frozenset({"model_id", "revision"}),
    AuditEvent.FIELD_EDIT: frozenset(
        {
            "revision",
            "edited_by_human",
            "normalized_value",
            "unit",
            "qualifier",
            "uncertainty",
        }
    ),
    AuditEvent.JUDGMENT_RECALC: frozenset(
        {"run_id", "status", "record_count", "reused", "blocked_code"}
    ),
    AuditEvent.WPS_WRITEBACK: frozenset(
        {"mode", "status", "operation_key", "write_calls", "readback_verified"}
    ),
    AuditEvent.ALERT_PUSH: frozenset({"mode", "status", "alert_key"}),
}


_AUDIT_UNITS = review_judgment_policy().unit_table
_QUALIFIERS = frozenset(qualifier.value for qualifier in Qualifier)
_NUMBER = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?")


def _summary(event: AuditEvent, values: Mapping[str, object] | None) -> AuditSummary:
    if values is None:
        return {}
    payload: AuditSummary = {}
    for key in _SUMMARY_KEYS[event]:
        value = values.get(key)
        if key in values and (value is None or isinstance(value, (str, int, bool))):
            payload[key] = value
    if event == AuditEvent.LOGIN:
        return (
            {"action": value}
            if (value := payload.get("action")) in ("signed_in", "signed_out")
            else {}
        )
    if event == AuditEvent.FIELD_EDIT:
        for key in ("normalized_value", "uncertainty"):
            value = payload.get(key)
            if value is not None and (
                not isinstance(value, str) or len(value) > 512 or _NUMBER.fullmatch(value) is None
            ):
                payload[key] = "[redacted]"
        unit = payload.get("unit")
        if unit is not None:
            payload["unit"] = (
                unit
                if isinstance(unit, str)
                and len(unit) <= 32
                and canonical_unit(unit, _AUDIT_UNITS) is not None
                else "[redacted]"
            )
        if payload.get("qualifier") not in _QUALIFIERS:
            payload.pop("qualifier", None)
    return payload


class AuditService:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    @staticmethod
    def append(
        session: Session,
        *,
        event: AuditEvent,
        resource_type: str,
        resource_id: str,
        actor: str | None = None,
        company_id: str = COMPANY_ID,
        batch: ScanBatch | None = None,
        before: Mapping[str, object] | None = None,
        after: Mapping[str, object] | None = None,
        trace_id: str | None = None,
    ) -> None:
        """Stage a fact. Offline jobs have a system actor and retain the batch's ownership."""
        if batch is not None and actor is not None and actor != batch.owner_user_id:
            raise ValueError("audit actor does not own the batch")
        trace = trace_id or trace_id_context.get()
        session.add(
            AuditLog(
                id=uuid4().hex,
                event_type=event.value,
                company_id=company_id,
                actor=actor if actor is not None else "system",
                owner_user_id=batch.owner_user_id if batch is not None else actor,
                batch_id=batch.id if batch is not None else None,
                resource_type=resource_type,
                resource_id=resource_id,
                before=_summary(event, before),
                after=_summary(event, after),
                trace_id=uuid4().hex if trace == "-" else trace,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )

    def identity_event(self, company_id: str, actor: str, action: str) -> None:
        with self._factory.begin() as session:
            self.append(
                session,
                event=AuditEvent.LOGIN,
                company_id=company_id,
                actor=actor,
                resource_type="user",
                resource_id=actor,
                after={"action": action},
            )

    def batch_event(
        self,
        *,
        event: AuditEvent,
        batch_id: str,
        actor: str | None = None,
        after: Mapping[str, object],
        trace_id: str | None = None,
    ) -> None:
        with self._factory.begin() as session:
            batch = session.get(ScanBatch, batch_id)
            if batch is None:
                raise RuntimeError("audit batch is unavailable")
            self.append(
                session,
                event=event,
                batch=batch,
                resource_type="batch",
                resource_id=batch_id,
                actor=actor,
                after=after,
                trace_id=trace_id,
            )

    def list_events(
        self,
        *,
        company_id: str,
        owner_user_id: str | None,
        event: AuditEvent | None = None,
        resource_id: str | None = None,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[AuditLog]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("invalid audit pagination")
        for bound in (from_time, to_time):
            if bound is not None and bound.utcoffset() is None:
                raise ValueError("audit time bounds require a time zone")
        if from_time is not None and to_time is not None and from_time >= to_time:
            raise ValueError("invalid audit time range")
        query = select(AuditLog).where(AuditLog.company_id == company_id)
        if owner_user_id is not None:
            current_owner = (
                select(ScanBatch.id)
                .where(ScanBatch.id == AuditLog.batch_id, ScanBatch.owner_user_id == owner_user_id)
                .exists()
            )
            query = query.where(
                AuditLog.owner_user_id == owner_user_id,
                or_(AuditLog.batch_id.is_(None), current_owner),
            )
        if event is not None:
            query = query.where(AuditLog.event_type == event.value)
        if resource_id is not None:
            query = query.where(AuditLog.resource_id == resource_id)
        if from_time is not None:
            query = query.where(
                AuditLog.created_at >= from_time.astimezone(UTC).replace(tzinfo=None)
            )
        if to_time is not None:
            query = query.where(AuditLog.created_at < to_time.astimezone(UTC).replace(tzinfo=None))
        with self._factory() as session:
            return list(
                session.scalars(
                    query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            )
