"""Read the role already resolved by AuthGuard for the current session."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from src.api.auth_context import Principal
from src.api.deps import current_principal
from src.application.roles import Role

router = APIRouter()


class SessionRole(BaseModel):
    role: Role
    can_write: bool
    company_id: str
    user_id: str


@router.get("/api/v1/auth/role")
def get_session_role(
    response: Response, principal: Annotated[Principal, Depends(current_principal)]
) -> SessionRole:
    response.headers["Cache-Control"] = "no-store"
    return SessionRole(
        role=principal.role,
        can_write=principal.role.can_write,
        company_id=principal.company_id,
        user_id=principal.user_id,
    )
