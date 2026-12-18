"""Create a user from the command line: how the first admin is made (Phase 4).

    uv run --project backend python -m hireops.cli.users create --email you@agency.in --role admin

The password is read twice at a hidden prompt (never an argument, so it stays out of shell
history and process listings). Further users can be created by an admin via POST /users.
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import Callable, Sequence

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
    return parser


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


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    read_password: Callable[[str], str] = getpass.getpass,
) -> int:
    args = _parser().parse_args(argv)
    try:
        users.check_slack_user_id(args.slack_user_id)
        password = read_password("Password: ")
        users.check_password(password)
        if read_password("Repeat password: ") != password:
            raise ValueError("passwords do not match")
        user_id = asyncio.run(_create(settings or get_settings(), args, password))
    except (ValueError, users.UserConflictError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"created {args.role} {normalize_email(args.email)} ({user_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
