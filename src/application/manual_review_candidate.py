"""Read-only evidence for a possible future manual-to-review handoff.

This is not a review confirmation, judgment, WPS plan, or authorization. It
never constructs OCR records or invents confidence. The candidate is bound to a
single verified manual-draft revision and SQLite read snapshot; its digest is
only a comparison handle, not a signature or durable reservation.
"""

from __future__ import annotations

import hashlib
from contextlib import nullcontext
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.adapters.wps.legacy_preview_columns import preview_columns
from src.adapters.wps.legacy_sheet_layout import LEGACY_LAYOUTS
from src.adapters.wps.readonly_headers import FILE_ID
from src.application.manual_scan_service import (
    ManualScanError,
    ManualScanService,
    _private_database,
)
from src.application.review_service import canonical
from src.application.review_wps_preview import PREVIEW_VERSION, _date, _number
from src.infrastructure.db.judgment_tables import SpecItem, SpecVersion
from src.infrastructure.db.manual_scan_tables import ManualScanDraft
from src.infrastructure.db.model_tables import ModelMaster


def _optional_text(value: object, limit: int) -> bool:
    return value is None or (type(value) is str and bool(value.strip()) and len(value) <= limit)


class ManualReviewCandidateService:
    def __init__(self, manual: ManualScanService) -> None:
        self.manual = manual

    def catalog(self, *, draft_id: str, actor: str) -> dict[str, Any]:
        """Return bounded choices for an owned, integrity-checked draft snapshot.

        Availability is not confirmation: callers must still explicitly select a
        model, sheet and each column, and the candidate rechecks the model/date.
        """
        self.manual._actor(actor, "catalog")
        _private_database(self.manual.engine)
        try:
            with self.manual.factory() as session:
                session.connection().exec_driver_sql("BEGIN")
                draft = session.scalar(
                    select(ManualScanDraft).where(
                        ManualScanDraft.id == draft_id, ManualScanDraft.owner_user_id == actor
                    )
                )
                if draft is None:
                    raise ManualScanError("MANUAL_NOT_FOUND", 404)
                self.manual._validated(session, draft)
                # Filter in SQL before the ceiling, so irrelevant models cannot
                # truncate valid choices. No silent truncation when over budget.
                codes = sorted(
                    {
                        name
                        for sheet in LEGACY_LAYOUTS
                        for name in (sheet, sheet.removeprefix("示例"))
                    }
                )
                rows = list(
                    session.scalars(
                        select(ModelMaster)
                        .where(ModelMaster.status == "enabled", ModelMaster.model_code.in_(codes))
                        .order_by(ModelMaster.model_code, ModelMaster.id)
                        .limit(1001)
                    )
                )
                if len(rows) > 1000:
                    raise ManualScanError("MANUAL_CATALOG_TOO_LARGE", 503)
                return {
                    "draft_id": draft.id,
                    "draft_revision": draft.revision,
                    "models": [
                        {
                            "model_id": row.id,
                            "model_code": row.model_code,
                            "name": row.name,
                            "effective_from": row.effective_from.isoformat(),
                            "effective_to": row.effective_to.isoformat()
                            if row.effective_to
                            else None,
                        }
                        for row in rows
                    ],
                    "sheets": [
                        {
                            "sheet_name": sheet,
                            "columns": [
                                {"column": c.column, "title": c.title, "unit": c.unit}
                                for c in preview_columns(sheet)
                            ],
                        }
                        for sheet in LEGACY_LAYOUTS
                    ],
                    "review_confirmed": False,
                    "execution_eligible": False,
                    "quality_release": False,
                }
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None

    def preview(
        self,
        *,
        draft_id: str,
        actor: str,
        expected_revision: int,
        model_id: str | None,
        target_sheet: str | None,
        detection_date: str | None,
        production_date: str | None,
        batch_no: str | None,
        package_no: str | None,
        single_package_confirmed: bool,
        field_columns: dict[str, str],
        _session: Session | None = None,
    ) -> dict[str, Any]:
        self.manual._actor(actor, "candidate")
        if type(expected_revision) is not int or not 0 <= expected_revision <= 300:
            raise ManualScanError("MANUAL_REVISION_INVALID", 422)
        if (
            not all(_optional_text(v, 64) for v in (model_id, batch_no, package_no))
            or not _optional_text(target_sheet, 128)
            or any(v is not None and not _date(v) for v in (detection_date, production_date))
            or type(single_package_confirmed) is not bool
            or type(field_columns) is not dict
            or len(field_columns) > 100
            or any(type(k) is not str or type(v) is not str for k, v in field_columns.items())
        ):
            raise ManualScanError("MANUAL_CANDIDATE_INVALID", 422)
        _private_database(self.manual.engine)
        try:
            with (
                nullcontext(_session) if _session is not None else self.manual.factory()
            ) as session:
                # The confirmation caller holds a write reservation for the entire snapshot.
                if _session is None:
                    session.connection().exec_driver_sql("BEGIN")
                draft = session.scalar(
                    select(ManualScanDraft).where(
                        ManualScanDraft.id == draft_id, ManualScanDraft.owner_user_id == actor
                    )
                )
                if draft is None:
                    raise ManualScanError("MANUAL_NOT_FOUND", 404)
                view, _ = self.manual._validated(session, draft)
                if draft.revision != expected_revision:
                    raise ManualScanError("MANUAL_REVISION_CONFLICT", 409)
                fields = self.manual._history(session, draft)
                if set(field_columns) - fields.keys() or len(set(field_columns.values())) != len(
                    field_columns
                ):
                    raise ManualScanError("MANUAL_CANDIDATE_MAPPING_INVALID", 422)
                valid_sheet = target_sheet in LEGACY_LAYOUTS
                columns = (
                    {c.column: c for c in preview_columns(target_sheet or "")}
                    if valid_sheet
                    else {}
                )
                if set(field_columns.values()) - columns.keys():
                    raise ManualScanError("MANUAL_CANDIDATE_MAPPING_INVALID", 422)
                model = session.get(ModelMaster, model_id) if model_id else None
                issues: list[dict[str, str]] = []
                if not valid_sheet:
                    issues.append({"code": "TARGET_SHEET_REQUIRED"})
                if not detection_date:
                    issues.append({"code": "DETECTION_DATE_REQUIRED"})
                if not production_date:
                    issues.append({"code": "PRODUCTION_DATE_REQUIRED"})
                if not batch_no:
                    issues.append({"code": "BATCH_NO_REQUIRED"})
                if not package_no:
                    issues.append({"code": "PACKAGE_NO_REQUIRED"})
                if not single_package_confirmed:
                    issues.append({"code": "SINGLE_PACKAGE_CONFIRMATION_REQUIRED"})
                model_context = None
                if model is not None:
                    model_context = {
                        "model_id": model.id,
                        "code": model.model_code,
                        "status": model.status,
                        "effective_from": model.effective_from.isoformat(),
                        "effective_to": model.effective_to.isoformat()
                        if model.effective_to
                        else None,
                        "updated_at": model.updated_at.isoformat(),
                    }
                if (
                    model is None
                    or model.status != "enabled"
                    or not valid_sheet
                    or model.model_code.removeprefix("示例")
                    != (target_sheet or "").removeprefix("示例")
                    or detection_date is None
                    or model.effective_from.isoformat() > detection_date
                    or (
                        model.effective_to is not None
                        and model.effective_to.isoformat() <= detection_date
                    )
                ):
                    issues.append({"code": "MODEL_IDENTITY_UNAVAILABLE"})
                # Bind the candidate to the full existing standard context, just as
                # review snapshots do; this is not a standard selection or judgment.
                standards = (
                    [
                        {
                            "spec_version": version.spec_version,
                            "model_id": version.model_id,
                            "effective_from": version.effective_from.isoformat(),
                            "effective_to": version.effective_to.isoformat()
                            if version.effective_to
                            else None,
                            "status": version.status,
                            "spec_item_id": item.spec_item_id,
                            "item_code": item.item_code,
                            "item_name": item.item_name,
                            "unit": item.unit,
                            "is_ctq": item.is_ctq,
                            "standard_kind": item.standard_kind,
                            "compare_target": item.compare_target,
                            "criterion_type": item.criterion_type,
                            "criterion_payload": item.criterion_payload,
                            "criterion_digest": item.criterion_digest,
                        }
                        for version, item in session.execute(
                            select(SpecVersion, SpecItem)
                            .join(SpecItem, SpecItem.spec_version == SpecVersion.spec_version)
                            .where(SpecVersion.model_id == model_id)
                            .order_by(SpecVersion.spec_version, SpecItem.spec_item_id, SpecItem.id)
                        )
                    ]
                    if model_id
                    else []
                )
                # Effective standards are not selected by this read-only candidate.
                issues.append({"code": "STANDARD_SELECTION_UNVERIFIED"})
                versions = (
                    [
                        {
                            "spec_version": v.spec_version,
                            "status": v.status,
                            "version_no": v.version_no,
                            "effective_from": v.effective_from.isoformat(),
                            "effective_to": v.effective_to.isoformat() if v.effective_to else None,
                        }
                        for v in session.scalars(
                            select(SpecVersion)
                            .where(SpecVersion.model_id == model_id)
                            .order_by(SpecVersion.spec_version)
                        )
                    ]
                    if model_id
                    else []
                )
                if not fields:
                    issues.append({"code": "MANUAL_FIELDS_REQUIRED"})
                for field_id, field in sorted(fields.items()):
                    column = field_columns.get(field_id)
                    if column is None:
                        issues.append({"code": "FIELD_MAPPING_REQUIRED", "field_id": field_id})
                        continue
                    if field["value"] is None:
                        issues.append(
                            {"code": "MISSING_RESULT_REQUIRES_REVIEW", "field_id": field_id}
                        )
                    elif _number(field["value"]) is None:
                        issues.append({"code": "MEASUREMENT_REVIEW_REQUIRED", "field_id": field_id})
                    if field["unit"] != columns[column].unit:
                        issues.append({"code": "UNIT_CONFIRMATION_REQUIRED", "field_id": field_id})
                layout = LEGACY_LAYOUTS[target_sheet or ""] if valid_sheet else None
                target_context = (
                    {
                        "file_id": FILE_ID,
                        "sheet_name": target_sheet,
                        "sheet_id": layout.sheet_id,
                        "identity_header_row": layout.identity_header_row,
                        "first_data_row": layout.first_data_row,
                        "metals_start_column": layout.metals_start_column,
                        "preview_version": PREVIEW_VERSION,
                    }
                    if layout is not None
                    else None
                )
                column_context = [
                    {
                        "field_id": field_id,
                        "column": col.column,
                        "title": col.title,
                        "unit": col.unit,
                    }
                    for field_id, column in sorted(field_columns.items())
                    for col in (columns[column],)
                ]
                payload: dict[str, Any] = {
                    "candidate_version": "manual-review-candidate-v1",
                    "draft_id": draft.id,
                    "owner_user_id": draft.owner_user_id,
                    "draft_revision": draft.revision,
                    "image_sha256": view["source_sha256"],
                    "image_size": {"width": draft.width, "height": draft.height},
                    "identity": {
                        "model_id": model_id,
                        "target_sheet": target_sheet,
                        "detection_date": detection_date,
                        "production_date": production_date,
                        "batch_no": batch_no,
                        "package_no": package_no,
                        "single_package_confirmed": single_package_confirmed,
                    },
                    "fields": [fields[k] for k in sorted(fields)],
                    "field_columns": dict(sorted(field_columns.items())),
                    "target_context": target_context,
                    "column_context": column_context,
                    "model_context": model_context,
                    "standard_versions": versions,
                    "standard_context": standards,
                    "issues": issues,
                }
                return {
                    **payload,
                    "candidate_digest": hashlib.sha256(canonical(payload).encode()).hexdigest(),
                    "review_confirmed": False,
                    "execution_eligible": False,
                    "quality_release": False,
                }
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None
