"""The MCP ATS server (SPEC §4, Phase 5): five tools over the HireOps database.

Built with the official `mcp` SDK's `MCPServer` (the 2.x name of FastMCP) and served as its
own process over Streamable HTTP (`python -m hireops.mcp_ats`). Every request needs a bearer
token for this server (see auth.py); there is deliberately no stdio transport, because the
SDK enforces no auth there.

Tools adapt `service.py`, which holds the rules: agency scoping, the approval gate on writes,
and audit entries. A refused call is a tool error whose text starts with a reason code (e.g.
`approval_pending: ...`), so the agent can branch on it.
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, Field
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.applications import Starlette

from hireops.core.config import Settings
from hireops.core.security import MCP_SCOPE
from hireops.db.session import create_engine, create_sessionmaker
from hireops.mcp_ats import service
from hireops.mcp_ats.auth import McpTokenVerifier, current_principal
from hireops.mcp_ats.schemas import (
    AddNoteArgs,
    AddScorecardArgs,
    ApplicationDetail,
    JobList,
    NoteAdded,
    NoteBody,
    ScorecardAdded,
    ScorecardIn,
    StageTarget,
    StageUpdated,
    UpdateStageArgs,
)
from hireops.mcp_ats.service import AtsError, Principal

INSTRUCTIONS = """HireOps ATS for one recruitment agency.
Reads: list_jobs, get_application. Writes: update_stage, add_scorecard, add_note.
Every write needs `approval_id`: an ats_write approval a recruiter approved for exactly that
tool and those arguments. Without one the write is refused and nothing changes. Calling a
write again with the same approval and arguments returns the first result."""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
APPROVED_ID = Annotated[
    uuid.UUID,
    Field(description="An ats_write approval a recruiter approved for this exact call"),
]


def _principal() -> Principal:
    principal = current_principal()
    if principal is None:  # fail closed: nothing runs without a verified caller
        raise ToolError("unauthenticated: this server needs a bearer token")
    return principal


def _refused(exc: AtsError) -> ToolError:
    return ToolError(f"{exc.reason.value}: {exc}")


def build_server(settings: Settings, engine: AsyncEngine | None = None) -> MCPServer:
    engine = engine or create_engine(settings.database_url)
    sessionmaker = create_sessionmaker(engine)

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await engine.dispose()

    mcp = MCPServer(
        "hireops-ats",
        instructions=INSTRUCTIONS,
        token_verifier=McpTokenVerifier(
            sessionmaker,
            user_secret=settings.require_jwt_secret(),
            agent_secret=settings.require_mcp_agent_secret(),
            audience=settings.mcp_resource_url,
        ),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(settings.mcp_issuer_url),
            resource_server_url=AnyHttpUrl(settings.mcp_resource_url),
            required_scopes=[MCP_SCOPE],
            validate_token_resource=True,
        ),
        lifespan=lifespan,
    )

    @mcp.tool(annotations=READ)
    async def list_jobs(
        limit: Annotated[int, Field(ge=1, le=service.MAX_JOBS_PAGE)] = 20,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> JobList:
        """List the agency's jobs, newest first, with application counts per stage."""
        return await service.list_jobs(sessionmaker, _principal(), limit=limit, offset=offset)

    @mcp.tool(annotations=READ)
    async def get_application(application_id: uuid.UUID) -> ApplicationDetail:
        """One application: stage, score and evidence, scorecard, notes and approvals.
        Never includes the candidate's email, phone or resume text."""
        try:
            return await service.get_application(sessionmaker, _principal(), application_id)
        except AtsError as exc:
            raise _refused(exc) from None

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        )
    )
    async def update_stage(
        application_id: uuid.UUID, to_stage: StageTarget, approval_id: APPROVED_ID
    ) -> StageUpdated:
        """Move an application to another stage (call_approved or screened -> not_selected).
        Needs an approved ats_write approval for this call."""
        args = UpdateStageArgs(application_id=application_id, to_stage=to_stage)
        try:
            return await service.update_stage(sessionmaker, _principal(), args, approval_id)
        except AtsError as exc:
            raise _refused(exc) from None

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        )
    )
    async def add_scorecard(
        application_id: uuid.UUID, scorecard: ScorecardIn, approval_id: APPROVED_ID
    ) -> ScorecardAdded:
        """Write the screening scorecard (one per application; the application must be
        call_approved, and moves to screened). Needs an approved ats_write approval."""
        args = AddScorecardArgs(application_id=application_id, scorecard=scorecard)
        try:
            return await service.add_scorecard(sessionmaker, _principal(), args, approval_id)
        except AtsError as exc:
            raise _refused(exc) from None

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        )
    )
    async def add_note(
        application_id: uuid.UUID,
        body: Annotated[NoteBody, Field(description="The note, up to 2,000 characters")],
        approval_id: APPROVED_ID,
    ) -> NoteAdded:
        """Add a note to an application. Needs an approved ats_write approval for this note."""
        args = AddNoteArgs(application_id=application_id, body=body)
        try:
            return await service.add_note(sessionmaker, _principal(), args, approval_id)
        except AtsError as exc:
            raise _refused(exc) from None

    return mcp


def create_app(settings: Settings, engine: AsyncEngine | None = None) -> Starlette:
    """The ASGI app: Streamable HTTP at /mcp plus the protected-resource metadata route."""
    return build_server(settings, engine).streamable_http_app(
        host=settings.mcp_host,
        transport_security=TransportSecuritySettings(
            allowed_hosts=settings.mcp_allowed_hosts,
            allowed_origins=settings.mcp_allowed_origins,
        ),
    )
