"""Transactional human edits; immutable OCR evidence and quality history survive."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.application.audit_service import AuditEvent, AuditService
from src.domain.extraction.parsers import parse_numeric
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.judgment_tables import JudgmentRun, SpecItem, SpecVersion
from src.infrastructure.db.model_tables import ModelMaster
from src.infrastructure.db.review_tables import HumanReview, HumanReviewAudit

REVIEW_SHEETS = (
    "示例DEMO-A-500",
    "示例DEMO-A-350",
    "示例DEMO-B-500",
    "示例DEMO-B-450",
)


class ReviewError(Exception):
    def __init__(self, code: str, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


def canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _fields(session: Session, batch_id: str) -> list[ExtractedField]:
    return list(
        session.scalars(
            select(ExtractedField)
            .join(ScanPage, ExtractedField.page_id == ScanPage.id)
            .join(ScanDocument, ScanPage.document_id == ScanDocument.id)
            .where(ScanDocument.batch_id == batch_id)
            .order_by(ScanPage.page_no, ExtractedField.id)
        )
    )


def _batch(session: Session, batch_id: str, actor: str) -> ScanBatch:
    row = session.get(ScanBatch, batch_id)
    if row is None or not actor or row.owner_user_id != actor:
        raise ReviewError("BATCH_NOT_FOUND", 404)
    if row.status not in {"done", "reviewing"}:
        raise ReviewError("BATCH_NOT_REVIEWABLE")
    return row


def _missing_result(field: ExtractedField) -> bool:
    if (
        field.normalized_value is not None
        or field.value_qualifier != "none"
        or field.value_uncertainty is not None
        or field.uncertainty_invalid
    ):
        return False
    try:
        reasons = json.loads(field.review_reasons)
    except (TypeError, ValueError):
        return False
    # Human clearing has an explicit reason; ingestion marks raw blank text as
    # unparseable. Extra review reasons must not disappear under a missing label.
    return reasons == ["missing_result"] or (
        not field.raw_text.strip() and reasons in ([], ["unparseable_numeric"])
    )


def _snapshot(session: Session, batch: ScanBatch, state: HumanReview | None) -> dict[str, Any]:
    fields = [
        {
            **({"missing_result": True} if _missing_result(field) else {}),
            "field_id": field.id,
            "field_name": field.field_name,
            "raw_text": field.raw_text,
            "normalized_value": field.normalized_value,
            "unit": field.unit,
            "qualifier": field.value_qualifier,
            "uncertainty": field.value_uncertainty,
            "uncertainty_invalid": field.uncertainty_invalid,
            "needs_review": field.needs_review,
            "model_id": field.model_bound_id,
            "record_no": field.record_no,
            "group_key": field.group_key,
        }
        for field in _fields(session, batch.id)
    ]
    payload = {
        "batch_id": batch.id,
        "revision": state.revision if state else 0,
        "detection_date": batch.detection_date.isoformat() if batch.detection_date else None,
        "identity": json.loads(state.identity_payload) if state else {},
        "fields": fields,
        "model_context": [
            {
                "model_id": row.id,
                "code": row.model_code,
                "status": row.status,
                "effective_from": row.effective_from.isoformat(),
                "effective_to": row.effective_to.isoformat() if row.effective_to else None,
                "updated_at": row.updated_at.isoformat(),
            }
            for row in session.scalars(
                select(ModelMaster)
                .where(ModelMaster.id.in_({f["model_id"] for f in fields if f["model_id"]}))
                .order_by(ModelMaster.id)
            )
        ],
    }
    # Standard-derived export values are part of what the operator confirms. A
    # different operator changing an effective window or criterion invalidates it.
    model_ids = {f["model_id"] for f in fields if f["model_id"]}
    payload["standard_context"] = [
        {
            "spec_version": version.spec_version,
            "model_id": version.model_id,
            "effective_from": version.effective_from.isoformat(),
            "effective_to": version.effective_to.isoformat() if version.effective_to else None,
            "status": version.status,
            "item_code": item.item_code,
            "item_name": item.item_name,
            "unit": item.unit,
            "standard_kind": item.standard_kind,
            "compare_target": item.compare_target,
            "criterion_type": item.criterion_type,
            "criterion_payload": item.criterion_payload,
            "criterion_digest": item.criterion_digest,
        }
        for version, item in session.execute(
            select(SpecVersion, SpecItem)
            .join(SpecItem, SpecItem.spec_version == SpecVersion.spec_version)
            .where(SpecVersion.model_id.in_(model_ids))
            .order_by(SpecVersion.spec_version, SpecItem.spec_item_id)
        )
    ]
    digest = hashlib.sha256(canonical(payload).encode()).hexdigest()
    return {
        **payload,
        "digest": digest,
        "data_confirmed": bool(state and state.confirmed_digest == digest),
        "confirmed_by": state.confirmed_by if state else None,
        "quality_release": False,  # Data attestation is never a quality release.
    }


class ReviewService:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def read(self, *, batch_id: str, actor: str) -> dict[str, Any]:
        with self._factory() as session:
            batch = _batch(session, batch_id, actor)
            return _snapshot(session, batch, session.get(HumanReview, batch_id))

    def models(self, *, batch_id: str, actor: str) -> list[dict[str, Any]]:
        with self._factory() as session:
            _batch(session, batch_id, actor)
            return [
                {
                    "model_id": row.id,
                    "model_code": row.model_code,
                    "name": row.name,
                    "effective_from": row.effective_from.isoformat(),
                    "effective_to": row.effective_to.isoformat() if row.effective_to else None,
                }
                for row in session.scalars(select(ModelMaster).order_by(ModelMaster.model_code))
                if row.status == "enabled"
                and "示例" + row.model_code.removeprefix("示例") in REVIEW_SHEETS
            ]

    def register_model(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        target_sheet: str,
        effective_from: date,
    ) -> dict[str, Any]:
        """An ordinary operator explicitly registers a supported model, without guessed dates."""
        if target_sheet not in REVIEW_SHEETS or type(effective_from) is not date:
            raise ReviewError("INVALID_MODEL_REGISTRATION", 422)
        code = target_sheet.removeprefix("示例")
        model_id = hashlib.sha256(("human-review-model:" + code).encode()).hexdigest()
        try:
            with self._factory.begin() as session:
                batch = _batch(session, batch_id, actor)
                state = self._claim(session, batch_id, expected_revision)
                if session.scalar(
                    select(ModelMaster.id).where(ModelMaster.model_code.in_((code, target_sheet)))
                ):
                    raise ReviewError("MODEL_ALREADY_REGISTERED")
                now = datetime.now(UTC).replace(tzinfo=None)
                session.add(
                    ModelMaster(
                        id=model_id,
                        model_code=code,
                        name=target_sheet,
                        category="packaging",
                        status="enabled",
                        effective_from=effective_from,
                        effective_to=None,
                        source="human",
                        created_by=actor,
                        created_at=now,
                        updated_at=now,
                    )
                )
                self._invalidate(session, batch_id, state)
                self._audit(
                    session,
                    batch_id,
                    state.revision,
                    "register_model",
                    {},
                    {
                        "model_id": model_id,
                        "model_code": code,
                        "effective_from": effective_from.isoformat(),
                    },
                    actor,
                    trace_id,
                )
                session.flush()
                return _snapshot(session, batch, state)
        except IntegrityError:
            raise ReviewError("MODEL_REGISTRATION_CONFLICT") from None

    def set_identity(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        model_id: str,
        target_sheet: str,
        detection_date: date,
        batch_no: str,
        package_no: str,
        single_package_confirmed: bool = False,
        production_date: date | None = None,
        clear_production_date: bool = False,
    ) -> dict[str, Any]:
        if target_sheet not in REVIEW_SHEETS or type(detection_date) is not date:
            raise ReviewError("INVALID_REVIEW_IDENTITY", 422)
        if any(
            type(v) is not str or not v.strip() or len(v) > 64
            for v in (model_id, batch_no, package_no)
        ):
            raise ReviewError("INVALID_REVIEW_IDENTITY", 422)
        try:
            with self._factory.begin() as session:
                batch = _batch(session, batch_id, actor)
                state = self._claim(session, batch_id, expected_revision)
                before = _snapshot(session, batch, state)
                model = session.get(ModelMaster, model_id)
                if (
                    model is None
                    or model.status != "enabled"
                    or model.model_code.removeprefix("示例") != target_sheet.removeprefix("示例")
                    or model.effective_from > detection_date
                    or (model.effective_to is not None and detection_date >= model.effective_to)
                ):
                    raise ReviewError("MODEL_IDENTITY_UNAVAILABLE")
                fields = _fields(session, batch_id)
                if not fields:
                    raise ReviewError("REVIEW_FIELDS_MISSING")
                groups = {(field.group_key, field.record_no) for field in fields}
                if groups == {(None, None)} and single_package_confirmed is True:
                    # Explicit operator attestation, never an inferred merge. Existing
                    # multiple groups cannot be collapsed by this acknowledgement.
                    # extracted_field.group_key is VARCHAR(64): keep 12-char prefix + 52 hex chars.
                    group = (
                        "manual-pack:"
                        + hashlib.sha256(
                            canonical([batch_id, batch_no, package_no]).encode()
                        ).hexdigest()[:52]
                    )
                    for field in fields:
                        field.group_key, field.record_no = group, 1
                elif len(groups) != 1 or any(g is None or n is None for g, n in groups):
                    raise ReviewError("MULTI_RECORD_IDENTITY_REQUIRES_SEPARATE_REVIEW")
                for field in fields:
                    field.model_bound_id = model.id
                    field.model_state = "bound"
                    field.model_binding_basis = "manual"
                    field.model_evidence = canonical({"actor": actor, "model_id": model.id})
                batch.detection_date = detection_date
                batch.detection_date_source = "manual"
                stored_production_date = before["identity"].get("production_date")
                if production_date is not None:
                    stored_production_date = production_date.isoformat()
                elif clear_production_date:
                    stored_production_date = None
                state.identity_payload = canonical(
                    {
                        "model_id": model.id,
                        "target_sheet": target_sheet,
                        "batch_no": batch_no,
                        "package_no": package_no,
                        **(
                            {"production_date": stored_production_date}
                            if stored_production_date is not None
                            else {}
                        ),
                    }
                )
                self._invalidate(session, batch_id, state)
                session.flush()
                after = _snapshot(session, batch, state)
                self._audit(
                    session,
                    batch_id,
                    state.revision,
                    "confirm_identity",
                    before,
                    after,
                    actor,
                    trace_id,
                )
                AuditService.append(
                    session,
                    event=AuditEvent.MODEL_CONFIRM,
                    batch=batch,
                    actor=actor,
                    resource_type="batch",
                    resource_id=batch_id,
                    before={
                        "model_id": before["identity"].get("model_id"),
                        "revision": before["revision"],
                    },
                    after={"model_id": model.id, "revision": state.revision},
                    trace_id=trace_id,
                )
                return after
        except IntegrityError:
            raise ReviewError("REVIEW_REVISION_CONFLICT") from None

    def confirm_data(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        expected_digest: str,
        acknowledged: bool,
    ) -> dict[str, Any]:
        if acknowledged is not True:
            raise ReviewError("DATA_ATTESTATION_REQUIRED", 422)
        try:
            with self._factory.begin() as session:
                batch = _batch(session, batch_id, actor)
                state = self._claim(session, batch_id, expected_revision)
                before = _snapshot(session, batch, state)
                if before["digest"] != expected_digest:
                    raise ReviewError("REVIEW_DIGEST_CHANGED")
                identity = before["identity"]
                if (
                    not batch.detection_date
                    or not before["fields"]
                    or identity.get("target_sheet") not in REVIEW_SHEETS
                    or not identity.get("batch_no")
                    or not identity.get("package_no")
                    or not identity.get("model_id")
                    or any(f["model_id"] != identity["model_id"] for f in before["fields"])
                ):
                    raise ReviewError("REVIEW_IDENTITY_INCOMPLETE")
                model = session.get(ModelMaster, identity["model_id"])
                if (
                    model is None
                    or model.status != "enabled"
                    or model.model_code.removeprefix("示例")
                    != identity["target_sheet"].removeprefix("示例")
                    or model.effective_from > batch.detection_date
                    or (
                        model.effective_to is not None
                        and batch.detection_date >= model.effective_to
                    )
                ):
                    raise ReviewError("MODEL_IDENTITY_UNAVAILABLE")
                state.revision += 1
                session.flush()
                state.confirmed_digest = _snapshot(session, batch, state)["digest"]
                state.confirmed_by = actor
                state.confirmed_at = datetime.now(UTC).replace(tzinfo=None)
                after = _snapshot(session, batch, state)
                self._audit(
                    session,
                    batch_id,
                    state.revision,
                    "confirm_data",
                    before,
                    after,
                    actor,
                    trace_id,
                )
                return after
        except IntegrityError:
            raise ReviewError("REVIEW_REVISION_CONFLICT") from None

    @staticmethod
    def _invalidate(session: Session, batch_id: str, state: HumanReview) -> None:
        session.execute(
            update(JudgmentRun)
            .where(JudgmentRun.batch_id == batch_id, JudgmentRun.is_current.is_(True))
            .values(is_current=False)
        )
        state.confirmed_digest = None
        state.confirmed_by = None
        state.confirmed_at = None
        state.revision += 1

    def edit_field(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        field_id: str,
        value: str,
        unit: str | None,
    ) -> dict[str, Any]:
        if (
            type(value) is not str
            or len(value) > 512
            or (unit is not None and (type(unit) is not str or len(unit) > 32))
        ):
            raise ReviewError("INVALID_FIELD_EDIT", 422)
        parsed = parse_numeric(value)
        if value.strip() and parsed.needs_review:
            raise ReviewError("INVALID_NUMERIC_EDIT", 422)
        try:
            with self._factory.begin() as session:
                batch = _batch(session, batch_id, actor)
                state = self._claim(session, batch_id, expected_revision)
                before = _snapshot(session, batch, state)
                field = next(
                    (row for row in _fields(session, batch_id) if row.id == field_id), None
                )
                if field is None:
                    raise ReviewError("FIELD_NOT_FOUND", 404)
                numeric = parsed.numeric
                if numeric.unit is not None and numeric.unit != unit:
                    raise ReviewError("EDIT_UNIT_MISMATCH", 422)
                # Raw OCR text, geometry and provider identity are never overwritten.
                field.normalized_value = str(numeric.value) if numeric.value is not None else None
                field.value_qualifier = numeric.qualifier.value
                field.value_uncertainty = (
                    str(numeric.uncertainty) if numeric.uncertainty is not None else None
                )
                field.uncertainty_invalid = numeric.uncertainty_invalid
                field.unit = unit
                field.needs_review = not bool(value.strip())
                field.review_reasons = canonical(["missing_result"] if field.needs_review else [])
                field.updated_at = datetime.now(UTC).replace(tzinfo=None)
                self._invalidate(session, batch_id, state)
                session.flush()
                after = _snapshot(session, batch, state)
                self._audit(
                    session, batch_id, state.revision, "edit_field", before, after, actor, trace_id
                )
                old_field = next(item for item in before["fields"] if item["field_id"] == field_id)
                new_field = next(item for item in after["fields"] if item["field_id"] == field_id)
                AuditService.append(
                    session,
                    event=AuditEvent.FIELD_EDIT,
                    batch=batch,
                    actor=actor,
                    resource_type="field",
                    resource_id=field_id,
                    before={**old_field, "revision": before["revision"]},
                    after={**new_field, "revision": state.revision, "edited_by_human": True},
                    trace_id=trace_id,
                )
                return after
        except IntegrityError:
            raise ReviewError("REVIEW_REVISION_CONFLICT") from None

    @staticmethod
    def _claim(session: Session, batch_id: str, expected: int) -> HumanReview:
        if type(expected) is not int or expected < 0:
            raise ReviewError("INVALID_REVIEW_REVISION", 422)
        state = session.get(HumanReview, batch_id)
        if state is None:
            if expected != 0:
                raise ReviewError("REVIEW_REVISION_CONFLICT")
            state = HumanReview(batch_id=batch_id, revision=0, identity_payload="{}")
            session.add(state)
            session.flush()
        # A conditional UPDATE obtains the write lock before reading/mutating fields.
        result = session.execute(
            update(HumanReview)
            .where(HumanReview.batch_id == batch_id, HumanReview.revision == expected)
            .values(revision=expected)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            raise ReviewError("REVIEW_REVISION_CONFLICT")
        session.refresh(state)
        return state

    @staticmethod
    def _audit(
        session: Session,
        batch_id: str,
        revision: int,
        action: str,
        before: dict[str, Any],
        after: dict[str, Any],
        actor: str,
        trace_id: str,
    ) -> None:
        if not actor or len(actor) > 256 or not trace_id or len(trace_id) > 64:
            raise ReviewError("INVALID_AUDIT_IDENTITY", 422)
        session.add(
            HumanReviewAudit(
                id=uuid4().hex,
                batch_id=batch_id,
                revision=revision,
                action=action,
                before=canonical(before),
                after=canonical(after),
                actor=actor,
                trace_id=trace_id,
                edited_by_human=True,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
