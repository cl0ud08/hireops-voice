"""Phase 4 user management: admin-only /users endpoints and the create-user CLI."""

import json

import pytest
from conftest import TEST_PASSWORD, Api, create_user

from hireops.cli import users as cli

NEW = {"email": "Meena@Example.com", "password": "a-long-password", "role": "recruiter"}


@pytest.fixture
def admin(anon_api: Api) -> Api:
    anon_api.user_id = anon_api.login_as("admin")
    return anon_api


def _audit(api: Api, action: str) -> list[dict]:
    rows = api.db.fetch(
        "SELECT actor, payload FROM audit_log WHERE action = $1 ORDER BY id", action
    )
    return [{"actor": r["actor"], **json.loads(r["payload"])} for r in rows]


# --- POST /users ----------------------------------------------------------------------------------


def test_admin_creates_a_user_who_can_log_in(admin: Api) -> None:
    response = admin.client.post("/users", json=NEW | {"slack_user_id": "U0MEENA"})

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "meena@example.com"
    assert (body["role"], body["is_active"], body["slack_user_id"]) == (
        "recruiter",
        True,
        "U0MEENA",
    )
    assert "password" not in json.dumps(body) and "hash" not in json.dumps(body)
    assert _audit(admin, "user.created") == [
        {
            "actor": f"user:{admin.user_id}",
            "user_id": body["id"],
            "role": "recruiter",
            "slack_user_id": "U0MEENA",
        }
    ]
    stored = admin.db.fetchval("SELECT password_hash FROM users WHERE id = $1::uuid", body["id"])
    assert stored.startswith("$argon2id$")

    admin.logout_client()
    assert admin.login("meena@example.com", "a-long-password").status_code == 200


@pytest.mark.parametrize(
    "field",
    [
        {"email": "not-an-email"},
        {"password": "short"},
        {"password": "x" * 129},
        {"role": "owner"},
        {"slack_user_id": "C0CHANNEL"},
        {"slack_user_id": "u0lower"},
        {"is_admin": True},
    ],
)
def test_invalid_new_user_is_422(admin: Api, field: dict) -> None:
    assert admin.client.post("/users", json=NEW | field).status_code == 422
    assert admin.db.fetchval("SELECT count(*) FROM users") == 1  # only the admin


def test_duplicate_email_in_any_case_is_409(admin: Api) -> None:
    create_user(admin.db, "meena@example.com")

    response = admin.client.post("/users", json=NEW)

    assert response.status_code == 409
    assert response.json() == {"detail": "a user with that email already exists"}


def test_duplicate_slack_user_id_is_409(admin: Api) -> None:
    create_user(admin.db, "ravi@example.com", slack_user_id="U0TAKEN")

    response = admin.client.post("/users", json=NEW | {"slack_user_id": "U0TAKEN"})

    assert response.status_code == 409
    assert "Slack member id" in response.json()["detail"]
    assert not _audit(admin, "user.created")


# --- GET /users -----------------------------------------------------------------------------------


def test_admin_lists_users(admin: Api) -> None:
    create_user(admin.db, "ravi@example.com", slack_user_id="U0RAVI", is_active=False)

    response = admin.client.get("/users")

    assert response.status_code == 200
    listed = {u["email"]: u for u in response.json()}
    assert set(listed) == {"admin@example.com", "ravi@example.com"}
    assert listed["ravi@example.com"]["is_active"] is False
    assert listed["ravi@example.com"]["slack_user_id"] == "U0RAVI"
    assert "password_hash" not in response.text


# --- PATCH /users/{id} ----------------------------------------------------------------------------


def test_admin_links_promotes_and_deactivates(admin: Api) -> None:
    target = create_user(admin.db, "ravi@example.com")

    linked = admin.client.patch(f"/users/{target}", json={"slack_user_id": "U0RAVI"})
    promoted = admin.client.patch(f"/users/{target}", json={"role": "admin"})
    deactivated = admin.client.patch(f"/users/{target}", json={"is_active": False})
    unlinked = admin.client.patch(f"/users/{target}", json={"slack_user_id": None})

    assert [r.status_code for r in (linked, promoted, deactivated, unlinked)] == [200] * 4
    assert unlinked.json() | {"created_at": None} == {
        "id": target,
        "email": "ravi@example.com",
        "role": "admin",
        "is_active": False,
        "slack_user_id": None,
        "created_at": None,
    }
    changes = [entry["changes"] for entry in _audit(admin, "user.updated")]
    assert changes == [
        {"slack_user_id": {"from": None, "to": "U0RAVI"}},
        {"role": {"from": "recruiter", "to": "admin"}},
        {"is_active": {"from": True, "to": False}},
        {"slack_user_id": {"from": "U0RAVI", "to": None}},
    ]


def test_deactivated_user_is_logged_out_at_once(admin: Api) -> None:
    target = create_user(admin.db, "ravi@example.com")
    admin.client.patch(f"/users/{target}", json={"is_active": False})

    admin.logout_client()
    assert admin.login("ravi@example.com").status_code == 401


def test_patch_without_changes_writes_no_audit(admin: Api) -> None:
    target = create_user(admin.db, "ravi@example.com")

    response = admin.client.patch(f"/users/{target}", json={"role": "recruiter"})

    assert response.status_code == 200
    assert not _audit(admin, "user.updated")


@pytest.mark.parametrize(
    "body",
    [{"role": None}, {"is_active": None}, {"role": "owner"}, {"email": "x@example.com"}],
)
def test_invalid_patch_is_422(admin: Api, body: dict) -> None:
    target = create_user(admin.db, "ravi@example.com")

    assert admin.client.patch(f"/users/{target}", json=body).status_code == 422


def test_patch_unknown_user_is_404(admin: Api) -> None:
    response = admin.client.patch(
        "/users/00000000-0000-4000-8000-0000000000cc", json={"is_active": False}
    )

    assert response.status_code == 404


def test_patch_slack_id_already_linked_is_409(admin: Api) -> None:
    create_user(admin.db, "ravi@example.com", slack_user_id="U0TAKEN")
    target = create_user(admin.db, "kiran@example.com")

    response = admin.client.patch(f"/users/{target}", json={"slack_user_id": "U0TAKEN"})

    assert response.status_code == 409


@pytest.mark.parametrize("body", [{"role": "recruiter"}, {"is_active": False}])
def test_last_active_admin_cannot_be_demoted_or_deactivated(admin: Api, body: dict) -> None:
    response = admin.client.patch(f"/users/{admin.user_id}", json=body)

    assert response.status_code == 409
    assert response.json() == {"detail": "the agency must keep at least one active admin"}
    assert admin.client.get("/auth/me").json()["role"] == "admin"


def test_an_admin_can_step_down_when_another_admin_remains(admin: Api) -> None:
    create_user(admin.db, "second-admin@example.com", role="admin")

    response = admin.client.patch(f"/users/{admin.user_id}", json={"role": "recruiter"})

    assert response.status_code == 200
    assert admin.client.get("/users").status_code == 403  # the change applies at once


# --- CLI ------------------------------------------------------------------------------------------


def _prompts(*answers: str):  # noqa: ANN202
    replies = iter(answers)
    return lambda prompt: next(replies)


def _run(api: Api, argv: list[str], *answers: str) -> int:
    return cli.main(argv, settings=api.settings, read_password=_prompts(*answers))


def test_cli_creates_the_first_admin(anon_api: Api, capsys: pytest.CaptureFixture) -> None:
    argv = ["create", "--email", "Owner@Agency.in", "--role", "admin", "--slack-user-id", "U0OWN"]

    assert _run(anon_api, argv, TEST_PASSWORD, TEST_PASSWORD) == 0

    assert "created admin owner@agency.in" in capsys.readouterr().out
    row = anon_api.db.fetchrow("SELECT role, slack_user_id, password_hash FROM users")
    assert (row["role"], row["slack_user_id"]) == ("admin", "U0OWN")
    assert TEST_PASSWORD not in row["password_hash"]
    assert _audit(anon_api, "user.created")[0]["actor"] == "cli:users"
    assert anon_api.login("owner@agency.in").status_code == 200


@pytest.mark.parametrize(
    ("argv_extra", "answers", "error"),
    [
        ([], ("a-long-password", "another-password"), "passwords do not match"),
        ([], ("short", "short"), "password must be"),
        (["--slack-user-id", "C0NOPE"], (), "Slack member id"),
    ],
)
def test_cli_rejects_bad_input(
    anon_api: Api, capsys: pytest.CaptureFixture, argv_extra: list, answers: tuple, error: str
) -> None:
    argv = ["create", "--email", "owner@agency.in", "--role", "admin", *argv_extra]

    assert _run(anon_api, argv, *answers) == 1

    assert error in capsys.readouterr().err
    assert anon_api.db.fetchval("SELECT count(*) FROM users") == 0


def test_cli_reports_a_duplicate_email(anon_api: Api, capsys: pytest.CaptureFixture) -> None:
    create_user(anon_api.db, "owner@agency.in")
    argv = ["create", "--email", "owner@agency.in", "--role", "admin"]

    assert _run(anon_api, argv, TEST_PASSWORD, TEST_PASSWORD) == 1

    assert "already exists" in capsys.readouterr().err


def test_cli_password_is_never_an_argument() -> None:
    with pytest.raises(SystemExit):
        cli.main(["create", "--email", "a@b.in", "--role", "admin", "--password", "x"])


def test_cli_set_password_resets_and_clears_lockout(
    anon_api: Api, capsys: pytest.CaptureFixture
) -> None:
    user_id = create_user(anon_api.db, "owner@agency.in", role="admin")
    for _ in range(5):
        assert anon_api.login("owner@agency.in", "wrong-password").status_code == 401
    assert anon_api.login("owner@agency.in").status_code == 429  # locked out
    old_hash = anon_api.db.fetchval("SELECT password_hash FROM users")
    new_password = "a-brand-new-password"

    argv = ["set-password", "--email", "Owner@Agency.IN"]  # matched case-insensitively
    assert _run(anon_api, argv, new_password, new_password) == 0

    assert "password set for owner@agency.in" in capsys.readouterr().out
    new_hash = anon_api.db.fetchval("SELECT password_hash FROM users")
    assert new_hash != old_hash and new_password not in new_hash
    entry = _audit(anon_api, "user.password_reset")[0]
    assert entry == {"actor": "cli:users", "user_id": user_id}  # no password material
    assert anon_api.login("owner@agency.in").status_code == 401  # old password gone, not 429
    assert anon_api.login("owner@agency.in", new_password).status_code == 200


@pytest.mark.parametrize(
    ("email", "answers", "error"),
    [
        ("nobody@agency.in", ("a-long-password", "a-long-password"), "no user with email"),
        ("owner@agency.in", ("a-long-password", "another-password"), "passwords do not match"),
        ("owner@agency.in", ("short", "short"), "password must be"),
    ],
)
def test_cli_set_password_rejects_bad_input(
    anon_api: Api, capsys: pytest.CaptureFixture, email: str, answers: tuple, error: str
) -> None:
    create_user(anon_api.db, "owner@agency.in")
    old_hash = anon_api.db.fetchval("SELECT password_hash FROM users")

    assert _run(anon_api, ["set-password", "--email", email], *answers) == 1

    assert error in capsys.readouterr().err
    assert anon_api.db.fetchval("SELECT password_hash FROM users") == old_hash
    assert _audit(anon_api, "user.password_reset") == []


def test_cli_set_password_warns_for_a_deactivated_user(
    anon_api: Api, capsys: pytest.CaptureFixture
) -> None:
    create_user(anon_api.db, "gone@agency.in", is_active=False)

    assert _run(anon_api, ["set-password", "--email", "gone@agency.in"], *[TEST_PASSWORD] * 2) == 0

    assert "deactivated" in capsys.readouterr().err
