"""Single-row WPS preview from an explicitly confirmed manual scan."""

from __future__ import annotations

from hashlib import sha256
from typing import Any

from src.application.manual_review_confirmation import ManualReviewConfirmationService
from src.application.manual_scan_service import ManualScanError, ManualScanService
from src.application.review_service import canonical
from src.application.review_wps_preview import IDENTITY_COLUMNS, _number, reported_surface


class ManualWpsPreviewService:
    def __init__(self, manual: ManualScanService) -> None:
        self.confirmations = ManualReviewConfirmationService(manual)

    def preview(self, *, draft_id: str, confirmation_id: str, actor: str) -> dict[str, Any]:
        candidate = self.confirmations.read_matching_candidate(
            draft_id=draft_id, confirmation_id=confirmation_id, actor=actor
        )
        # Use the captured layout and column metadata, not a new read or a synthetic batch.
        identity = candidate["identity"]
        cells: list[dict[str, Any]] = [
            {"column": column, "title": title, "kind": kind, "value": identity[key]}
            for column, key, title, kind in IDENTITY_COLUMNS
        ]
        fields = {field["field_id"]: field for field in candidate["fields"]}
        omitted: list[str] = []
        for mapping in candidate["column_context"]:
            field_id = mapping["field_id"]
            field = fields[field_id]
            value = field["value"]
            if value is None:
                omitted.append(field_id)
                continue
            number = _number(value)
            if number is None or field["unit"] != mapping["unit"]:
                raise ManualScanError("MANUAL_CONFIRMATION_INCOMPLETE", 409)
            evidence = {
                "unit": mapping["unit"],
                "source_field_id": field_id,
                "source": "manual",
                "bbox": field["bbox"],
            }
            cells.append(
                {
                    "column": mapping["column"],
                    "title": mapping["title"],
                    "kind": "decimal",
                    "value": format(number, "f"),
                    **evidence,
                }
            )
            if mapping["column"] == "M":
                cells.append(
                    {
                        "column": "N",
                        "title": "报告比表",
                        "kind": "derived",
                        "value": format(reported_surface(number), "f"),
                        "derivation": "M - 0.5",
                        **evidence,
                    }
                )
        cells.sort(key=lambda cell: (len(cell["column"]), cell["column"]))
        plan = {
            "preview_version": "manual-four-sheet-preview-v1",
            "draft_id": draft_id,
            "draft_revision": candidate["draft_revision"],
            "confirmation_id": confirmation_id,
            "candidate_digest": candidate["candidate_digest"],
            "image_sha256": candidate["image_sha256"],
            "image_size": candidate["image_size"],
            "target": candidate["target_context"],
            "detection_date": identity["detection_date"],
            "field_columns": candidate["field_columns"],
            "cells": cells,
            "omitted_field_ids": omitted,
            "issues": candidate["issues"],
            "judgment_status": "not_evaluated",
            "execution_eligible": False,
            "quality_release": False,
        }
        return {**plan, "plan_digest": sha256(canonical(plan).encode()).hexdigest()}
