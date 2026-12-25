"""Read-only model suggestions and review gates for the human review panel."""

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.application.model_recognition_service import ModelRecognitionService, load_catalog
from src.application.review_service import REVIEW_SHEETS, _batch, _snapshot
from src.infrastructure.db.audit_tables import AuditLog
from src.infrastructure.db.extraction_tables import ExtractedField, ScanDocument, ScanPage
from src.infrastructure.db.model_tables import ModelMaster
from src.infrastructure.db.review_tables import HumanReview, HumanReviewAudit


def review_model_candidates(
    session_factory: sessionmaker[Session], settings: Settings, batch_id: str, actor: str
) -> dict[str, Any]:
    """Build candidate evidence without persisting an automatic model decision."""
    with session_factory() as session:
        batch = _batch(session, batch_id, actor)
        catalog = load_catalog(session)
        recognizer = ModelRecognitionService.from_settings(settings, catalog)
        masters = {row.id: row for row in session.scalars(select(ModelMaster)).all()}
        rows = list(
            session.execute(
                select(ExtractedField, ScanPage.page_no)
                .join(ScanPage, ExtractedField.page_id == ScanPage.id)
                .join(ScanDocument, ScanPage.document_id == ScanDocument.id)
                .where(ScanDocument.batch_id == batch_id)
                .order_by(ScanPage.page_no, ExtractedField.id)
            )
        )
        candidates: dict[str, dict[str, Any]] = {}
        states = []
        for field, page_no in rows:
            text = field.raw_text.strip()
            if not text:
                continue
            result = recognizer.resolve(text, detection_date=batch.detection_date)
            states.append(result.state.value)
            for item in result.candidates:
                identity = item.identity or item.model_code or ""
                if not identity:
                    continue
                master = masters.get(item.model_id or item.matched_model_id or "")
                target_sheet = "示例" + (
                    master.model_code if master else item.model_code or ""
                ).removeprefix("示例")
                if target_sheet not in REVIEW_SHEETS:
                    target_sheet = ""
                entry = {
                    "model_id": item.model_id,
                    "model_code": item.model_code or (master.model_code if master else ""),
                    "name": master.name if master else (item.model_code or "未知型号"),
                    "target_sheet": target_sheet,
                    "confidence": item.score,
                    "level": result.match.level.value if result.match else "L2",
                    "matched_text": item.evidence,
                    "evidence_snippet": text,
                    "source_page_no": page_no,
                }
                old = candidates.get(identity)
                if old is None or entry["confidence"] > old["confidence"]:
                    candidates[identity] = entry
        ordered = sorted(
            candidates.values(),
            key=lambda item: (-item["confidence"], item["model_code"], item["source_page_no"]),
        )[:3]
        state = (
            "empty_catalog"
            if not any(entry.status == "enabled" for entry in catalog.entries)
            else (
                "auto_accept"
                if "auto" in states
                else "review"
                if "human_review" in states
                else "pending_model"
            )
        )
        review = session.get(HumanReview, batch_id)
        edited_field_ids = set(
            session.scalars(
                select(AuditLog.resource_id).where(
                    AuditLog.batch_id == batch_id,
                    AuditLog.event_type == "field_edit",
                    AuditLog.resource_type == "field",
                )
            )
        )
        for audit in session.scalars(
            select(HumanReviewAudit).where(
                HumanReviewAudit.batch_id == batch_id,
                HumanReviewAudit.action == "edit_field",
            )
        ):
            try:
                before_fields = {
                    item["field_id"]: item
                    for item in json.loads(audit.before).get("fields", [])
                    if isinstance(item, dict) and isinstance(item.get("field_id"), str)
                }
                after_fields = {
                    item["field_id"]: item
                    for item in json.loads(audit.after).get("fields", [])
                    if isinstance(item, dict) and isinstance(item.get("field_id"), str)
                }
            except (TypeError, ValueError, AttributeError):
                continue
            edited_field_ids.update(
                field_id
                for field_id in before_fields.keys() & after_fields.keys()
                if before_fields[field_id] != after_fields[field_id]
            )
        identity = json.loads(review.identity_payload) if review else {}
        confirmed_model = identity.get("model_id")
        pending = not isinstance(confirmed_model, str) or not confirmed_model.strip()
        low_fields = []
        for field, page_no in rows:
            if field.confidence >= settings.ocr_confidence_threshold and not field.needs_review:
                continue
            try:
                reasons = json.loads(field.review_reasons)
            except (TypeError, ValueError):
                reasons = []
            low_fields.append(
                {
                    "field_id": field.id,
                    "field_name": field.field_name,
                    "page_no": page_no,
                    "confidence": field.confidence,
                    "raw_text": field.raw_text,
                    "needs_review": field.needs_review,
                    "review_reasons": reasons if isinstance(reasons, list) else [],
                    "already_confirmed": bool(review and review.confirmed_digest),
                    "edited": field.id in edited_field_ids,
                }
            )
        data_confirmed = _snapshot(session, batch, review)["data_confirmed"]
        gates = []
        if pending:
            gates.append("尚未确认型号并绑定目标工作表")
        if low_fields:
            gates.append(f"存在待复核/低置信度字段（{len(low_fields)} 项）")
        if not data_confirmed:
            gates.append("数据尚未确认")
        return {
            "batch_id": batch_id,
            "candidates": ordered,
            "recognition_status": state,
            "pending_model": pending,
            "low_confidence_fields": low_fields,
            "data_confirmed": data_confirmed,
            "gate_reasons": gates,
        }
