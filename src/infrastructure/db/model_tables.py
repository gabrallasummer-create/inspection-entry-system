"""M2 master-data tables for model recognition.

Four tables only (``model_feature`` is out of scope for M2). History is preserved:
rows are never physically deleted, a model is retired through ``status``.
"""

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base

STATUS_ENABLED = "enabled"
STATUS_DISABLED = "disabled"


class ModelMaster(Base):
    """Authoritative model registry; one row per model version."""

    __tablename__ = "model_master"
    __table_args__ = (
        UniqueConstraint("model_code", "effective_from", name="uq_model_code_version"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_code: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=STATUS_ENABLED)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ModelAlias(Base):
    """Aliases, customer part numbers and legacy codes; globally unique."""

    __tablename__ = "model_alias"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    alias: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    model_id: Mapped[str] = mapped_column(String(64), ForeignKey("model_master.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ModelPattern(Base):
    """Anchored regular expressions pointing at a model, with a declared priority."""

    __tablename__ = "model_pattern"
    __table_args__ = (UniqueConstraint("model_id", "pattern", name="uq_model_pattern"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(64), ForeignKey("model_master.id"), nullable=False)
    pattern: Mapped[str] = mapped_column(String(512), nullable=False)
    priority: Mapped[int] = mapped_column(nullable=False, default=100)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="regex")
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ModelFieldTemplate(Base):
    """Field template of the inspection sheet that belongs to a model."""

    __tablename__ = "model_field_template"
    __table_args__ = (UniqueConstraint("model_id", "field_name", name="uq_model_field"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(64), ForeignKey("model_master.id"), nullable=False)
    field_name: Mapped[str] = mapped_column(String(128), nullable=False)
    field_type: Mapped[str] = mapped_column(String(32), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int] = mapped_column(nullable=False, default=0)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
