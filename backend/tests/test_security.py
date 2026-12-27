"""core/security.py: password hashing, session tokens and CSRF tokens."""

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from hireops.core import security
from hireops.core.security import (
    InvalidTokenError,
    create_session_token,
    csrf_matches,
    decode_session_token,
    hash_password,
    normalize_email,
    verify_password,
)

SECRET = "unit-test-secret-not-real-" + "0123456789abcdef" * 3  # 74 bytes: no key-length warning
TTL = timedelta(hours=8)


def test_password_round_trip() -> None:
    stored = hash_password("correct horse battery")

    assert stored.startswith("$argon2id$")
    assert "correct horse battery" not in stored
    assert verify_password("correct horse battery", stored) == (True, None)
    assert verify_password("wrong horse battery", stored) == (False, None)


def test_same_password_hashes_differently() -> None:
    assert hash_password("correct horse battery") != hash_password("correct horse battery")


def test_outdated_hash_is_upgraded_on_verify() -> None:
    weak = PasswordHash((Argon2Hasher(time_cost=1, memory_cost=8192),)).hash("correct horse")

    matches, new_hash = verify_password("correct horse", weak)

    assert matches
    assert new_hash is not None and new_hash != weak
    assert verify_password("correct horse", new_hash) == (True, None)


@pytest.mark.parametrize("stored", ["", "not-a-hash", "$2b$12$truncated"])
def test_malformed_stored_hash_never_matches(stored: str) -> None:
    assert verify_password("anything", stored) == (False, None)


def test_dummy_verify_does_real_hash_work() -> None:
    security.verify_dummy("any password")  # no error, no result

    assert security._dummy_hash().startswith("$argon2id$")


def test_normalize_email() -> None:
    assert normalize_email("  Asha.Nair@Example.COM ") == "asha.nair@example.com"


def test_session_token_round_trip() -> None:
    user_id = uuid.uuid4()
    now = datetime.now(UTC)

    token, claims = create_session_token(user_id, secret=SECRET, ttl=TTL, now=now)
    decoded = decode_session_token(token, secret=SECRET)

    assert decoded == claims
    assert decoded.user_id == user_id
    assert decoded.expires_at == now.replace(microsecond=0) + TTL
    payload = jwt.decode(token, SECRET, algorithms=["HS256"])
    assert set(payload) == {"sub", "iat", "exp", "jti"}  # no role or agency in the token


def test_every_token_gets_its_own_jti() -> None:
    user_id = uuid.uuid4()

    _, first = create_session_token(user_id, secret=SECRET, ttl=TTL)
    _, second = create_session_token(user_id, secret=SECRET, ttl=TTL)

    assert first.jti != second.jti


def _payload(**overrides) -> dict:
    now = datetime.now(UTC)
    return {
        "sub": str(uuid.uuid4()),
        "iat": now,
        "exp": now + TTL,
        "jti": "a-jti",
    } | overrides


def _without(claim: str) -> dict:
    payload = _payload()
    del payload[claim]
    return payload


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(
            jwt.encode(_payload(exp=datetime.now(UTC) - timedelta(seconds=1)), SECRET, "HS256"),
            id="expired",
        ),
        pytest.param(
            jwt.encode(_payload(), "another-secret-not-real-" + "0" * 40, "HS256"), id="key"
        ),
        pytest.param(jwt.encode(_payload(), SECRET, "HS512"), id="hs512"),
        pytest.param(jwt.encode(_payload(), None, "none"), id="alg-none"),
        pytest.param(jwt.encode(_without("jti"), SECRET, "HS256"), id="no-jti"),
        pytest.param(jwt.encode(_without("exp"), SECRET, "HS256"), id="no-exp"),
        pytest.param(jwt.encode(_without("sub"), SECRET, "HS256"), id="no-sub"),
        pytest.param(jwt.encode(_without("iat"), SECRET, "HS256"), id="no-iat"),
        pytest.param(jwt.encode(_payload(sub="not-a-uuid"), SECRET, "HS256"), id="sub-not-uuid"),
        pytest.param("not.a.token", id="garbage"),
        pytest.param("", id="empty"),
    ],
)
def test_bad_tokens_are_refused(token: str) -> None:
    with pytest.raises(InvalidTokenError):
        decode_session_token(token, secret=SECRET)


def test_tampered_payload_is_refused() -> None:
    token, _ = create_session_token(uuid.uuid4(), secret=SECRET, ttl=TTL)
    header, _, signature = token.split(".")
    other, _ = create_session_token(uuid.uuid4(), secret=SECRET, ttl=TTL)
    forged = f"{header}.{other.split('.')[1]}.{signature}"

    with pytest.raises(InvalidTokenError):
        decode_session_token(forged, secret=SECRET)


def test_csrf_tokens() -> None:
    token = security.new_csrf_token()

    assert len(token) >= 32
    assert token != security.new_csrf_token()
    assert csrf_matches(token, token)
    assert not csrf_matches(token, token + "x")
    assert not csrf_matches(token, None)
    assert not csrf_matches(None, token)
    assert not csrf_matches("", "")
