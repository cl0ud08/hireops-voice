"""A real MCP ATS server (uvicorn in a thread, on a free port) and clients for it."""

import asyncio
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx2
import uvicorn
from conftest import TEST_JWT_SECRET, TEST_MCP_AGENT_SECRET
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, Tool

from hireops.core.config import Settings
from hireops.core.security import create_mcp_token
from hireops.mcp_ats.server import create_app

AGENT = "agent:screening_pipeline"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class McpServer:
    url: str
    settings: Settings

    def user_token(self, user_id: str, *, ttl: timedelta = timedelta(minutes=5)) -> str:
        return create_mcp_token(user_id, secret=TEST_JWT_SECRET, audience=self.url, ttl=ttl)[0]

    def agent_token(self, subject: str = AGENT) -> str:
        return create_mcp_token(
            subject, secret=TEST_MCP_AGENT_SECRET, audience=self.url, ttl=timedelta(minutes=5)
        )[0]

    @asynccontextmanager
    async def client(self, token: str) -> AsyncIterator[Client]:
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx2.Timeout(30.0, read=60.0),
        ) as http_client:
            transport = streamable_http_client(self.url, http_client=http_client)
            async with Client(transport) as client:
                yield client

    def call(self, token: str, tool: str, arguments: dict[str, Any]) -> CallToolResult:
        async def go() -> CallToolResult:
            async with self.client(token) as client:
                return await client.call_tool(tool, arguments)

        return asyncio.run(go())

    def list_tools(self, token: str) -> list[Tool]:
        async def go() -> list[Tool]:
            async with self.client(token) as client:
                return (await client.list_tools()).tools

        return asyncio.run(go())


@contextmanager
def running_mcp_server(settings: Settings) -> Iterator[McpServer]:
    port = free_port()
    url = f"http://127.0.0.1:{port}/mcp"
    settings = settings.model_copy(
        update={
            "mcp_port": port,
            "mcp_resource_url": url,
            "mcp_allowed_hosts": [f"127.0.0.1:{port}", f"localhost:{port}"],
        }
    )
    server = uvicorn.Server(
        uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("MCP test server did not start")
        time.sleep(0.02)
    try:
        yield McpServer(url=url, settings=settings)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
