"""User accounts from the command line (Phase 4).

    uv run --project backend python -m hireops.cli.users create --email you@agency.in --role admin
    uv run --project backend python -m hireops.cli.users set-password --email you@agency.in

`create` is how the first admin is made; further users can be created by an admin via
POST /users. `set-password` replaces a user's password (audit entry `user.password_reset`) and
clears the login failure count for that email, so a locked-out user can log in at once.
Passwords are read twice at a hidden prompt (never an argument, so they stay out of shell
history and process listings).
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import Callable, Sequence

from redis.asyncio import Redis

from hireops.api.auth import failures_key
from hireops.core.config import Settings, get_settings
from hireops.core.security import normalize_email
from hireops.db import users
from hireops.db.models import DEFAULT_AGENCY_ID, UserRole
from hireops.db.session import create_engine, create_sessionmaker

ACTOR = "cli:users"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m hireops.cli.users")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="create a user (the password is prompted for)")
    create.add_argument("--email", required=True)
    create.add_argument("--role", required=True, choices=[r.value for r in UserRole])
    create.add_argument("--slack-user-id", help="Slack member id to link, e.g. U0123456789")
    set_password = commands.add_parser(
        "set-password", help="replace a user's password (prompted for) and clear login lockout"
    )
    set_password.add_argument("--email", required=True)
    return parser


class UnknownUserError(Exception):
    """No user has that email."""


async def _create(settings: Settings, args: argparse.Namespace, password: str) -> str:
    engine = create_engine(settings.database_url)
    try:
        async with create_sessionmaker(engine)() as session:
            user = await users.create_user(
                session,
                agency_id=DEFAULT_AGENCY_ID,  # single agency in the MVP
                email=args.email,
                password=password,
                role=UserRole(args.role),
                slack_user_id=args.slack_user_id,
                actor=ACTOR,
            )
            return str(user.id)
    finally:
        await engine.dispose()


async def _set_password(settings: Settings, email: str, password: str) -> bool:
    """Returns whether the user is active."""
    engine = create_engine(settings.database_url)
    try:
        async with create_sessionmaker(engine)() as session:
            user = await users.find_by_email(session, email)
            if user is None:
                raise UnknownUserError(f"no user with email {email}")
            await users.set_password(session, user, password, actor=ACTOR)
            is_active = user.is_active
    finally:
        await engine.dispose()
    redis = Redis.from_url(settings.redis_url)
    try:
        await redis.delete(failures_key(email))
    finally:
        await redis.aclose()
    return is_active


def _read_new_password(read_password: Callable[[str], str]) -> str:
    password = read_password("Password: ")
    users.check_password(password)
    if read_password("Repeat password: ") != password:
        raise ValueError("passwords do not match")
    return password


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    read_password: Callable[[str], str] = getpass.getpass,
) -> int:
    args = _parser().parse_args(argv)
    settings = settings or get_settings()
    email = normalize_email(args.email)
    try:
        if args.command == "set-password":
            password = _read_new_password(read_password)
            is_active = asyncio.run(_set_password(settings, email, password))
            print(f"password set for {email}; login lockout cleared")
            if not is_active:
                print("note: this user is deactivated and still cannot log in", file=sys.stderr)
            return 0
        users.check_slack_user_id(args.slack_user_id)
        password = _read_new_password(read_password)
        user_id = asyncio.run(_create(settings, args, password))
    except (ValueError, users.UserConflictError, UnknownUserError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"created {args.role} {email} ({user_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
