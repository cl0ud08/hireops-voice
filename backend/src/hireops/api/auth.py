"""POST /auth/login, POST /auth/logout, GET /auth/me (Phase 4), POST /auth/mcp-token (Phase 5).

Login sets two cookies: the session JWT (`hireops_session`: HttpOnly, SameSite=Lax, Secure
from AUTH_COOKIE_SECURE) and the CSRF token (`hireops_csrf`: readable by the page, same
flags otherwise), which clients echo in `X-CSRF-Token` on every state-changing request.

Unknown email, inactive account and wrong password all get the same 401 and the same hash
work. Login attempts are counted per email in Redis, atomically, before the password is
checked: after 5 failures within 15 minutes (counted from the first) the email gets 429 with
Retry-After until the window ends; a successful login clears the count. Logout puts the
token's `jti` on a Redis deny-list until the token would have expired.

`POST /auth/mcp-token` gives a logged-in recruiter or admin a bearer token for the MCP ATS
server only (audience MCP_RESOURCE_URL, scope `ats`, MCP_USER_TOKEN_TTL_MINUTES). It is shown
once, never stored, and its issue is audited. It doesn't bypass anything: MCP writes still need
an approved `ats_write` approval.
"""

import asyncio
import hashlib
import logging
import math
import time
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from redis.exceptions import RedisError
from sqlalchemy import select

from hireops.api.deps import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    CurrentUserDep,
    RedisDep,
    SessionDep,
    SettingsDep,
    denylist_key,
)
from hireops.core.config import Settings
from hireops.core.security import (
    MAX_PASSWORD_LENGTH,
    MCP_SCOPE,
    create_mcp_token,
    create_session_token,
    new_csrf_token,
    normalize_email,
    verify_dummy,
    verify_password,
)
from hireops.db import audit
from hireops.db.models import DEFAULT_AGENCY_ID, User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

MAX_LOGIN_FAILURES = 5
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
ANONYMOUS_ACTOR = "anonymous"


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Annotated[str, StringConstraints(min_length=3, max_length=320)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=MAX_PASSWORD_LENGTH)]


class MeOut(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    slack_user_id: str | None


class McpTokenOut(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_at: datetime
    resource: str  # the MCP server URL the token is valid for (its audience)
    scope: str


def email_digest(email: str) -> str:
    """Identifies an email in Redis keys and audit payloads without storing the address."""
    return hashlib.sha256(email.encode()).hexdigest()[:32]


def failures_key(email: str) -> str:
    return f"hireops:auth:login_failures:{email_digest(email)}"


def _set_cookie(response: Response, settings: Settings, name: str, value: str, *, httponly: bool):
    response.set_cookie(
        name,
        value,
        max_age=settings.auth_token_ttl_minutes * 60,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=httponly,
        samesite="lax",
    )


def _clear_cookies(response: Response, settings: Settings) -> None:
    for name, httponly in ((SESSION_COOKIE, True), (CSRF_COOKIE, False)):
        response.delete_cookie(
            name, path="/", secure=settings.auth_cookie_secure, httponly=httponly, samesite="lax"
        )


@router.post("/login", response_model=MeOut)
async def login(
    body: LoginIn, response: Response, session: SessionDep, settings: SettingsDep, redis: RedisDep
) -> MeOut:
    email = normalize_email(body.email)
    key = failures_key(email)
    try:
        # Atomic: count this attempt first (the window starts at the first one), then compare.
        # Concurrent attempts each get a distinct count, so at most MAX_LOGIN_FAILURES are
        # ever checked per window. A successful login deletes the counter.
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, LOGIN_FAILURE_WINDOW_SECONDS, nx=True)
            attempts, _ = await pipe.execute()
        if attempts > MAX_LOGIN_FAILURES:
            retry_after = max(await redis.ttl(key), 1)
            raise HTTPException(
                429, "Too many failed logins; try again later", {"Retry-After": str(retry_after)}
            )
    except RedisError as exc:  # fail closed: the limit can't be checked
        logger.warning("login rate-limit check failed: %s", exc)
        raise HTTPException(503, "Authentication is temporarily unavailable") from None

    user = await session.scalar(select(User).where(User.email == email))
    # Argon2 is deliberately slow CPU work: run it off the event loop.
    if user is not None and user.is_active:
        ok, new_hash = await asyncio.to_thread(verify_password, body.password, user.password_hash)
    else:
        await asyncio.to_thread(verify_dummy, body.password)
        ok, new_hash = False, None

    if not ok:
        payload: dict[str, str] = {"email_sha256": email_digest(email)}
        if user is not None:
            payload["user_id"] = str(user.id)
            payload["reason"] = "inactive" if not user.is_active else "wrong_password"
        else:
            payload["reason"] = "unknown_email"
        audit.record(
            session,
            agency_id=user.agency_id if user is not None else DEFAULT_AGENCY_ID,
            actor=ANONYMOUS_ACTOR,
            action="auth.login_failed",
            payload=payload,
        )
        await session.commit()
        raise HTTPException(401, "Incorrect email or password")

    assert user is not None
    if new_hash is not None:
        user.password_hash = new_hash  # outdated hash parameters: upgraded on this login
    token, claims = create_session_token(
        user.id,
        secret=settings.require_jwt_secret(),
        ttl=timedelta(minutes=settings.auth_token_ttl_minutes),
    )
    audit.record(
        session,
        agency_id=user.agency_id,
        actor=f"user:{user.id}",
        action="auth.login",
        payload={"user_id": str(user.id), "jti": claims.jti, "rehashed": new_hash is not None},
    )
    await session.commit()
    try:
        await redis.delete(key)
    except RedisError as exc:  # the stale count expires on its own
        logger.warning("login failure count not cleared: %s", exc)
    _set_cookie(response, settings, SESSION_COOKIE, token, httponly=True)
    _set_cookie(response, settings, CSRF_COOKIE, new_csrf_token(), httponly=False)
    return MeOut(id=user.id, email=user.email, role=user.role, slack_user_id=user.slack_user_id)


@router.post("/logout", status_code=204)
async def logout(
    user: CurrentUserDep,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    redis: RedisDep,
) -> Response:
    remaining = math.ceil(user.expires_at_ts - time.time())
    try:
        await redis.set(denylist_key(user.jti), "1", ex=max(remaining, 1))
    except RedisError as exc:  # fail closed: don't report a logout that didn't take effect
        logger.warning("logout deny-list write failed: %s", exc)
        raise HTTPException(503, "Authentication is temporarily unavailable") from None
    audit.record(
        session,
        agency_id=user.agency_id,
        actor=user.actor,
        action="auth.logout",
        payload={"user_id": str(user.id), "jti": user.jti},
    )
    await session.commit()
    response.status_code = 204
    _clear_cookies(response, settings)
    return response


@router.get("/me", response_model=MeOut)
async def me(user: CurrentUserDep) -> MeOut:
    return MeOut(
        id=user.id, email=user.email, role=user.role.value, slack_user_id=user.slack_user_id
    )


@router.post("/mcp-token", response_model=McpTokenOut)
async def mcp_token(
    user: CurrentUserDep, response: Response, session: SessionDep, settings: SettingsDep
) -> McpTokenOut:
    token, claims = create_mcp_token(
        str(user.id),
        secret=settings.require_jwt_secret(),
        audience=settings.mcp_resource_url,
        ttl=timedelta(minutes=settings.mcp_user_token_ttl_minutes),
    )
    audit.record(
        session,
        agency_id=user.agency_id,
        actor=user.actor,
        action="auth.mcp_token_issued",
        payload={
            "user_id": str(user.id),
            "jti": claims.jti,
            "audience": claims.audience,
            "expires_at": claims.expires_at.isoformat(),
        },
    )
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return McpTokenOut(
        access_token=token,
        expires_at=claims.expires_at,
        resource=claims.audience,
        scope=MCP_SCOPE,
    )
