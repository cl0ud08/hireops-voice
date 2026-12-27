"""Bearer-token verification for the MCP ATS server (Phase 5).

Two kinds of token are accepted, both HS256 JWTs whose audience is this server's URL
(`MCP_RESOURCE_URL`), with scope `ats`:
- user tokens, signed with JWT_SECRET, from `POST /auth/mcp-token`; `sub` is the user id, and
  the user is reloaded on every request, so deactivation cuts access at once;
- agent tokens, signed with MCP_AGENT_SECRET, which the agent mints for itself; `sub` is
  `agent:<name>`, and the agent acts for the single MVP agency.
Phase 4 session tokens (no `aud`) and tokens for any other audience are refused. Anything
that fails verification gets the SDK's 401; a missing scope gets its 403.
"""

import logging
import uuid
from datetime import timedelta

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.core.config import Settings
from hireops.core.security import (
    AGENT_SUBJECT,
    InvalidTokenError,
    create_mcp_token,
    decode_mcp_token,
)
from hireops.db.models import DEFAULT_AGENCY_ID, User
from hireops.mcp_ats.service import Principal

logger = logging.getLogger(__name__)

AGENCY_CLAIM = "agency_id"


class McpTokenVerifier(TokenVerifier):
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        user_secret: str,
        agent_secret: str,
        audience: str,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._user_secret = user_secret
        self._agent_secret = agent_secret
        self._audience = audience

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = decode_mcp_token(token, secret=self._user_secret, audience=self._audience)
        except InvalidTokenError:
            return await self._verify_agent(token)
        try:
            user_id = uuid.UUID(claims.subject)
        except ValueError:
            return None
        async with self._sessionmaker() as session:
            user = await session.get(User, user_id)
        if user is None or not user.is_active:
            return None
        return self._access_token(
            token, f"user:{user.id}", user.agency_id, claims.scopes, claims.expires_at
        )

    async def _verify_agent(self, token: str) -> AccessToken | None:
        try:
            claims = decode_mcp_token(token, secret=self._agent_secret, audience=self._audience)
        except InvalidTokenError:
            return None
        if not AGENT_SUBJECT.fullmatch(claims.subject):
            return None
        return self._access_token(
            token, claims.subject, DEFAULT_AGENCY_ID, claims.scopes, claims.expires_at
        )

    def _access_token(self, token, actor, agency_id, scopes, expires_at) -> AccessToken:  # noqa: ANN001
        return AccessToken(
            token=token,
            client_id=actor,
            subject=actor,
            scopes=list(scopes),
            expires_at=int(expires_at.timestamp()),
            resource=self._audience,
            claims={AGENCY_CLAIM: str(agency_id)},
        )


def mint_agent_token(settings: Settings, agent: str) -> str:
    """A short-lived token for the agent itself (`agent:<name>`), signed with MCP_AGENT_SECRET."""
    if not AGENT_SUBJECT.fullmatch(agent):
        raise ValueError(f"not an agent name: {agent!r}")
    token, _ = create_mcp_token(
        agent,
        secret=settings.require_mcp_agent_secret(),
        audience=settings.mcp_resource_url,
        ttl=timedelta(seconds=settings.mcp_agent_token_ttl_seconds),
    )
    return token


def current_principal() -> Principal | None:
    """The verified caller of the current MCP request, or None (no token: stdio, in-memory)."""
    token = get_access_token()
    if token is None or not token.claims or AGENCY_CLAIM not in token.claims:
        return None
    return Principal(actor=token.client_id, agency_id=uuid.UUID(token.claims[AGENCY_CLAIM]))
