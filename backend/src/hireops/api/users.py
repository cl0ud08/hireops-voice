"""Admin-only user management (SPEC §5 Phase 4, amended 2026-12-18).

POST /users creates a recruiter or admin, GET /users lists the agency's users, and
PATCH /users/{user_id} changes role, is_active or the linked Slack member id (null unlinks).
Passwords are never returned; the first admin is created with the CLI (hireops.cli.users).
"""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, StringConstraints
from sqlalchemy import select

from hireops.api.deps import AdminDep, SessionDep
from hireops.core.security import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH
from hireops.db import users
from hireops.db.models import User, UserRole

router = APIRouter(prefix="/users", tags=["users"])

SlackUserId = Annotated[str, StringConstraints(pattern=users.SLACK_USER_ID.pattern)]


class UserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: Annotated[
        str, StringConstraints(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
    ]
    role: UserRole
    slack_user_id: SlackUserId | None = None


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: UserRole | None = None
    is_active: bool | None = None
    slack_user_id: SlackUserId | None = None


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    is_active: bool
    slack_user_id: str | None
    created_at: datetime


def _out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        role=user.role,
        is_active=user.is_active,
        slack_user_id=user.slack_user_id,
        created_at=user.created_at,
    )


@router.post("", status_code=201, response_model=UserOut)
async def create_user(body: UserCreate, session: SessionDep, admin: AdminDep) -> UserOut:
    try:
        user = await users.create_user(
            session,
            agency_id=admin.agency_id,
            email=body.email,
            password=body.password,
            role=body.role,
            slack_user_id=body.slack_user_id,
            actor=admin.actor,
        )
    except users.UserConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    await session.refresh(user)
    return _out(user)


@router.get("", response_model=list[UserOut])
async def list_users(session: SessionDep, admin: AdminDep) -> list[UserOut]:
    rows = await session.scalars(
        select(User).where(User.agency_id == admin.agency_id).order_by(User.created_at, User.id)
    )
    return [_out(user) for user in rows]


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: uuid.UUID, body: UserUpdate, session: SessionDep, admin: AdminDep
) -> UserOut:
    user = await session.get(User, user_id, with_for_update=True)
    if user is None or user.agency_id != admin.agency_id:
        raise HTTPException(404, "user not found")
    changes = body.model_dump(exclude_unset=True)
    for field in ("role", "is_active"):
        if field in changes and changes[field] is None:
            raise HTTPException(422, f"{field} cannot be null")
    try:
        user = await users.update_user(session, user, changes, actor=admin.actor)
    except users.UserConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except users.LastAdminError as exc:
        raise HTTPException(409, str(exc)) from None
    return _out(user)
