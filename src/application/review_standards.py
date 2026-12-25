"""Operator-maintained standard drafts and explicit effective versions (no admin gate)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.application.review_judgment import review_judgment_policy
from src.application.review_service import (
    REVIEW_SHEETS,
    ReviewError,
    ReviewService,
    _batch,
    canonical,
)
from src.application.spec_codec import encode_criterion
from src.domain.extraction.units import dimension_of
from src.domain.judgment.engine import InputPrecisionError, validate_criterion
from src.domain.judgment.types import (
    Criterion,
    FormulaCriterion,
    Interval,
    RangeCriterion,
    UnilateralLower,
    UnilateralUpper,
)
from src.infrastructure.db.judgment_tables import SpecItem, SpecVersion
from src.infrastructure.db.model_tables import ModelMaster
from src.infrastructure.db.review_tables import HumanStandardDraft


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    if type(value) is not str or len(value) > 128 or not value.strip():
        raise ReviewError("INVALID_STANDARD_BOUND", 422)
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ReviewError("INVALID_STANDARD_BOUND", 422) from None
    if not result.is_finite() or abs(result.adjusted()) > 100:
        raise ReviewError("INVALID_STANDARD_BOUND", 422)
    return result


def standard_criterion(item: dict[str, Any]) -> Criterion:
    low, high = _decimal(item["lower"]), _decimal(item["upper"])
    if low is not None and high is not None and low > high:
        raise ReviewError("INVALID_STANDARD_INTERVAL", 422)
    if item["semantic"] == "specific_surface_area" and item["standard_kind"] == "customer":
        # The operator explicitly binds this code to the confirmed business semantic.
        return FormulaCriterion(
            expression=f"{item['field_code']} - 0.5",
            variables=(item["field_code"],),
            allowed=Interval(low, item["lower_closed"], high, item["upper_closed"]),
        )
    if low is None and high is not None:
        return UnilateralUpper(high, item["upper_closed"])
    if high is None and low is not None:
        return UnilateralLower(low, item["lower_closed"])
    return RangeCriterion(low, item["lower_closed"], high, item["upper_closed"])


def _items(items: object) -> list[dict[str, Any]]:
    keys = {
        "field_code",
        "item_name",
        "standard_kind",
        "semantic",
        "unit",
        "lower",
        "upper",
        "lower_closed",
        "upper_closed",
    }
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ReviewError("INVALID_STANDARD_ITEMS", 422)
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != keys:
            raise ReviewError("INVALID_STANDARD_ITEM", 422)
        for key, limit in (("field_code", 64), ("item_name", 128), ("unit", 32)):
            if type(item[key]) is not str or not item[key].strip() or len(item[key]) > limit:
                raise ReviewError("INVALID_STANDARD_ITEM", 422)
        if (
            not item["field_code"].isidentifier()
            or item["standard_kind"] not in {"customer", "internal"}
            or item["semantic"] not in {"measurement", "specific_surface_area", "moisture"}
            or type(item["lower_closed"]) is not bool
            or type(item["upper_closed"]) is not bool
        ):
            raise ReviewError("INVALID_STANDARD_ITEM", 422)
        identity = (item["field_code"], item["standard_kind"])
        if identity in seen:
            raise ReviewError("DUPLICATE_STANDARD_ITEM", 422)
        seen.add(identity)
        standard_criterion(item)  # Validate finite, ordered bounds even in drafts.
    return [dict(item) for item in items]  # All accepted values are immutable scalars.


class ReviewStandardsService:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def list_drafts(self, *, batch_id: str, actor: str) -> list[dict[str, Any]]:
        with self._factory() as session:
            _batch(session, batch_id, actor)
            return [
                {"draft_id": row.id, **json.loads(row.payload)}
                for row in session.scalars(
                    select(HumanStandardDraft)
                    .where(HumanStandardDraft.owner_user_id == actor)
                    .order_by(HumanStandardDraft.created_at, HumanStandardDraft.id)
                )
            ]

    def catalog(self, *, batch_id: str, actor: str) -> list[dict[str, Any]]:
        with self._factory() as session:
            _batch(session, batch_id, actor)
            return [
                {
                    "spec_version": version.spec_version,
                    "model_id": model.id,
                    "model_code": model.model_code,
                    "version_name": version.version_no,
                    "effective_from": version.effective_from.isoformat(),
                    "effective_to": version.effective_to.isoformat()
                    if version.effective_to
                    else None,
                    "published_by": version.published_by,
                }
                for version, model in session.execute(
                    select(SpecVersion, ModelMaster)
                    .join(ModelMaster, SpecVersion.model_id == ModelMaster.id)
                    .where(SpecVersion.status == "effective")
                    .order_by(
                        ModelMaster.model_code, SpecVersion.effective_from, SpecVersion.spec_version
                    )
                )
                if "示例" + model.model_code.removeprefix("示例") in REVIEW_SHEETS
            ]

    def end_version(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        spec_version: str,
        effective_to: date,
        expected_effective_to: date | None,
    ) -> dict[str, Any]:
        if type(effective_to) is not date or (
            expected_effective_to is not None and type(expected_effective_to) is not date
        ):
            raise ReviewError("INVALID_STANDARD_DATE", 422)
        try:
            with self._factory.begin() as session:
                _batch(session, batch_id, actor)
                state = ReviewService._claim(session, batch_id, expected_revision)
                version = session.scalar(
                    select(SpecVersion)
                    .where(
                        SpecVersion.spec_version == spec_version, SpecVersion.status == "effective"
                    )
                    .with_for_update()
                )
                model = session.get(ModelMaster, version.model_id) if version else None
                if (
                    version is None
                    or model is None
                    or "示例" + model.model_code.removeprefix("示例") not in REVIEW_SHEETS
                ):
                    raise ReviewError("STANDARD_VERSION_NOT_FOUND", 404)
                session.execute(
                    update(ModelMaster)
                    .where(ModelMaster.id == model.id)
                    .values(updated_at=ModelMaster.updated_at)
                )
                session.refresh(version)
                if version.effective_to != expected_effective_to:
                    raise ReviewError("STANDARD_VERSION_CHANGED")
                if effective_to <= version.effective_from or (
                    version.effective_to is not None and effective_to >= version.effective_to
                ):
                    raise ReviewError("STANDARD_END_MUST_SHORTEN_WINDOW", 422)
                before = {
                    "spec_version": spec_version,
                    "effective_to": version.effective_to.isoformat()
                    if version.effective_to
                    else None,
                }
                version.effective_to = effective_to
                version.updated_at = datetime.now(UTC).replace(tzinfo=None)
                after = {"spec_version": spec_version, "effective_to": effective_to.isoformat()}
                ReviewService._invalidate(session, batch_id, state)
                ReviewService._audit(
                    session,
                    batch_id,
                    state.revision,
                    "end_standard_version",
                    before,
                    after,
                    actor,
                    trace_id,
                )
                return {"revision": state.revision, **after}
        except IntegrityError:
            raise ReviewError("STANDARD_REVISION_CONFLICT") from None

    def save(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        model_id: str,
        version_name: str,
        effective_from: date | None,
        effective_to: date | None,
        items: object,
    ) -> dict[str, Any]:
        if type(version_name) is not str or not version_name.strip() or len(version_name) > 64:
            raise ReviewError("INVALID_STANDARD_VERSION", 422)
        if (
            (effective_from is not None and type(effective_from) is not date)
            or (effective_to is not None and type(effective_to) is not date)
            or (effective_to and (effective_from is None or effective_to <= effective_from))
        ):
            raise ReviewError("INVALID_STANDARD_DATE", 422)
        payload = {
            "model_id": model_id,
            "version_name": version_name,
            "effective_from": effective_from.isoformat() if effective_from else None,
            "effective_to": effective_to.isoformat() if effective_to else None,
            "items": _items(items),
            "status": "draft",
        }
        try:
            with self._factory.begin() as session:
                _batch(session, batch_id, actor)
                state = ReviewService._claim(session, batch_id, expected_revision)
                model = session.get(ModelMaster, model_id)
                if (
                    model is None
                    or "示例" + model.model_code.removeprefix("示例") not in REVIEW_SHEETS
                ):
                    raise ReviewError("MODEL_IDENTITY_UNAVAILABLE")
                draft_id = uuid4().hex
                session.add(
                    HumanStandardDraft(
                        id=draft_id,
                        owner_user_id=actor,
                        payload=canonical(payload),
                        created_at=datetime.now(UTC).replace(tzinfo=None),
                    )
                )
                ReviewService._invalidate(session, batch_id, state)
                ReviewService._audit(
                    session,
                    batch_id,
                    state.revision,
                    "save_standard_draft",
                    {},
                    {"draft_id": draft_id, **payload},
                    actor,
                    trace_id,
                )
                return {"draft_id": draft_id, "revision": state.revision, **payload}
        except IntegrityError:
            raise ReviewError("STANDARD_REVISION_CONFLICT") from None

    def publish(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        draft_id: str,
    ) -> dict[str, Any]:
        try:
            with self._factory.begin() as session:
                _batch(session, batch_id, actor)
                state = ReviewService._claim(session, batch_id, expected_revision)
                draft = session.get(HumanStandardDraft, draft_id)
                if draft is None or draft.owner_user_id != actor:
                    raise ReviewError("STANDARD_DRAFT_NOT_FOUND", 404)
                payload = json.loads(draft.payload)
                if payload["status"] != "draft":
                    raise ReviewError("STANDARD_ALREADY_PUBLISHED")
                if not payload["effective_from"]:
                    raise ReviewError("STANDARD_EFFECTIVE_DATE_REQUIRED")
                start = date.fromisoformat(payload["effective_from"])
                end = (
                    date.fromisoformat(payload["effective_to"]) if payload["effective_to"] else None
                )
                model = session.get(ModelMaster, payload["model_id"])
                if (
                    model is None
                    or model.status != "enabled"
                    or "示例" + model.model_code.removeprefix("示例") not in REVIEW_SHEETS
                ):
                    raise ReviewError("MODEL_IDENTITY_UNAVAILABLE")
                # Lock the shared model row before selecting date windows across batches.
                session.execute(
                    update(ModelMaster)
                    .where(ModelMaster.id == model.id)
                    .values(updated_at=ModelMaster.updated_at)
                )
                overlap = select(SpecVersion.id).where(
                    SpecVersion.model_id == model.id,
                    SpecVersion.status == "effective",
                    or_(SpecVersion.effective_to.is_(None), SpecVersion.effective_to > start),
                )
                if end:
                    overlap = overlap.where(SpecVersion.effective_from < end)
                if session.scalar(overlap):
                    raise ReviewError("STANDARD_VERSION_OVERLAP")
                items = _items(payload["items"])
                items_by_code: dict[str, list[dict[str, Any]]] = {}
                for item in items:
                    items_by_code.setdefault(item["field_code"], []).append(item)
                for pair in items_by_code.values():
                    if {item["standard_kind"] for item in pair} != {"customer", "internal"}:
                        raise ReviewError("DUAL_STANDARD_REQUIRED")
                    if len({item["semantic"] for item in pair}) != 1:
                        raise ReviewError("STANDARD_SEMANTIC_CONFLICT", 422)
                for item in items:
                    is_moisture = item["semantic"] == "moisture" or item[
                        "field_code"
                    ].casefold() in {"moisture", "water", "水分"}
                    if is_moisture:
                        if item["unit"].strip() != "%":
                            raise ReviewError("STANDARD_UNIT_CONFLICT", 422)
                        if item["upper"] is None:
                            raise ReviewError("STANDARD_BOUNDS_REQUIRED")
                    if item["lower"] is None and item["upper"] is None:
                        raise ReviewError("STANDARD_BOUNDS_REQUIRED")
                    try:
                        invalid = validate_criterion(standard_criterion(item))
                    except InputPrecisionError:
                        raise ReviewError("STANDARD_PRECISION_EXCEEDED", 422) from None
                    if invalid is not None:
                        raise ReviewError("INVALID_STANDARD_CRITERION", 422)
                policy = review_judgment_policy()
                for pair in items_by_code.values():
                    dimensions = {
                        dimension_of(item["unit"], policy.unit_dimensions, policy.unit_table)
                        for item in pair
                    }
                    if None in dimensions:
                        raise ReviewError("STANDARD_UNIT_UNSUPPORTED", 422)
                    if len(dimensions) != 1 or (
                        pair[0]["semantic"] == "specific_surface_area"
                        and dimensions != {"specific_surface_area"}
                    ):
                        raise ReviewError("STANDARD_UNIT_CONFLICT", 422)
                version_id = "human-" + uuid4().hex
                now = datetime.now(UTC).replace(tzinfo=None)
                session.add(
                    SpecVersion(
                        id=uuid4().hex,
                        spec_version=version_id,
                        model_id=model.id,
                        version_no=payload["version_name"],
                        status="effective",
                        effective_from=start,
                        effective_to=end,
                        published_by=actor,
                        created_at=now,
                        updated_at=now,
                    )
                )
                session.flush()
                for item in items:
                    encoded = encode_criterion(standard_criterion(item))
                    session.add(
                        SpecItem(
                            id=uuid4().hex,
                            spec_item_id=uuid4().hex,
                            spec_version=version_id,
                            standard_kind=item["standard_kind"],
                            item_code=item["field_code"],
                            item_name=item["item_name"],
                            unit=item["unit"],
                            is_ctq=False,
                            compare_target="reported"
                            if item["semantic"] == "specific_surface_area"
                            and item["standard_kind"] == "customer"
                            else "measured",
                            criterion_type=encoded.criterion_type,
                            criterion_payload=encoded.payload,
                            criterion_digest=encoded.digest,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                after = {**payload, "status": "effective", "spec_version": version_id}
                draft.payload = canonical(after)
                ReviewService._invalidate(session, batch_id, state)
                ReviewService._audit(
                    session,
                    batch_id,
                    state.revision,
                    "publish_standard",
                    payload,
                    after,
                    actor,
                    trace_id,
                )
                return {"draft_id": draft_id, "revision": state.revision, **after}
        except IntegrityError:
            raise ReviewError("STANDARD_REVISION_CONFLICT") from None
