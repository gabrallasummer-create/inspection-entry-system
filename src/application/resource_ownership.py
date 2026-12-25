"""Fixed-tenant HTTP batch ownership. Read sessions belong to this service only.

An ownership read is not an atomic fence around subsequent business work. There is
no owner-transfer HTTP API; arbitrary concurrent database editors are outside this
contract. NULL legacy owners are never an HTTP grant.
"""

from collections.abc import Callable

from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import Session

from src.infrastructure.db.extraction_tables import ScanBatch


def validate_owner_user_id(value: object, *, allow_none: bool = False) -> None:
    """Keep opaque identity bytes/characters intact; never normalize or truncate."""
    if value is None and allow_none:
        return
    if not isinstance(value, str):
        raise TypeError("owner_user_id must be a string")
    if not 1 <= len(value) <= 256:
        raise ValueError("owner_user_id must contain 1..256 characters")


def batch_owner_filter(owner_user_id: str | None) -> ColumnElement[bool]:
    """Filter within this single-tenant database. None selects all assigned batches."""
    if owner_user_id is None:
        return ScanBatch.owner_user_id.is_not(None)
    validate_owner_user_id(owner_user_id)
    return ScanBatch.owner_user_id == owner_user_id


class ResourceOwnershipService:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def owns_batch(self, *, batch_id: str, owner_user_id: str) -> bool:
        validate_owner_user_id(owner_user_id)
        return self.batch_in_read_scope(batch_id=batch_id, owner_user_id=owner_user_id)

    def batch_in_read_scope(self, *, batch_id: str, owner_user_id: str | None) -> bool:
        session = self._session_factory()
        try:
            with session.no_autoflush:
                found = session.execute(
                    select(ScanBatch.id).where(
                        ScanBatch.id == batch_id,
                        batch_owner_filter(owner_user_id),
                    )
                ).scalar_one_or_none()
            return found is not None
        finally:
            session.close()
