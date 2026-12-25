"""Local snapshots of explicitly assigned roles for WPS directory identities."""

import json
import os
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from src.application.resource_ownership import validate_owner_user_id
from src.application.roles import Role, RoleMappingUnavailable


@dataclass(frozen=True)
class DirectoryRole:
    company_id: str
    user_id: str
    role: str


def validate_snapshot(entries: Iterable[DirectoryRole]) -> dict[tuple[str, str], Role]:
    roles: dict[tuple[str, str], Role] = {}
    for entry in entries:
        validate_owner_user_id(entry.company_id)
        validate_owner_user_id(entry.user_id)
        # JSON escapes can yield surrogate code points that cannot be published as UTF-8.
        entry.company_id.encode("utf-8")
        entry.user_id.encode("utf-8")
        key = (entry.company_id, entry.user_id)
        if key in roles:
            raise ValueError("duplicate role assignment")
        roles[key] = Role(entry.role)
    return roles


def _entry(row: object) -> DirectoryRole:
    if not isinstance(row, list) or len(row) != 3:
        raise ValueError("invalid role assignment")
    company_id, user_id, role = row
    if not all(isinstance(value, str) for value in row):
        raise ValueError("invalid role assignment")
    return DirectoryRole(company_id, user_id, role)


def parse_snapshot(rows: object) -> list[DirectoryRole]:
    if not isinstance(rows, list):
        raise ValueError("invalid role snapshot")
    return [_entry(row) for row in rows]


class LocalWpsRoleMapping:
    """Read a private JSON snapshot on each lookup, including after revocation."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def read_snapshot(self) -> dict[tuple[str, str], Role]:
        rows = json.loads(self._path.read_text(encoding="utf-8"))
        return validate_snapshot(parse_snapshot(rows))

    def lookup(self, *, company_id: str, user_id: str) -> Role | None:
        try:
            return self.read_snapshot().get((company_id, user_id))
        except (OSError, ValueError, TypeError, RecursionError):
            raise RoleMappingUnavailable() from None

    def replace_snapshot(self, entries: Iterable[DirectoryRole]) -> None:
        """Import trusted directory IDs with explicit assignments as one complete snapshot.

        A removed assignment takes effect on the next request. Readers see a complete
        snapshot during a replacement. Invoke from a trusted local sync job.
        """
        roles = validate_snapshot(entries)
        with suppress(FileNotFoundError):
            self.read_snapshot()
        rows = [(company, user, role.value) for (company, user), role in sorted(roles.items())]
        staged: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, delete=False
            ) as handle:
                staged = Path(handle.name)
                os.fchmod(handle.fileno(), 0o600)
                json.dump(rows, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            staged.replace(self._path)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
