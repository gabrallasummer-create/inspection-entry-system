"""Business roles assigned to authenticated enterprise identities."""

from enum import StrEnum
from typing import Protocol


class Role(StrEnum):
    OPERATOR = "operator"
    REVIEWER = "reviewer"
    ADMIN = "admin"
    VIEWER = "viewer"

    @property
    def can_write(self) -> bool:
        return self in {Role.OPERATOR, Role.REVIEWER}


class RoleMappingUnavailable(Exception):
    """The configured mapping cannot be trusted for this request."""


class RoleMapping(Protocol):
    def lookup(self, *, company_id: str, user_id: str) -> str | None:
        """Look up the exact identity or raise RoleMappingUnavailable."""
        ...
