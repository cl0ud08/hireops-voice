"""Propose an ATS write for recruiter approval: development only (Phase 5, decision D8).

    uv run --project backend python -m hireops.cli.ats propose \\
        --application <application id> --tool add_note --args note.json
    uv run --project backend python -m hireops.cli.ats repost --approval <approval id>

`--args` is a JSON file with the tool's arguments except `application_id` and `approval_id`:
- add_note:      {"body": "Strong SQL; prefers Bengaluru."}
- add_scorecard: {"scorecard": {"items": [{"criterion": "...", "rating": 4, "evidence": "..."}],
                                "overall": 4.0, "recommendation": "advance"}}
- update_stage:  {"to_stage": "not_selected"}

`propose` validates them with the tool's own model, creates a pending `ats_write` approval for
exactly that call, starts its `ats_write` thread and posts the proposal to Slack. Nothing is
written until a linked recruiter clicks Approve and the approval.resume worker runs the write
through the MCP server. `repost` re-sends a pending proposal whose Slack post failed.

Phase 7c's `build_scorecard` replaces this as the source of scorecards. Refused when
ENVIRONMENT=production; synthetic data only.
"""

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError
from slack_sdk.errors import SlackApiError

from hireops.agent.ats_client import AtsClient
from hireops.agent.ats_write import (
    AtsWriteError,
    AtsWritePipeline,
    create_proposal,
    post_proposal,
)
from hireops.agent.checkpoint import open_checkpointer
from hireops.core.config import Settings, get_settings
from hireops.db.session import create_engine, create_sessionmaker
from hireops.integrations.slack import create_client
from hireops.mcp_ats.schemas import WRITE_TOOLS

ACTOR = "cli:ats"


class CliError(Exception):
    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m hireops.cli.ats")
    commands = parser.add_subparsers(dest="command", required=True)
    proposal = commands.add_parser("propose", help="propose one ATS write for approval")
    proposal.add_argument("--application", required=True, type=uuid.UUID)
    proposal.add_argument("--tool", required=True, choices=sorted(WRITE_TOOLS))
    proposal.add_argument("--args", required=True, type=Path, help="JSON file of tool arguments")
    repost = commands.add_parser("repost", help="re-send a pending proposal to Slack")
    repost.add_argument("--approval", required=True, type=uuid.UUID)
    return parser


def _load_args(tool: str, application_id: uuid.UUID, path: Path):  # noqa: ANN202
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"cannot read {path}: {exc}") from None
    if not isinstance(data, dict):
        raise CliError(f"{path} must hold a JSON object")
    if "application_id" in data or "approval_id" in data:
        raise CliError("leave application_id and approval_id out of the file")
    try:
        return WRITE_TOOLS[tool].model_validate(data | {"application_id": str(application_id)})
    except ValidationError as exc:
        raise CliError(f"invalid {tool} arguments:\n{exc}") from None


async def _run(settings: Settings, args: argparse.Namespace) -> str:
    slack = create_client(settings)
    if slack is None or settings.slack_approvals_channel_id is None:
        raise CliError("Slack is not configured (see docs/SLACK_SETUP.md)")
    engine = create_engine(settings.database_url)
    try:
        sessionmaker = create_sessionmaker(engine)
        if args.command == "repost":
            ts = await post_proposal(
                sessionmaker, slack, settings.slack_approvals_channel_id, args.approval, actor=ACTOR
            )
            return f"proposal {args.approval} is in Slack (message {ts})"
        write_args = _load_args(args.tool, args.application, args.args)
        async with open_checkpointer(settings.database_url) as checkpointer:
            pipeline = AtsWritePipeline(checkpointer, sessionmaker, AtsClient(settings))
            # The steps of agent.ats_write.propose(), split so a failed post names the approval.
            approval_id = await create_proposal(
                sessionmaker, tool=args.tool, args=write_args, actor=ACTOR
            )
            await pipeline.start(approval_id)
        try:
            await post_proposal(
                sessionmaker, slack, settings.slack_approvals_channel_id, approval_id, actor=ACTOR
            )
        except SlackApiError as exc:
            raise CliError(
                f"Slack refused the post ({exc.response.get('error')}). Approval {approval_id}"
                " is saved and waiting; fix Slack, then run:"
                f" python -m hireops.cli.ats repost --approval {approval_id}"
            ) from None
        return f"proposed {args.tool} as approval {approval_id}; approve it in Slack"
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = settings or get_settings()
    if settings.environment == "production":
        print(
            "error: the ats CLI is for development only (ENVIRONMENT=production)", file=sys.stderr
        )
        return 1
    try:
        print(asyncio.run(_run(settings, args)))
    except (CliError, AtsWriteError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except SlackApiError as exc:  # repost
        print(f"error: Slack refused the post ({exc.response.get('error')})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
