"""Run the MCP ATS server: `uv run --project backend python -m hireops.mcp_ats`.

Serves Streamable HTTP on MCP_HOST:MCP_PORT (default 127.0.0.1:8001, endpoint /mcp). Needs
DATABASE_URL, JWT_SECRET and MCP_AGENT_SECRET.
"""

import logging

import uvicorn

from hireops.core.config import get_settings
from hireops.mcp_ats.server import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    uvicorn.run(create_app(settings), host=settings.mcp_host, port=settings.mcp_port)


if __name__ == "__main__":
    main()
