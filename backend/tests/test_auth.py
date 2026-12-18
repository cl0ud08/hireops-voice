"""Phase 4 auth API: login, logout, /auth/me, cookies, CSRF, rate limit, deny-list."""

import asyncio
import json
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie

import httpx
import jwt
import pytest
import redis
from conftest import TEST_JWT_SECRET, TEST_PASSWORD, Api, create_user, flush_test_redis
from fastapi.testclient import TestClient
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from hireops.api import auth as auth_module
from hireops.api.auth import failures_key
from hireops.api.deps import denylist_key
from hireops.api.main import create_app
from hireops.core.security import create_session_token

EMAIL = "asha@example.com"


@pytest.fixture
def api(anon_api: Api) -> Api:
    """These tests start logged out."""
    return anon_api


def _set_cookies(response) -> dict[str, SimpleCookie]:  # noqa: ANN001
    cookies = {}
    for header in response.headers.get_list("set-cookie"):
        cookie = SimpleCookie()
        cookie.load(header)
        cookies.update({name: morsel for name, morsel in cookie.items()})
    return cookies


def _redis(api: Api) -> redis.Redis:
    return redis.Redis.from_url(api.settings.redis_url, decode_responses=True)


def _audit(api: Api, action: str) -> list:
    return api.db.fetch(
        "SELECT actor, payload FROM audit_log WHERE action = $1 ORDER BY id", action
    )


# --- login --------------------------------------------------------------------------------------


def test_login_sets_session_and_csrf_cookies(api: Api) -> None:
    user_id = create_user(api.db, EMAIL, role="admin", slack_user_id="U0ASHA")

    response = api.login(EMAIL)

    assert response.status_code == 200
    assert response.json() == {
        "id": user_id,
        "email": EMAIL,
        "role": "admin",
        "slack_user_id": "U0ASHA",
    }
    cookies = _set_cookies(response)
    session, csrf = cookies["hireops_session"], cookies["hireops_csrf"]
    assert session["httponly"] is True
    assert not csrf["httponly"]  # the page reads it to send X-CSRF-Token
    for morsel in (session, csrf):
        assert morsel["samesite"].lower() == "lax"
        assert morsel["path"] == "/"
        assert morsel["max-age"] == str(8 * 60 * 60)
        assert not morsel["secure"]  # AUTH_COOKIE_SECURE=false in tests (plain http)
    assert session.value != csrf.value


def test_login_audit_entry(api: Api) -> None:
    user_id = create_user(api.db, EMAIL)

    api.login(EMAIL)

    [entry] = _audit(api, "auth.login")
    payload = json.loads(entry["payload"])
    assert entry["actor"] == f"user:{user_id}"
    assert payload["user_id"] == user_id
    assert payload["rehashed"] is False
    assert payload["jti"]


def test_secure_cookie_flag_follows_setting(api: Api) -> None:
    create_user(api.db, EMAIL)
    settings = api.settings.model_copy(update={"auth_cookie_secure": True})

    with TestClient(create_app(settings)) as client:
        response = client.post("/auth/login", json={"email": EMAIL, "password": TEST_PASSWORD})

    assert response.status_code == 200
    assert all(morsel["secure"] for morsel in _set_cookies(response).values())


def test_login_email_is_case_insensitive(api: Api) -> None:
    create_user(api.db, EMAIL)

    assert api.login("  Asha@Example.COM ").status_code == 200


def test_me_returns_the_logged_in_user(api: Api) -> None:
    user_id = api.login_as("recruiter")

    response = api.client.get("/auth/me")

    assert response.status_code == 200
    assert response.json()["id"] == user_id
    assert response.json()["role"] == "recruiter"


def test_me_without_session_is_401(api: Api) -> None:
    assert api.client.get("/auth/me").status_code == 401


@pytest.mark.parametrize("case", ["unknown_email", "wrong_password", "inactive"])
def test_failed_logins_look_identical(api: Api, case: str) -> None:
    create_user(api.db, EMAIL, is_active=case != "inactive")
    email = "nobody@example.com" if case == "unknown_email" else EMAIL
    password = "wrong-password-123" if case == "wrong_password" else TEST_PASSWORD

    response = api.login(email, password)

    assert response.status_code == 401
    assert response.json() == {"detail": "Incorrect email or password"}
    assert "set-cookie" not in response.headers
    [entry] = _audit(api, "auth.login_failed")
    payload = json.loads(entry["payload"])
    assert entry["actor"] == "anonymous"
    assert payload["reason"] == case
    assert "@" not in json.dumps(payload)  # never the email address itself


def test_outdated_hash_is_upgraded_at_login(api: Api) -> None:
    user_id = create_user(api.db, EMAIL)
    weak = PasswordHash((Argon2Hasher(time_cost=1, memory_cost=8192),)).hash(TEST_PASSWORD)
    api.db.execute("UPDATE users SET password_hash = $1", weak)

    assert api.login(EMAIL).status_code == 200

    stored = api.db.fetchval("SELECT password_hash FROM users WHERE id = $1::uuid", user_id)
    assert stored != weak
    assert json.loads(_audit(api, "auth.login")[0]["payload"])["rehashed"] is True
    api.logout_client()
    assert api.login(EMAIL).status_code == 200  # the upgraded hash still verifies


@pytest.mark.parametrize(
    "body",
    [
        {"email": EMAIL},
        {"email": EMAIL, "password": ""},
        {"email": EMAIL, "password": "x" * 129},
        {"email": EMAIL, "password": "p", "role": "admin"},
    ],
)
def test_invalid_login_body_is_422(api: Api, body: dict) -> None:
    assert api.client.post("/auth/login", json=body).status_code == 422


# --- rate limit ---------------------------------------------------------------------------------


def test_fifth_failure_locks_the_email_for_15_minutes(api: Api) -> None:
    create_user(api.db, EMAIL)
    create_user(api.db, "ravi@example.com")

    for _ in range(5):
        assert api.login(EMAIL, "wrong-password-123").status_code == 401

    locked = api.login(EMAIL)  # even the right password
    assert locked.status_code == 429
    assert 0 < int(locked.headers["retry-after"]) <= 15 * 60
    assert 0 < _redis(api).ttl(failures_key(EMAIL)) <= 15 * 60
    assert api.login("ravi@example.com").status_code == 200  # other emails unaffected
    assert len(_audit(api, "auth.login_failed")) == 5  # the 429s are not counted again

    _redis(api).delete(failures_key(EMAIL))  # the window ends
    api.logout_client()
    assert api.login(EMAIL).status_code == 200


def test_concurrent_failed_logins_never_exceed_the_limit(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_user(api.db, EMAIL)
    in_flight = peak = 0
    lock = threading.Lock()
    real_verify = auth_module.verify_password

    def slow_verify(password: str, stored: str) -> tuple[bool, str | None]:
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            time.sleep(0.2)  # hold the check open so the burst overlaps
            return real_verify(password, stored)
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(auth_module, "verify_password", slow_verify)
    body = {"email": EMAIL, "password": "wrong-password-123"}

    async def burst() -> list[httpx.Response]:
        app = create_app(api.settings)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await asyncio.gather(
                    *(client.post("/auth/login", json=body) for _ in range(20))
                )

    statuses = sorted(r.status_code for r in asyncio.run(burst()))

    assert peak > 1  # the password checks really ran at the same time
    assert statuses == [401] * 5 + [429] * 15
    assert len(_audit(api, "auth.login_failed")) == 5
    assert api.login(EMAIL).status_code == 429  # still locked, even with the right password


def test_successful_login_clears_the_failure_count(api: Api) -> None:
    create_user(api.db, EMAIL)
    for _ in range(4):
        api.login(EMAIL, "wrong-password-123")

    assert api.login(EMAIL).status_code == 200
    assert _redis(api).get(failures_key(EMAIL)) is None


def test_unknown_emails_are_rate_limited_too(api: Api) -> None:
    for _ in range(5):
        api.login("nobody@example.com", "wrong-password-123")

    assert api.login("nobody@example.com", "wrong-password-123").status_code == 429


# --- logout and the deny-list -------------------------------------------------------------------


def test_logout_clears_cookies_and_denies_the_token(api: Api) -> None:
    user_id = api.login_as("recruiter")
    token = api.client.cookies["hireops_session"]
    csrf = api.client.cookies["hireops_csrf"]

    response = api.client.post("/auth/logout")

    assert response.status_code == 204
    cleared = _set_cookies(response)
    assert cleared["hireops_session"]["max-age"] == "0"
    assert cleared["hireops_csrf"]["max-age"] == "0"
    [entry] = _audit(api, "auth.logout")
    jti = json.loads(entry["payload"])["jti"]
    assert entry["actor"] == f"user:{user_id}"
    assert 8 * 60 * 60 - 60 < _redis(api).ttl(denylist_key(jti)) <= 8 * 60 * 60

    # A copy of the old token (e.g. stolen) no longer works.
    api.client.cookies.set("hireops_session", token)
    api.client.cookies.set("hireops_csrf", csrf)
    assert api.client.get("/auth/me").status_code == 401


def test_logout_needs_a_session(api: Api) -> None:
    assert api.client.post("/auth/logout").status_code == 401


def test_other_sessions_survive_a_logout(api: Api) -> None:
    create_user(api.db, EMAIL)
    api.login(EMAIL)
    first = (api.client.cookies["hireops_session"], api.client.cookies["hireops_csrf"])
    api.logout_client()
    api.login(EMAIL)

    assert api.client.post("/auth/logout").status_code == 204

    api.client.cookies.set("hireops_session", first[0])
    assert api.client.get("/auth/me").status_code == 200


# --- CSRF ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("header", [None, "", "wrong-token"])
def test_state_changing_request_without_matching_csrf_is_403(api: Api, header) -> None:  # noqa: ANN001
    api.login_as("recruiter")
    if header is None:
        api.client.headers.pop("X-CSRF-Token")
    else:
        api.client.headers["X-CSRF-Token"] = header

    response = api.client.post("/auth/logout")

    assert response.status_code == 403
    assert response.json() == {"detail": "CSRF token missing or invalid"}
    assert api.client.get("/auth/me").status_code == 200  # still logged in; safe method


def test_csrf_header_without_cookie_is_403(api: Api) -> None:
    api.login_as("recruiter")
    del api.client.cookies["hireops_csrf"]

    assert api.client.post("/auth/logout").status_code == 403


# --- session checks on every request ------------------------------------------------------------


def _use_token(api: Api, token: str) -> None:
    api.client.cookies.set("hireops_session", token)


def test_expired_token_is_401(api: Api) -> None:
    user_id = create_user(api.db, EMAIL)
    token, _ = create_session_token(
        uuid.UUID(user_id),
        secret=TEST_JWT_SECRET,
        ttl=timedelta(minutes=1),
        now=datetime.now(UTC) - timedelta(minutes=2),
    )
    _use_token(api, token)

    assert api.client.get("/auth/me").status_code == 401


def test_token_signed_with_another_secret_is_401(api: Api) -> None:
    user_id = create_user(api.db, EMAIL)
    token, _ = create_session_token(
        uuid.UUID(user_id), secret="another-secret-not-real-" + "0" * 40, ttl=timedelta(hours=1)
    )
    _use_token(api, token)

    assert api.client.get("/auth/me").status_code == 401


def test_token_for_a_deleted_user_is_401(api: Api) -> None:
    api.login_as("recruiter")
    api.db.execute("DELETE FROM audit_log")
    api.db.execute("DELETE FROM users")

    assert api.client.get("/auth/me").status_code == 401


def test_deactivation_takes_effect_immediately(api: Api) -> None:
    user_id = api.login_as("recruiter")

    api.db.execute("UPDATE users SET is_active = false WHERE id = $1::uuid", user_id)

    assert api.client.get("/auth/me").status_code == 401


def test_role_change_takes_effect_immediately(api: Api) -> None:
    user_id = api.login_as("recruiter")

    api.db.execute("UPDATE users SET role = 'admin' WHERE id = $1::uuid", user_id)

    assert api.client.get("/auth/me").json()["role"] == "admin"


# --- failure modes ------------------------------------------------------------------------------


def test_redis_down_fails_closed(api: Api) -> None:
    user_id = create_user(api.db, EMAIL)
    token, _ = create_session_token(uuid.UUID(user_id), secret=TEST_JWT_SECRET, ttl=timedelta(1))
    settings = api.settings.model_copy(update={"redis_url": "redis://127.0.0.1:9/15"})

    with TestClient(create_app(settings)) as client:
        login = client.post("/auth/login", json={"email": EMAIL, "password": TEST_PASSWORD})
        client.cookies.set("hireops_session", token)
        me = client.get("/auth/me")

    assert login.status_code == 503
    assert me.status_code == 503


def test_api_refuses_to_start_without_jwt_secret(api: Api) -> None:
    settings = api.settings.model_copy(update={"jwt_secret": None})

    with pytest.raises(ValueError, match="JWT_SECRET is not set"):
        with TestClient(create_app(settings)):
            pass


def test_flush_only_touches_the_test_redis_database(api: Api) -> None:
    bad = api.settings.model_copy(update={"redis_url": "redis://localhost:6379/0"})

    with pytest.raises(AssertionError):
        flush_test_redis(bad)


def test_session_token_lifetime_is_eight_hours(api: Api) -> None:
    api.login_as("recruiter")
    token = api.client.cookies["hireops_session"]

    payload = jwt.decode(token, TEST_JWT_SECRET, algorithms=["HS256"])
    assert payload["exp"] - payload["iat"] == 8 * 60 * 60
    assert abs(payload["iat"] - time.time()) < 60
