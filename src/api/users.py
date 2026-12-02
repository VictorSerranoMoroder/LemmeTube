"""Admin-only user management: ``/api/users``.

Every route requires an authenticated admin. Unauthenticated requests are
rejected with 401 by ``AuthMiddleware`` before reaching this router; signed-in
non-admins get 403 from ``require_admin``. Role invariants (no self-demotion,
at least one active admin) are enforced in ``AuthService``, not here.
"""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from core.passwords import MAX_PASSWORD_LENGTH, PasswordPolicyError
from models.download import ErrorResponse
from services.auth import (
    AdminInvariantError,
    AuthService,
    User,
    UserExistsError,
    UserNotFoundError,
)
from services.job_repository import DatabaseError

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
class UserInfo(BaseModel):
    id: int
    username: str
    is_admin: bool
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None = None
    active_downloads: int = 0


class UserList(BaseModel):
    users: list[UserInfo]
    total: int


class UserCreate(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=MAX_PASSWORD_LENGTH)
    is_admin: bool = False


class UserUpdate(BaseModel):
    is_admin: bool | None = None
    is_active: bool | None = None


class PasswordReset(BaseModel):
    password: str = Field(..., min_length=1, max_length=MAX_PASSWORD_LENGTH)


# --------------------------------------------------------------------------- #
# Dependencies
# --------------------------------------------------------------------------- #
def require_admin(request: Request) -> tuple[AuthService, User]:
    """Return (auth service, acting admin); 401/403/503 otherwise."""
    auth: AuthService | None = getattr(request.app.state, "auth", None)
    if auth is None:
        # Single-user mode has no accounts to manage.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Authentication is disabled")
    if not auth.available:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="The user database is unavailable")
    user: User | None = getattr(request.state, "user", None)
    if user is None:  # pragma: no cover - the middleware already answers 401
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Administrator access required")
    return auth, user


def _active_counts(request: Request) -> dict:
    manager = getattr(request.app.state, "manager", None)
    if manager is None:  # pragma: no cover
        return {}
    return manager.active_counts_by_owner()


def _info(user: User, counts: dict) -> UserInfo:
    return UserInfo(
        id=user.id,
        username=user.username,
        is_admin=user.is_admin,
        is_active=user.is_active,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        active_downloads=counts.get(user.id, 0),
    )


def _errors(*codes: int) -> dict:
    descriptions = {
        400: "Invalid request",
        403: "Administrator access required",
        404: "User not found",
        409: "Conflict (duplicate username or admin invariant)",
        422: "Invalid username or password",
        503: "User database unavailable",
    }
    return {c: {"model": ErrorResponse, "description": descriptions[c]} for c in codes}


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
router = APIRouter(prefix="/api/users", tags=["users"])


@router.get("", response_model=UserList, responses=_errors(403, 503))
def list_users(request: Request, ctx=Depends(require_admin)):
    auth, _ = ctx
    try:
        users = auth.repository.list_users()
    except DatabaseError:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="The user database is unavailable") from None
    counts = _active_counts(request)
    return UserList(users=[_info(u, counts) for u in users], total=len(users))


@router.post("", response_model=UserInfo, status_code=status.HTTP_201_CREATED,
             responses=_errors(403, 409, 422, 503))
def create_user(payload: UserCreate, request: Request, ctx=Depends(require_admin)):
    auth, actor = ctx
    try:
        user = auth.create_user(payload.username, payload.password, is_admin=payload.is_admin,
                                actor=actor.username)
    except UserExistsError:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="A user with that name already exists") from None
    except PasswordPolicyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    return _info(user, _active_counts(request))


@router.patch("/{user_id}", response_model=UserInfo, responses=_errors(403, 404, 409, 503))
def update_user(user_id: int, payload: UserUpdate, request: Request, ctx=Depends(require_admin)):
    auth, actor = ctx
    try:
        user = auth.set_user_flags(actor, user_id, is_admin=payload.is_admin, is_active=payload.is_active)
    except UserNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found") from None
    except AdminInvariantError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return _info(user, _active_counts(request))


@router.post("/{user_id}/password", status_code=status.HTTP_204_NO_CONTENT,
             responses=_errors(403, 404, 422, 503))
def reset_password(user_id: int, payload: PasswordReset, response: Response, ctx=Depends(require_admin)):
    auth, actor = ctx
    try:
        auth.admin_reset_password(actor, user_id, payload.password)
    except UserNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found") from None
    except PasswordPolicyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT, responses=_errors(403, 404, 409, 503))
def delete_user(user_id: int, response: Response, request: Request, ctx=Depends(require_admin)):
    auth, actor = ctx
    try:
        target = auth.check_can_delete(actor, user_id)
        manager = getattr(request.app.state, "manager", None)
        if manager is not None:
            # Cancel the user's active downloads and remove their jobs + files
            # (existing safe deletion path) before the account goes away.
            manager.delete_jobs_of_owner(target.id)
        auth.delete_user(actor, user_id)
    except UserNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found") from None
    except AdminInvariantError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from None
    response.status_code = status.HTTP_204_NO_CONTENT
    return response
