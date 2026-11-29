"""FastAPI dependencies: app state and authentication."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from ..errors import AuthenticationError
from ..security.permissions import Principal
from .state import AppState


def get_state(request: Request) -> AppState:
    return request.app.state.platform


def current_principal(request: Request, state: Annotated[AppState, Depends(get_state)]) -> Principal:
    """Authenticate via X-API-Key / Bearer JWT; 401 on failure."""
    principal = state.auth.authenticate(request.headers)
    # Own sessions only, unless the caller can read all sessions.
    request.state.subject = principal.subject
    return principal


PrincipalDep = Annotated[Principal, Depends(current_principal)]
StateDep = Annotated[AppState, Depends(get_state)]


def require_admin(principal: PrincipalDep) -> Principal:
    from ..security.permissions import require

    require(principal, "audit:read")
    return principal


__all__ = [
    "PrincipalDep",
    "StateDep",
    "current_principal",
    "get_state",
    "require_admin",
    "AuthenticationError",
]
