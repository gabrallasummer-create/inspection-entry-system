"""Metadata registry only. Business tables and PostgreSQL validation start in M2."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass
