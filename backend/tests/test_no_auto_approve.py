"""SPEC §2: no production auto-approve. Only the signed Slack callback decides an approval.

A static guard: in backend/src, the one place that sets an approval's status is
`record_decision` in api/slack.py (a linked, active user's click). Tests may decide approvals
directly (approval_helpers.decide); production code may not.
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "hireops"
ATTRIBUTE_ASSIGNMENT = re.compile(r"\.status\s*=(?!=)")
BULK_UPDATE = re.compile(r"values\([^)]*\bstatus\s*=|\bSET\s+status\b", re.IGNORECASE)


def _sources() -> dict[str, str]:
    return {str(p.relative_to(SRC)): p.read_text() for p in SRC.rglob("*.py")}


def test_only_the_slack_callback_sets_an_approval_status() -> None:
    assigning = {path for path, text in _sources().items() if ATTRIBUTE_ASSIGNMENT.search(text)}

    assert assigning == {"api/slack.py"}
    slack = _sources()["api/slack.py"]
    assert len(ATTRIBUTE_ASSIGNMENT.findall(slack)) == 1
    assert "async def record_decision" in slack


def test_no_bulk_status_updates_in_production_code() -> None:
    offenders = [path for path, text in _sources().items() if BULK_UPDATE.search(text)]

    assert offenders == []
