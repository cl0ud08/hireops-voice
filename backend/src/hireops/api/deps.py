"""FastAPI dependencies shared by the routers."""

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from hireops.core.config import Settings
from hireops.db.models import DEFAULT_AGENCY_ID
from hireops.workers.broker import Broker

# Until auth exists (Phase 4), requests are anonymous and act on the single seeded agency.
ANONYMOUS_ACTOR = "api:anonymous"


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


def get_broker(request: Request) -> Broker:
    return request.app.state.broker


def current_agency_id() -> uuid.UUID:
    """The caller's agency. Replaced by the authenticated user's agency in Phase 4."""
    return DEFAULT_AGENCY_ID


SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
BrokerDep = Annotated[Broker, Depends(get_broker)]
AgencyDep = Annotated[uuid.UUID, Depends(current_agency_id)]
