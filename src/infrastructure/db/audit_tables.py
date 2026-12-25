"""Unified audit facts for the migrated application database."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base

AuditSummary = dict[str, str | int | bool | None]


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('login', 'model_confirm', 'field_edit', 'judgment_recalc', "
            "'wps_writeback', 'alert_push')",
            name="ck_audit_log_event_type",
        ),
        Index("ix_audit_log_scope_time", "company_id", "owner_user_id", "created_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(32))
    company_id: Mapped[str] = mapped_column(String(256))
    actor: Mapped[str] = mapped_column(String(256))
    owner_user_id: Mapped[str | None] = mapped_column(String(256))
    batch_id: Mapped[str | None] = mapped_column(String(64))
    resource_type: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str] = mapped_column(String(256))
    before: Mapped[AuditSummary] = mapped_column(JSON)
    after: Mapped[AuditSummary] = mapped_column(JSON)
    trace_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)
