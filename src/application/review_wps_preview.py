"""Owner-bound preview of explicit column choices; no WPS IO or write credential."""

from dataclasses import asdict
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
from typing import Any

from src.adapters.wps.legacy_preview_columns import preview_columns
from src.adapters.wps.legacy_sheet_layout import LEGACY_LAYOUTS
from src.adapters.wps.readonly_headers import FILE_ID
from src.application.review_service import ReviewError, ReviewService, canonical

PREVIEW_VERSION = "legacy-four-sheet-preview-v1"
IDENTITY_COLUMNS = (
    ("A", "production_date", "生产日期", "date"),
    ("C", "package_no", "序号（包号）", "text"),
    ("D", "batch_no", "批次", "text"),
)


def reported_surface(number: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 100
        return number - Decimal("0.5")


def _date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _number(value: object) -> Decimal | None:
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    try:
        number = Decimal(value)
        if (
            not number.is_finite()
            or abs(number.adjusted()) > 32
            or len(number.as_tuple().digits) > 32
        ):
            return None
        return number
    except InvalidOperation:
        return None


class ReviewWpsPreviewService:
    def __init__(self, review: ReviewService):
        self.review = review

    def preview(
        self,
        *,
        batch_id: str,
        actor: str,
        expected_revision: int,
        expected_digest: str,
        field_columns: dict[str, str],
    ) -> dict[str, Any]:
        view = self.review.read(batch_id=batch_id, actor=actor)
        return self.from_snapshot(
            view=view,
            batch_id=batch_id,
            expected_revision=expected_revision,
            expected_digest=expected_digest,
            field_columns=field_columns,
        )

    @staticmethod
    def from_snapshot(
        *,
        view: dict[str, Any],
        batch_id: str,
        expected_revision: int,
        expected_digest: str,
        field_columns: dict[str, str],
    ) -> dict[str, Any]:
        """Build from one caller-owned snapshot, without any database access."""
        if view["batch_id"] != batch_id:
            raise ReviewError("REVIEW_DIGEST_CHANGED")
        if view["revision"] != expected_revision or view["digest"] != expected_digest:
            raise ReviewError("REVIEW_DIGEST_CHANGED")
        if not view["data_confirmed"]:
            raise ReviewError("REVIEW_CONFIRMATION_REQUIRED")
        identity = view["identity"]
        sheet = identity.get("target_sheet")
        if sheet not in LEGACY_LAYOUTS:
            raise ReviewError("REVIEW_IDENTITY_INCOMPLETE")
        fields = {field["field_id"]: field for field in view["fields"]}
        groups = {(f["group_key"], f["record_no"]) for f in fields.values()}
        if len(groups) != 1 or any(not g or r is None for g, r in groups):
            raise ReviewError("MULTI_RECORD_IDENTITY_REQUIRES_SEPARATE_REVIEW")
        if not identity.get("model_id") or any(
            field["model_id"] != identity["model_id"] for field in fields.values()
        ):
            raise ReviewError("REVIEW_IDENTITY_INCOMPLETE")
        columns = {col.column: col for col in preview_columns(sheet)}
        if (
            set(field_columns) - fields.keys()
            or set(field_columns.values()) - columns.keys()
            or len(set(field_columns.values())) != len(field_columns)
        ):
            raise ReviewError("INVALID_WPS_FIELD_BINDINGS", 422)

        issues: list[dict[str, str]] = []
        cells: list[dict[str, Any]] = []
        omitted: list[str] = []
        for identity_column, key, title, kind in IDENTITY_COLUMNS:
            value = identity.get(key)
            if not value or (kind == "date" and not _date(value)):
                issues.append(
                    {
                        "code": "PRODUCTION_DATE_REQUIRED"
                        if identity_column == "A"
                        else "IDENTITY_REQUIRED",
                        "column": identity_column,
                    }
                )
            else:
                cells.append(
                    {"column": identity_column, "title": title, "kind": kind, "value": value}
                )
        if not _date(view["detection_date"]):
            issues.append({"code": "DETECTION_DATE_REQUIRED"})

        for field_id, field in sorted(fields.items()):
            column = field_columns.get(field_id)
            if column is None:
                issues.append({"code": "FIELD_MAPPING_REQUIRED", "field_id": field_id})
                continue
            spec = columns[column]
            value = field["normalized_value"]
            if value is None:
                # A genuinely absent result stays absent. Malformed nonempty OCR is blocked.
                if field.get("missing_result") is True:
                    omitted.append(field_id)
                else:
                    issues.append({"code": "MEASUREMENT_REVIEW_REQUIRED", "field_id": field_id})
                continue
            if (
                field["needs_review"]
                or field["qualifier"] != "none"
                or field["uncertainty"] is not None
                or field["uncertainty_invalid"]
            ):
                issues.append({"code": "MEASUREMENT_REVIEW_REQUIRED", "field_id": field_id})
                continue
            if field["unit"] != spec.unit:
                issues.append(
                    {
                        "code": "UNIT_CONFIRMATION_REQUIRED",
                        "field_id": field_id,
                        "expected_unit": spec.unit,
                    }
                )
                continue
            number = _number(value)
            if number is None:
                issues.append({"code": "INVALID_MEASUREMENT", "field_id": field_id})
                continue
            cells.append(
                {
                    "column": column,
                    "title": spec.title,
                    "kind": "decimal",
                    "value": format(number, "f"),
                    "unit": spec.unit,
                    "source_field_id": field_id,
                }
            )
            if column == "M":
                cells.append(
                    {
                        "column": "N",
                        "title": "报告比表",
                        "kind": "derived",
                        "value": format(reported_surface(number), "f"),
                        "unit": spec.unit,
                        "source_field_id": field_id,
                        "derivation": "M - 0.5",
                    }
                )
        cells.sort(key=lambda cell: (len(cell["column"]), cell["column"]))
        plan = {
            "preview_version": PREVIEW_VERSION,
            "batch_id": batch_id,
            "review_revision": view["revision"],
            "review_digest": view["digest"],
            "target": {
                "file_id": FILE_ID,
                "sheet_name": sheet,
                "sheet_id": LEGACY_LAYOUTS[sheet].sheet_id,
            },
            "detection_date": view["detection_date"],
            "field_columns": dict(sorted(field_columns.items())),
            "cells": cells,
            "omitted_field_ids": omitted,
            "issues": issues,
            "mapping_complete": not issues,
            "execution_eligible": False,
            "quality_release": False,
            "execution_blockers": [
                "LIVE_LAYOUT_AND_FORMULAS_RECHECK_REQUIRED",
                "IDENTITY_AND_DATE_ROUNDTRIP_REQUIRED",
                "DUPLICATE_CHECK_AND_WRITE_READBACK_REQUIRED",
            ],
        }
        return {
            **plan,
            "plan_digest": sha256(canonical(plan).encode()).hexdigest(),
            "available_columns": [asdict(col) for col in columns.values()],
        }
