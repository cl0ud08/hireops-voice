"""Passwords, session tokens and CSRF tokens (Phase 4). No I/O: the API layer uses these.

- Passwords: Argon2id via pwdlib's recommended hasher (as in FastAPI's security tutorial).
  `verify_password` also returns a new hash when the stored one uses outdated parameters.
  `verify_dummy` spends the same time on an unknown email as on a wrong password, so login
  timing doesn't reveal which emails have accounts.
- Session tokens: PyJWT, HS256 only (the accepted algorithm is pinned, so `alg: none` and
  algorithm-swap tokens are refused). Claims: `sub` (user id), `iat`, `exp`, `jti`. The token
  carries no role or agency: the API reads those, and `is_active`, from the database on every
  request, so a role change or deactivation applies at once.
- CSRF: a random token for the double-submit cookie, compared in constant time.
"""

import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache

import jwt
from pwdlib import PasswordHash

ALGORITHM = "HS256"
REQUIRED_CLAIMS = ["sub", "iat", "exp", "jti"]
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128  # bounds the hashing work one request can cause


class InvalidTokenError(Exception):
    """The session token is missing a claim, expired, tampered with or otherwise unusable."""


@cache
def _hasher() -> PasswordHash:
    return PasswordHash.recommended()


@cache
def _dummy_hash() -> str:
    return _hasher().hash(secrets.token_urlsafe(16))


def normalize_email(email: str) -> str:
    return email.strip().lower()


def hash_password(password: str) -> str:
    return _hasher().hash(password)


def verify_password(password: str, password_hash: str) -> tuple[bool, str | None]:
    """(matches, new hash to store or None). A malformed stored hash counts as no match."""
    try:
        return _hasher().verify_and_update(password, password_hash)
    except Exception:  # pwdlib's UnknownHashError and friends: never let it log anyone in
        return False, None


def verify_dummy(password: str) -> None:
    """Hash work equal to a real check, for logins whose email has no active account."""
    _hasher().verify(password, _dummy_hash())


@dataclass(frozen=True)
class SessionClaims:
    user_id: uuid.UUID
    jti: str
    expires_at: datetime


def create_session_token(
    user_id: uuid.UUID, *, secret: str, ttl: timedelta, now: datetime | None = None
) -> tuple[str, SessionClaims]:
    issued_at = (now or datetime.now(UTC)).replace(microsecond=0)
    claims = SessionClaims(user_id, secrets.token_urlsafe(16), issued_at + ttl)
    payload = {
        "sub": str(user_id),
        "iat": issued_at,
        "exp": claims.expires_at,
        "jti": claims.jti,
    }
    return jwt.encode(payload, secret, algorithm=ALGORITHM), claims


def decode_session_token(token: str, *, secret: str) -> SessionClaims:
    try:
        payload = jwt.decode(
            token, secret, algorithms=[ALGORITHM], options={"require": REQUIRED_CLAIMS}
        )
        return SessionClaims(
            user_id=uuid.UUID(payload["sub"]),
            jti=str(payload["jti"]),
            expires_at=datetime.fromtimestamp(payload["exp"], UTC),
        )
    except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
        raise InvalidTokenError(str(exc)) from exc


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_matches(cookie_value: str | None, header_value: str | None) -> bool:
    if not cookie_value or not header_value:
        return False
    return hmac.compare_digest(cookie_value.encode(), header_value.encode())
