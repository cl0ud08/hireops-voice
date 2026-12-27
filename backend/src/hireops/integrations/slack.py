"""Slack: the Web API client and the shortlist message (Block Kit).

One message per shortlist post. Each candidate gets a section (name, title, score, the
scorer's summary) and either an actions block with Approve / Reject buttons (pending) or a
context line with the decision. Button values carry the approval id; the decision itself is
recorded by the signed callback (api/slack.py), never inferred from message content.
"""

from dataclasses import dataclass
from typing import Any

from slack_sdk.web.async_client import AsyncWebClient

from hireops.core.config import Settings

APPROVE_ACTION = "approval_approve"
REJECT_ACTION = "approval_reject"
BLOCK_PREFIX = "approval:"


def create_client(settings: Settings) -> AsyncWebClient | None:
    if not settings.slack_configured or settings.slack_bot_token is None:
        return None
    return AsyncWebClient(
        token=settings.slack_bot_token.get_secret_value(), base_url=settings.slack_api_base_url
    )


@dataclass(frozen=True)
class ShortlistEntry:
    approval_id: str
    application_id: str
    candidate_name: str
    current_title: str | None
    score: float | None
    summary: str | None
    status: str  # pending | approved | rejected
    decided_by: str | None  # slack:<member id> of the decider, or a plain label
    slack_ts: str | None = None  # the message this approval was posted in


def escape(text: str) -> str:
    """Slack mrkdwn control characters (https://docs.slack.dev/messaging/formatting-message-text)."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_user(decided_by: str | None) -> str:
    if decided_by and decided_by.startswith("slack:"):
        return f"<@{decided_by.removeprefix('slack:')}>"
    return escape(decided_by or "unknown")


def _candidate_section(rank: int, entry: ShortlistEntry) -> dict[str, Any]:
    title = f" · {escape(entry.current_title)}" if entry.current_title else ""
    score = "n/a" if entry.score is None else f"{entry.score:.1f}"
    summary = escape(entry.summary or "No summary.")
    return {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": f"*{rank}. {escape(entry.candidate_name)}*{title}\n"
            f"Score *{score}*/100 · {summary}",
        },
    }


def _decision_block(entry: ShortlistEntry) -> dict[str, Any]:
    if entry.status == "pending":
        name = escape(entry.candidate_name)
        return {
            "type": "actions",
            "block_id": f"{BLOCK_PREFIX}{entry.approval_id}",
            "elements": [
                {
                    "type": "button",
                    "action_id": APPROVE_ACTION,
                    "text": {"type": "plain_text", "text": "Approve call"},
                    "style": "primary",
                    "value": entry.approval_id,
                    "confirm": {
                        "title": {"type": "plain_text", "text": "Approve screening call?"},
                        "text": {
                            "type": "mrkdwn",
                            "text": f"Approve a screening call with *{name}*?",
                        },
                        "confirm": {"type": "plain_text", "text": "Approve"},
                        "deny": {"type": "plain_text", "text": "Cancel"},
                    },
                },
                {
                    "type": "button",
                    "action_id": REJECT_ACTION,
                    "text": {"type": "plain_text", "text": "Reject"},
                    "style": "danger",
                    "value": entry.approval_id,
                },
            ],
        }
    verdict = "✅ Call approved" if entry.status == "approved" else "❌ Rejected"
    return {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": f"{verdict} by {slack_user(entry.decided_by)}"}],
    }


def shortlist_message(job_title: str, entries: list[ShortlistEntry]) -> tuple[str, list[dict]]:
    """(fallback text, blocks) for a shortlist post; re-rendered after every decision."""
    text = f"Shortlist for {job_title}: {len(entries)} candidate(s) awaiting a screening call"
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Shortlist: {escape(job_title)}*\n"
                "Approve or reject a screening call for each candidate.",
            },
        }
    ]
    for rank, entry in enumerate(entries, start=1):
        blocks += [{"type": "divider"}, _candidate_section(rank, entry), _decision_block(entry)]
    return text, blocks


# --- ATS write proposals (Phase 5) -------------------------------------------------------------


@dataclass(frozen=True)
class AtsWriteEntry:
    approval_id: str
    application_id: str
    tool: str  # update_stage | add_scorecard | add_note
    arguments: dict[str, Any]  # exactly what the approval authorizes
    candidate_name: str
    job_title: str
    current_stage: str
    status: str  # pending | approved | rejected
    decided_by: str | None


TOOL_TITLES = {
    "add_scorecard": "Write scorecard",
    "add_note": "Add note",
    "update_stage": "Change stage",
}


def _mrkdwn(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _quote(text: str) -> str:
    return "\n".join(f">{line}" if line else ">" for line in escape(text).splitlines())


def _write_details(entry: AtsWriteEntry) -> list[dict[str, Any]]:
    """Every value the recruiter approves, untruncated (Slack: 3,000 characters per section,
    50 blocks per message; a scorecard has at most 20 items of at most ~1,200 characters)."""
    args = entry.arguments
    if entry.tool == "add_note":
        return [_mrkdwn(f"*Note*\n{_quote(args['body'])}")]
    if entry.tool == "update_stage":
        return [_mrkdwn(f"Move from `{entry.current_stage}` to `{args['to_stage']}`")]
    card = args["scorecard"]
    blocks = [
        _mrkdwn(
            f"*Overall {card['overall']}/5* · recommendation *{escape(card['recommendation'])}*"
        )
    ]
    for item in card["items"]:
        blocks.append(
            _mrkdwn(
                f"*{escape(item['criterion'])}* · {item['rating']}/5\n{_quote(item['evidence'])}"
            )
        )
    return blocks


def _write_decision_block(entry: AtsWriteEntry) -> dict[str, Any]:
    if entry.status == "pending":
        title = TOOL_TITLES.get(entry.tool, entry.tool)
        return {
            "type": "actions",
            "block_id": f"{BLOCK_PREFIX}{entry.approval_id}",
            "elements": [
                {
                    "type": "button",
                    "action_id": APPROVE_ACTION,
                    "text": {"type": "plain_text", "text": "Approve write"},
                    "style": "primary",
                    "value": entry.approval_id,
                    "confirm": {
                        "title": {"type": "plain_text", "text": f"{title}?"},
                        "text": {
                            "type": "mrkdwn",
                            "text": f"Write this to the ATS for *{escape(entry.candidate_name)}*?",
                        },
                        "confirm": {"type": "plain_text", "text": "Approve"},
                        "deny": {"type": "plain_text", "text": "Cancel"},
                    },
                },
                {
                    "type": "button",
                    "action_id": REJECT_ACTION,
                    "text": {"type": "plain_text", "text": "Reject"},
                    "style": "danger",
                    "value": entry.approval_id,
                },
            ],
        }
    verdict = "✅ Write approved" if entry.status == "approved" else "❌ Rejected"
    return {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": f"{verdict} by {slack_user(entry.decided_by)}"}],
    }


def ats_write_message(entry: AtsWriteEntry) -> tuple[str, list[dict]]:
    """(fallback text, blocks) for one proposed ATS write; re-rendered after the decision."""
    title = TOOL_TITLES.get(entry.tool, entry.tool)
    who = f"{escape(entry.candidate_name)} · {escape(entry.job_title)}"
    text = f"{title} for {entry.candidate_name} ({entry.job_title}): approval needed"
    blocks: list[dict[str, Any]] = [
        _mrkdwn(f"*ATS write: {title}*\n{who} · stage `{entry.current_stage}`"),
        {"type": "divider"},
        *_write_details(entry),
        _write_decision_block(entry),
    ]
    return text, blocks
