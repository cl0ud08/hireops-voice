import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from hireops.db.models import AuditLog


def record(
    session: AsyncSession,
    *,
    agency_id: uuid.UUID,
    actor: str,
    action: str,
    payload: dict[str, Any],
) -> None:
    """Add an audit entry to the session; it commits with the change it describes.

    Payloads hold ids and counts, never resume text or contact details.
    """
    session.add(AuditLog(agency_id=agency_id, actor=actor, action=action, payload=payload))
