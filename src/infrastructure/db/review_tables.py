"""Versioned human review facts; independent from quality verdicts."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base


class HumanReview(Base):
    __tablename__ = "human_review"

    batch_id: Mapped[str] = mapped_column(String(64), ForeignKey("scan_batch.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    identity_payload: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    confirmed_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class HumanReviewAudit(Base):
    __tablename__ = "human_review_audit"
    __table_args__ = (UniqueConstraint("batch_id", "revision", name="uq_review_audit_revision"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64), ForeignKey("scan_batch.id"), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    before: Mapped[str] = mapped_column(Text, nullable=False)
    after: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(String(256), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    edited_by_human: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class HumanStandardDraft(Base):
    """Missing effective dates remain unknown, rather than invented SpecVersion dates."""

    __tablename__ = "human_standard_draft"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(256), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class HumanWpsPlan(Base):
    """Append-only operator plan confirmations; not a WPS send receipt."""

    __tablename__ = "human_wps_plan"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("scan_batch.id"), nullable=False, index=True
    )
    review_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    previous_plan_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("human_wps_plan.id"), nullable=True
    )
    actor: Mapped[str] = mapped_column(String(256), nullable=False)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
