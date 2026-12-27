"""Phase 4 acceptance: unauthenticated and wrong-role requests are rejected, on every route.

`test_every_route_is_public_or_protected` is the guard for future endpoints: a new route
fails it until it is either listed in PUBLIC or depends on `current_user`.
"""

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from conftest import TEST_JWT_SECRET, Api, create_user
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts

from hireops.api.deps import current_user
from hireops.api.main import create_app
from hireops.core.security import create_session_token

# Reachable without a session, each for a reason:
PUBLIC = {
    ("GET", "/health"),  # load balancer / uptime checks; reports dependency status only
    ("POST", "/auth/login"),
    ("POST", "/slack/events"),  # Slack-signed; approvers are checked against linked users
}
# FastAPI's own documentation routes (no data); revisit before deployment (Phase 9).
DOCS = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}

JOB = "00000000-0000-4000-8000-0000000000aa"
USER = "00000000-0000-4000-8000-0000000000bb"
# Every protected route, with a request that would succeed for an allowed user.
PROTECTED = {
    ("GET", "/auth/me"): {},
    ("POST", "/auth/logout"): {},
    ("POST", "/auth/mcp-token"): {},
    ("POST", "/jobs"): {"json": {"title": "T", "jd_text": "D"}},
    ("POST", "/jobs/{job_id}/applications"): {
        "files": {"file": ("r.pdf", b"%PDF-1.4 tiny", "application/pdf")}
    },
    ("POST", "/jobs/{job_id}/shortlist"): {},
    ("POST", "/users"): {
        "json": {"email": "new@example.com", "password": "a-long-password", "role": "recruiter"}
    },
    ("GET", "/users"): {},
    ("PATCH", "/users/{user_id}"): {"json": {"is_active": False}},
}
ADMIN_ONLY = [("POST", "/users"), ("GET", "/users"), ("PATCH", "/users/{user_id}")]


@pytest.fixture
def api(anon_api: Api) -> Api:
    return anon_api


def _depends_on_current_user(dependant: Dependant) -> bool:
    return any(
        d.call is current_user or _depends_on_current_user(d) for d in dependant.dependencies
    )


def _routes() -> dict[tuple[str, str], APIRoute]:
    """Every route as served (router prefixes applied), keyed by (method, path)."""
    routes = {}
    for context in iter_route_contexts(create_app().routes):
        route = context.original_route
        if isinstance(route, APIRoute):
            for method in context.methods or ():
                routes[(method, context.path)] = route
        else:
            assert context.path in DOCS, context.path
    return routes


def test_every_route_is_public_or_protected() -> None:
    routes = _routes()

    unlisted = set(routes) - PUBLIC - set(PROTECTED)
    assert not unlisted, f"new routes must be added to PUBLIC or PROTECTED: {unlisted}"
    for key in PROTECTED:
        assert _depends_on_current_user(routes[key].dependant), f"{key} is not protected"
    for key in PUBLIC:
        assert not _depends_on_current_user(routes[key].dependant), f"{key} needs a session"


def _send(api: Api, route: tuple[str, str]):  # noqa: ANN202
    method, path = route
    return api.client.request(method, path.format(job_id=JOB, user_id=USER), **PROTECTED[route])


def _counts(api: Api) -> tuple[int, int, int, int]:
    return (
        api.db.fetchval("SELECT count(*) FROM jobs"),
        api.db.fetchval("SELECT count(*) FROM users WHERE email = 'new@example.com'"),
        api.db.fetchval("SELECT count(*) FROM applications"),
        api.db.fetchval("SELECT count(*) FROM audit_log WHERE action NOT LIKE 'auth.%'"),
    )


def _payload(user_id: str, **overrides) -> dict:
    now = datetime.now(UTC)
    return {"sub": user_id, "iat": now, "exp": now + timedelta(hours=1), "jti": "j"} | overrides


def _token(api: Api, case: str) -> str:
    """A session cookie value that must be refused, for each way a session can be bad."""
    user_id = create_user(api.db, f"{case}@example.com", is_active=case != "deactivated")
    if case == "expired":
        return jwt.encode(_payload(user_id, exp=datetime.now(UTC) - timedelta(1)), TEST_JWT_SECRET)
    if case == "wrong_key":
        return jwt.encode(_payload(user_id), "another-secret-not-real-" + "0" * 40)
    if case == "alg_none":
        return jwt.encode(_payload(user_id), None, algorithm="none")
    if case == "tampered":
        token, _ = create_session_token(
            uuid.UUID(user_id), secret=TEST_JWT_SECRET, ttl=timedelta(hours=1)
        )
        header, _, signature = token.split(".")
        other = jwt.encode(_payload(str(uuid.uuid4())), TEST_JWT_SECRET).split(".")[1]
        return f"{header}.{other}.{signature}"
    token, _ = create_session_token(
        uuid.UUID(user_id), secret=TEST_JWT_SECRET, ttl=timedelta(hours=1)
    )
    if case == "deleted_user":
        api.db.execute("DELETE FROM users WHERE id = $1::uuid", user_id)
    return token  # "deactivated": a valid token for an inactive user


BAD_SESSIONS = ["expired", "wrong_key", "alg_none", "tampered", "deleted_user", "deactivated"]


@pytest.mark.parametrize("route", list(PROTECTED), ids=lambda r: f"{r[0]} {r[1]}")
def test_no_session_is_401(api: Api, route: tuple[str, str]) -> None:
    response = _send(api, route)

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert _counts(api) == (0, 0, 0, 0)


@pytest.mark.parametrize("case", BAD_SESSIONS)
@pytest.mark.parametrize("route", list(PROTECTED), ids=lambda r: f"{r[0]} {r[1]}")
def test_bad_session_is_401(api: Api, route: tuple[str, str], case: str) -> None:
    api.client.cookies.set("hireops_session", _token(api, case))
    api.client.cookies.set("hireops_csrf", "csrf")
    api.client.headers["X-CSRF-Token"] = "csrf"

    response = _send(api, route)

    assert response.status_code == 401
    assert _counts(api) == (0, 0, 0, 0)


@pytest.mark.parametrize(
    "route", [r for r in PROTECTED if r[0] != "GET"], ids=lambda r: f"{r[0]} {r[1]}"
)
def test_missing_csrf_header_is_403(api: Api, route: tuple[str, str]) -> None:
    api.login_as("recruiter")
    api.client.headers.pop("X-CSRF-Token")

    response = _send(api, route)

    assert response.status_code == 403
    assert _counts(api) == (0, 0, 0, 0)


def test_unauthenticated_upload_stores_no_file(api: Api) -> None:
    _send(api, ("POST", "/jobs/{job_id}/applications"))

    storage = api.settings.storage_dir
    assert not storage.exists() or not any(p.is_file() for p in storage.rglob("*"))


@pytest.mark.parametrize("role", ["recruiter", "admin"])
def test_recruiter_routes_allow_recruiters_and_admins(api: Api, role: str) -> None:
    user_id = api.login_as(role)

    created = api.client.post("/jobs", json={"title": "T", "jd_text": "D"})

    assert created.status_code == 201
    job = created.json()["id"]
    assert api.db.fetchval("SELECT created_by FROM jobs") == f"user:{user_id}"
    upload = api.client.post(
        f"/jobs/{job}/applications", files={"file": ("r.pdf", b"not a pdf", "application/pdf")}
    )
    assert upload.status_code == 415  # past auth: rejected for the file itself
    shortlist = api.client.post(f"/jobs/{job}/shortlist")
    assert shortlist.status_code == 503  # past auth: Slack is not configured in this app


@pytest.mark.parametrize("route", ADMIN_ONLY, ids=lambda r: f"{r[0]} {r[1]}")
def test_recruiter_on_admin_routes_is_403(api: Api, route: tuple[str, str]) -> None:
    api.login_as("recruiter")
    target = create_user(api.db, "target@example.com")

    method, path = route
    response = api.client.request(method, path.format(user_id=target), **PROTECTED[route])

    assert response.status_code == 403
    assert response.json() == {"detail": "Not allowed for your role"}
    assert _counts(api) == (0, 0, 0, 0)
    assert api.db.fetchval("SELECT is_active FROM users WHERE id = $1::uuid", target) is True


@pytest.mark.parametrize("route", ADMIN_ONLY, ids=lambda r: f"{r[0]} {r[1]}")
def test_admin_on_admin_routes_is_allowed(api: Api, route: tuple[str, str]) -> None:
    api.login_as("admin")
    target = create_user(api.db, "target@example.com")

    method, path = route
    response = api.client.request(method, path.format(user_id=target), **PROTECTED[route])

    assert response.status_code in (200, 201)
