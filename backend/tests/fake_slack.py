"""A fake Slack Web API on localhost, so the real slack_sdk client is exercised end to end.

Records every call (method and arguments). `fail[method] = "error_code"` makes a method
answer like Slack does on failure (HTTP 200, `ok: false`). Runs uvicorn in a thread, so
separate processes (the restart-survival test) can reach it too.
"""

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from fastapi import FastAPI, Request


@dataclass
class SlackCall:
    method: str
    args: dict[str, Any]


@dataclass
class FakeSlack:
    base_url: str = ""
    calls: list[SlackCall] = field(default_factory=list)
    fail: dict[str, str] = field(default_factory=dict)
    _ts: int = 0

    def called(self, method: str) -> list[dict[str, Any]]:
        return [c.args for c in self.calls if c.method == method]

    def answer(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(SlackCall(method, args))
        if method in self.fail:
            return {"ok": False, "error": self.fail[method]}
        if method == "auth.test":
            return {"ok": True, "user_id": "UBOT", "bot_id": "BBOT", "team_id": "T0TEST"}
        if method == "chat.postMessage":
            self._ts += 1
            return {"ok": True, "channel": args.get("channel"), "ts": f"1765900000.{self._ts:06d}"}
        if method == "chat.update":
            return {"ok": True, "channel": args.get("channel"), "ts": args.get("ts")}
        return {"ok": True}


def _app(fake: FakeSlack) -> FastAPI:
    app = FastAPI()

    @app.post("/api/{method}")
    async def api(method: str, request: Request) -> dict[str, Any]:
        if request.headers.get("content-type", "").startswith("application/json"):
            args = await request.json()
        else:
            args = dict(await request.form())
            for key in ("blocks", "attachments"):
                if isinstance(args.get(key), str):
                    args[key] = json.loads(args[key])
        return fake.answer(method, args)

    return app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def running_fake_slack() -> Iterator[FakeSlack]:
    fake = FakeSlack()
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(_app(fake), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("fake Slack did not start")
        time.sleep(0.02)
    fake.base_url = f"http://127.0.0.1:{port}/api/"
    try:
        yield fake
    finally:
        server.should_exit = True
        thread.join(timeout=5)
