"""SPEC Phase 3 acceptance: "server killed mid-wait, restarted, approval still resumes correctly".

Real processes: the API (uvicorn) and the approval.resume worker run as separate OS processes
against the test database, an isolated RabbitMQ topology and the fake Slack server. They are
killed with SIGKILL (no shutdown hooks, like a crash or a pulled plug) while runs wait for a
recruiter, then fresh processes are started and the recruiter clicks.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path

import aio_pika
import pytest
from approval_helpers import seed_job, seed_scored_application
from conftest import (
    SLACK_APPROVER,
    SLACK_CHANNEL,
    SLACK_SIGNING_SECRET,
    TEST_JWT_SECRET,
    TEST_PASSWORD,
    Db,
    Rabbit,
    create_user,
)
from test_slack_callback import click_payload, signed

from hireops.integrations.slack import REJECT_ACTION
from hireops.workers.broker import APPROVAL_RESUME

STARTUP_SECONDS = 30.0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class Stack:
    """Starts and kills the API and worker processes for one test."""

    env: dict[str, str]
    logs: Path
    rabbit: Rabbit
    port: int = 0
    api: subprocess.Popen | None = None
    worker: subprocess.Popen | None = None
    _runs: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _spawn(self, name: str, *args: str) -> subprocess.Popen:
        self._runs += 1
        log = (self.logs / f"{self._runs:02d}-{name}.log").open("w")
        return subprocess.Popen(
            [sys.executable, *args],
            env=self.env,
            cwd=self.logs,  # no .env here: settings come only from `env`
            stdout=log,
            stderr=subprocess.STDOUT,
        )

    def start_api(self) -> None:
        self.port = _free_port()
        self.api = self._spawn(
            "api",
            "-m",
            "uvicorn",
            "hireops.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
        )
        deadline = time.monotonic() + STARTUP_SECONDS
        while True:
            assert self.api.poll() is None, f"API exited:\n{self.dump()}"
            try:
                with urllib.request.urlopen(f"{self.url}/health", timeout=2) as response:
                    if response.status == 200:
                        return
            except OSError:
                pass
            assert time.monotonic() < deadline, f"API did not start:\n{self.dump()}"
            time.sleep(0.1)

    def start_worker(self) -> None:
        self.worker = self._spawn("worker", "-m", "hireops.workers.approval_resume")
        deadline = time.monotonic() + STARTUP_SECONDS
        while self._consumers() == 0:
            assert self.worker.poll() is None, f"worker exited:\n{self.dump()}"
            assert time.monotonic() < deadline, f"worker did not start:\n{self.dump()}"
            time.sleep(0.1)

    def _consumers(self) -> int:
        import asyncio

        async def count() -> int:
            connection = await aio_pika.connect(self.rabbit.settings.rabbitmq_url)
            async with connection:
                channel = await connection.channel()
                try:
                    queue = await channel.declare_queue(
                        self.rabbit.topology.queue(APPROVAL_RESUME), passive=True
                    )
                except aio_pika.exceptions.ChannelClosed:
                    return 0
                return queue.declaration_result.consumer_count or 0

        return asyncio.run(count())

    def kill(self) -> None:
        """SIGKILL: no lifespan shutdown, no graceful consumer stop."""
        for proc in (self.api, self.worker):
            if proc is not None and proc.poll() is None:
                proc.send_signal(signal.SIGKILL)
                proc.wait(timeout=10)
        self.api = self.worker = None

    def post(self, path: str, body: bytes = b"", headers: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"{self.url}{path}", data=body, headers=headers or {}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            return exc.code, {"detail": exc.read().decode()}

    def login(self, db: Db) -> dict[str, str]:
        """Create a recruiter, log in over HTTP; returns the cookie and CSRF headers to send."""
        create_user(db, "restart-recruiter@example.com")
        body = json.dumps({"email": "restart-recruiter@example.com", "password": TEST_PASSWORD})
        request = urllib.request.Request(
            f"{self.url}/auth/login",
            data=body.encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.status == 200
            cookies = SimpleCookie()
            for header in response.headers.get_all("set-cookie"):
                cookies.load(header)
        return {
            "cookie": "; ".join(f"{name}={m.value}" for name, m in cookies.items()),
            "x-csrf-token": cookies["hireops_csrf"].value,
        }

    def click(self, approval_id: str, message_ts: str, **payload) -> int:  # noqa: ANN003
        body, headers = signed(click_payload(approval_id, message_ts=message_ts, **payload))
        status, _ = self.post("/slack/events", body.encode(), headers)
        return status

    def dump(self) -> str:
        return "\n".join(f"--- {p.name}\n{p.read_text()}" for p in sorted(self.logs.glob("*.log")))


@pytest.fixture
def stack(rabbit: Rabbit, db: Db, fake_slack, tmp_path: Path) -> Iterator[Stack]:  # noqa: ANN001
    settings = rabbit.settings
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "ENVIRONMENT": "development",
        "DATABASE_URL": settings.database_url,
        "REDIS_URL": settings.redis_url,
        "RABBITMQ_URL": settings.rabbitmq_url,
        "RABBITMQ_PREFIX": rabbit.topology.prefix,
        "WORKER_RETRY_DELAYS_MS": json.dumps(list(rabbit.topology.retry_delays_ms)),
        "STORAGE_DIR": str(tmp_path / "storage"),
        "SLACK_BOT_TOKEN": "xoxb-test-not-real",
        "SLACK_SIGNING_SECRET": SLACK_SIGNING_SECRET,
        "SLACK_APPROVALS_CHANNEL_ID": SLACK_CHANNEL,
        "SLACK_APPROVER_USER_IDS": json.dumps([SLACK_APPROVER]),
        "SLACK_API_BASE_URL": fake_slack.base_url,
        "JWT_SECRET": TEST_JWT_SECRET,
        "AUTH_COOKIE_SECURE": "false",
    }
    logs = tmp_path / "logs"
    logs.mkdir()
    running = Stack(env=env, logs=logs, rabbit=rabbit)
    try:
        yield running
    finally:
        running.kill()


def _wait_for_stages(db: Db, stack: Stack, expected: dict[str, str]) -> None:
    deadline = time.monotonic() + STARTUP_SECONDS
    while True:
        stages = {
            str(r["id"]): r["stage"]
            for r in db.fetch(
                "SELECT id, stage FROM applications WHERE id = ANY($1::uuid[])", list(expected)
            )
        }
        if stages == expected:
            return
        assert time.monotonic() < deadline, f"stages {stages} != {expected}\n{stack.dump()}"
        time.sleep(0.1)


def _shortlist_three(db: Db, stack: Stack) -> tuple[list[str], list[str], str]:
    job = seed_job(db)
    applications = [
        seed_scored_application(db, job, name=f"Candidate {i}", score=90.0 - i) for i in range(3)
    ]
    status, body = stack.post(f"/jobs/{job}/shortlist?k=3", headers=stack.login(db))
    assert status == 200, body
    approvals = [i["approval_id"] for i in body["items"]]
    assert [i["application_id"] for i in body["items"]] == applications
    return applications, approvals, body["slack_ts"]


def _counts(db: Db) -> dict[str, int]:
    rows = db.fetch("SELECT action, count(*) AS n FROM audit_log GROUP BY action")
    return {r["action"]: r["n"] for r in rows}


def test_server_killed_mid_wait_then_restarted_resumes_correctly(
    stack: Stack, db: Db, fake_slack
) -> None:  # noqa: ANN001
    stack.start_api()
    stack.start_worker()
    applications, approvals, ts = _shortlist_three(db, stack)
    waiting = dict.fromkeys(applications, "awaiting_call_approval")
    _wait_for_stages(db, stack, waiting)
    assert len(fake_slack.called("chat.postMessage")) == 1

    stack.kill()  # mid-wait: three runs are paused in interrupt()
    stack.start_api()
    stack.start_worker()

    assert stack.click(approvals[0], ts) == 200
    assert stack.click(approvals[1], ts, action_id=REJECT_ACTION) == 200

    _wait_for_stages(
        db,
        stack,
        {
            applications[0]: "call_approved",
            applications[1]: "call_rejected",
            applications[2]: "awaiting_call_approval",
        },
    )
    rows = {str(r["id"]): r["status"] for r in db.fetch("SELECT id, status FROM approvals")}
    assert rows == {approvals[0]: "approved", approvals[1]: "rejected", approvals[2]: "pending"}
    counts = _counts(db)
    assert counts["approval.requested"] == 3  # no node re-ran into a duplicate approval
    assert counts["approval.decided"] == 2
    assert counts["approval.applied"] == 2
    assert len(fake_slack.called("chat.update")) == 2
    assert stack.rabbit.messages(APPROVAL_RESUME) == []


def test_worker_down_when_the_recruiter_clicks_resumes_after_restart(stack: Stack, db: Db) -> None:
    stack.start_api()
    stack.start_worker()
    applications, approvals, ts = _shortlist_three(db, stack)
    stack.kill()

    stack.start_api()  # the API is back, the worker is not
    assert stack.click(approvals[0], ts) == 200
    time.sleep(1.0)
    assert db.fetchval("SELECT stage FROM applications WHERE id = $1", applications[0]) == (
        "awaiting_call_approval"
    )
    stack.kill()  # the queued approval.resume waits in RabbitMQ

    stack.start_worker()

    _wait_for_stages(db, stack, {applications[0]: "call_approved"})
    assert _counts(db)["approval.applied"] == 1
