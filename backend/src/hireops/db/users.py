"""Creating and changing user accounts, shared by the CLI and the admin API (Phase 4).

Each change and its audit entry commit together. The last active admin of an agency can't be
demoted or deactivated, so an agency is never left without someone who can manage users.
"""

import asyncio
import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hireops.core.security import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    hash_password,
    normalize_email,
)
from hireops.db import audit
from hireops.db.models import User, UserRole

SLACK_USER_ID = re.compile(r"^[UW][A-Z0-9]{2,}$")  # same rule as ck_users_slack_user_id_format


class UserConflictError(Exception):
    """Email or Slack member id already belongs to another user."""


class LastAdminError(Exception):
    """The change would leave the agency without an active admin."""


def check_password(password: str) -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValueError(
            f"password must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters"
        )


def check_slack_user_id(slack_user_id: str | None) -> None:
    if slack_user_id is not None and not SLACK_USER_ID.fullmatch(slack_user_id):
        raise ValueError("slack_user_id must be a Slack member id such as U0123456789")


def _conflict(exc: IntegrityError) -> UserConflictError:
    text = str(exc.orig)
    if "uq_users_slack_user_id" in text:
        return UserConflictError("that Slack member id is already linked to another user")
    return UserConflictError("a user with that email already exists")


async def create_user(
    session: AsyncSession,
    *,
    agency_id: uuid.UUID,
    email: str,
    password: str,
    role: UserRole,
    slack_user_id: str | None,
    actor: str,
) -> User:
    check_password(password)
    check_slack_user_id(slack_user_id)
    user = User(
        agency_id=agency_id,
        email=normalize_email(email),
        password_hash=await asyncio.to_thread(hash_password, password),  # slow by design
        role=role.value,
        slack_user_id=slack_user_id,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise _conflict(exc) from None
    audit.record(
        session,
        agency_id=agency_id,
        actor=actor,
        action="user.created",
        payload={"user_id": str(user.id), "role": user.role, "slack_user_id": slack_user_id},
    )
    await session.commit()
    return user


async def _active_admins(session: AsyncSession, agency_id: uuid.UUID) -> int:
    # Lock the agency's active admin rows so two concurrent demotions can't both pass.
    ids = await session.scalars(
        select(User.id)
        .where(User.agency_id == agency_id, User.role == UserRole.ADMIN, User.is_active)
        .with_for_update()
    )
    return len(list(ids))


async def update_user(
    session: AsyncSession, user: User, changes: dict[str, Any], *, actor: str
) -> User:
    """Apply role / is_active / slack_user_id changes (only keys present in `changes`)."""
    if "slack_user_id" in changes:
        check_slack_user_id(changes["slack_user_id"])
    if "role" in changes:
        changes["role"] = UserRole(changes["role"]).value
    loses_admin = user.role == UserRole.ADMIN and user.is_active
    stays_admin = changes.get("role", user.role) == UserRole.ADMIN and changes.get(
        "is_active", user.is_active
    )
    if loses_admin and not stays_admin and await _active_admins(session, user.agency_id) <= 1:
        raise LastAdminError("the agency must keep at least one active admin")

    diff = {
        field: {"from": getattr(user, field), "to": value}
        for field, value in changes.items()
        if getattr(user, field) != value
    }
    for field, value in changes.items():
        setattr(user, field, value)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise _conflict(exc) from None
    if diff:
        audit.record(
            session,
            agency_id=user.agency_id,
            actor=actor,
            action="user.updated",
            payload={"user_id": str(user.id), "changes": diff},
        )
    await session.commit()
    return user


async def find_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(User.email == normalize_email(email)))


async def set_password(session: AsyncSession, user: User, password: str, *, actor: str) -> User:
    """Replace the password hash; the audit entry carries no password material."""
    check_password(password)
    user.password_hash = await asyncio.to_thread(hash_password, password)  # slow by design
    audit.record(
        session,
        agency_id=user.agency_id,
        actor=actor,
        action="user.password_reset",
        payload={"user_id": str(user.id)},
    )
    await session.commit()
    return user
