"""FastAPI dependencies shared by the routers: settings, database, broker, and auth (Phase 4).

Auth: the session is a JWT in the httpOnly `hireops_session` cookie. `current_user` checks it
on every request: signature and claims, the logout deny-list in Redis, and the user row
(still present and active; role and agency are read here, not from the token). Requests that
change state (anything but GET/HEAD/OPTIONS) must also echo the `hireops_csrf` cookie in the
`X-CSRF-Token` header (double-submit). Order: 401 without a valid session, then 403 for a
CSRF mismatch or a missing role.
"""

import logging
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from hireops.core.config import Settings
from hireops.core.security import InvalidTokenError, csrf_matches, decode_session_token
from hireops.db.models import DEFAULT_AGENCY_ID, User, UserRole
from hireops.workers.broker import Broker

logger = logging.getLogger(__name__)

SESSION_COOKIE = "hireops_session"
CSRF_COOKIE = "hireops_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


def get_broker(request: Request) -> Broker:
    return request.app.state.broker


def get_redis(request: Request) -> Redis:
    return request.app.state.redis


# Pre-auth placeholders, removed once every endpoint is protected (step 5).
ANONYMOUS_ACTOR = "api:anonymous"


def current_agency_id() -> uuid.UUID:
    return DEFAULT_AGENCY_ID


SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
BrokerDep = Annotated[Broker, Depends(get_broker)]
RedisDep = Annotated[Redis, Depends(get_redis)]
AgencyDep = Annotated[uuid.UUID, Depends(current_agency_id)]


def denylist_key(jti: str) -> str:
    """Redis key marking a logged-out session token; expires with the token."""
    return f"hireops:auth:denied_jti:{jti}"


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    agency_id: uuid.UUID
    email: str
    role: UserRole
    slack_user_id: str | None
    jti: str
    expires_at_ts: float

    @property
    def actor(self) -> str:
        """How this user appears in `audit_log.actor`, `jobs.created_by` and `decided_by`."""
        return f"user:{self.id}"


def _unauthenticated() -> HTTPException:
    return HTTPException(401, "Not authenticated")


async def current_user(
    request: Request, session: SessionDep, settings: SettingsDep, redis: RedisDep
) -> CurrentUser:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise _unauthenticated()
    try:
        claims = decode_session_token(token, secret=settings.require_jwt_secret())
    except InvalidTokenError:
        raise _unauthenticated() from None
    try:
        denied = await redis.exists(denylist_key(claims.jti))
    except RedisError as exc:  # fail closed: a logged-out token must never slip through
        logger.warning("session deny-list check failed: %s", exc)
        raise HTTPException(503, "Authentication is temporarily unavailable") from None
    if denied:
        raise _unauthenticated()
    user = await session.get(User, claims.user_id)
    if user is None or not user.is_active:
        raise _unauthenticated()
    if request.method not in SAFE_METHODS and not csrf_matches(
        request.cookies.get(CSRF_COOKIE), request.headers.get(CSRF_HEADER)
    ):
        raise HTTPException(403, "CSRF token missing or invalid")
    return CurrentUser(
        id=user.id,
        agency_id=user.agency_id,
        email=user.email,
        role=UserRole(user.role),
        slack_user_id=user.slack_user_id,
        jti=claims.jti,
        expires_at_ts=claims.expires_at.timestamp(),
    )


CurrentUserDep = Annotated[CurrentUser, Depends(current_user)]


def require_role(*roles: UserRole) -> Callable[..., Coroutine[Any, Any, CurrentUser]]:
    allowed = frozenset(roles)

    async def check(user: CurrentUserDep) -> CurrentUser:
        if user.role not in allowed:
            raise HTTPException(403, "Not allowed for your role")
        return user

    return check


# Admins can do everything recruiters can, plus user management (SPEC §5 Phase 4).
RecruiterDep = Annotated[CurrentUser, Depends(require_role(UserRole.RECRUITER, UserRole.ADMIN))]
AdminDep = Annotated[CurrentUser, Depends(require_role(UserRole.ADMIN))]
