"""The agent's MCP client for the ATS (Phase 5): the agent writes to the ATS only through MCP.

Each call mints a short-lived agent token (`agent:screening_pipeline`, MCP_AGENT_SECRET) and
talks Streamable HTTP to MCP_RESOURCE_URL with the official SDK client. The server enforces the
approval gate; this client only classifies its answers:
- a refusal (the tool error starts with one of the server's reason codes) is permanent:
  `AtsRefused`, never retried;
- anything else that fails (connection, timeout, an unexpected tool error) is `AtsUnavailable`,
  which the worker retries.
"""

import re
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from hireops.core.config import Settings
from hireops.mcp_ats.auth import mint_agent_token
from hireops.mcp_ats.service import Refusal

AGENT = "agent:screening_pipeline"
_REFUSAL = re.compile(r"^Error executing tool \w+: (\w+): (.*)$", re.DOTALL)


class AtsRefused(Exception):
    def __init__(self, reason: Refusal, message: str) -> None:
        super().__init__(f"{reason.value}: {message}")
        self.reason = reason


class AtsUnavailable(Exception):
    """The ATS could not be reached or failed unexpectedly: try again later."""


class AtsClient:
    def __init__(self, settings: Settings, *, agent: str = AGENT) -> None:
        self._settings = settings
        self._agent = agent

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        token = mint_agent_token(self._settings, self._agent)
        try:
            async with httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"},
                timeout=httpx2.Timeout(30.0, read=60.0),
            ) as http_client:
                transport = streamable_http_client(
                    self._settings.mcp_resource_url, http_client=http_client
                )
                async with Client(transport) as client:
                    result = await client.call_tool(tool, arguments)
        except Exception as exc:  # transport, protocol or auth failure: retry later
            raise AtsUnavailable(f"{type(exc).__name__} calling {tool}") from exc
        if result.is_error:
            text = " ".join(getattr(c, "text", "") for c in result.content)
            match = _REFUSAL.match(text)
            if match and match[1] in Refusal._value2member_map_:
                raise AtsRefused(Refusal(match[1]), match[2])
            raise AtsUnavailable(f"{tool} failed: {text[:200]}")
        return result.structured_content or {}
