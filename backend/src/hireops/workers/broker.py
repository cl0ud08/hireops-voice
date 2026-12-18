"""RabbitMQ topology and publishing for background jobs (RabbitMQ is for background jobs only).

Topology (all durable quorum queues, on one direct exchange), the same for every job queue
(`resume.parse`, `application.score`, `approval.resume`):

    exchange `hireops`
      <job>                    -> queue <job>                (a worker consumes this; rejected or
                                                              over-delivered messages dead-letter
                                                              to the DLQ instead of being dropped)
      <job>.retry.<delay>ms    -> queue <job>.retry.<delay>ms (message TTL = delay, then
                                                              dead-lettered back to `<job>`: a
                                                              delayed retry without plugins)
      <job>.dlq                -> queue <job>.dlq            (failed for good; inspect in the
                                                              management UI)

Retry queues are named after their delay because RabbitMQ refuses to redeclare a queue with
different arguments: changing WORKER_RETRY_DELAYS_MS simply creates new queues. (Changing the
arguments of an existing queue means deleting it first; production would use policies.)
`prefix` namespaces every name (tests use a unique prefix so they never share queues).
"""

import asyncio
import uuid
from dataclasses import dataclass

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractRobustConnection
from pydantic import BaseModel

from hireops.core.config import Settings

RESUME_PARSE = "resume.parse"
APPLICATION_SCORE = "application.score"
APPROVAL_RESUME = "approval.resume"
JOBS = (RESUME_PARSE, APPLICATION_SCORE, APPROVAL_RESUME)


def dlq(job: str) -> str:
    return f"{job}.dlq"


RESUME_PARSE_DLQ = dlq(RESUME_PARSE)
APPLICATION_SCORE_DLQ = dlq(APPLICATION_SCORE)
APPROVAL_RESUME_DLQ = dlq(APPROVAL_RESUME)
ATTEMPT_HEADER = "x-attempt"
CONNECT_TIMEOUT_SECONDS = 5.0

_QUORUM = {"x-queue-type": "quorum"}


class JobMessage(BaseModel):
    application_id: uuid.UUID
    agency_id: uuid.UUID


class ResumeParseMessage(JobMessage):
    candidate_id: uuid.UUID
    storage_key: str


class ApplicationScoreMessage(JobMessage):
    pass


class ApprovalResumeMessage(JobMessage):
    """A recruiter decided `approval_id`: resume the application's screening_pipeline."""

    approval_id: uuid.UUID


@dataclass(frozen=True)
class Topology:
    prefix: str
    retry_delays_ms: tuple[int, ...]

    @classmethod
    def from_settings(cls, settings: Settings) -> "Topology":
        return cls(settings.rabbitmq_prefix, tuple(settings.worker_retry_delays_ms))

    @property
    def exchange(self) -> str:
        return f"{self.prefix}hireops"

    def queue(self, routing_key: str) -> str:
        return f"{self.prefix}{routing_key}"

    @property
    def max_attempts(self) -> int:
        return 1 + len(self.retry_delays_ms)

    def retry_key(self, job: str, attempt: int) -> str:
        """Routing key for the retry of `job` after failed attempt `attempt` (1-based)."""
        return f"{job}.retry.{self.retry_delays_ms[attempt - 1]}ms"

    def routing_keys(self) -> list[str]:
        """Every queue's routing key (queue name without the prefix)."""
        keys = []
        for job in JOBS:
            retries = [self.retry_key(job, n) for n in range(1, self.max_attempts)]
            keys += [job, *retries, dlq(job)]
        return keys


async def declare(channel: AbstractChannel, topology: Topology) -> None:
    """Declare exchange, queues and bindings. Idempotent; safe from the API and the worker."""
    exchange = await channel.declare_exchange(
        topology.exchange, aio_pika.ExchangeType.DIRECT, durable=True
    )

    async def queue(routing_key: str, **arguments: object) -> None:
        declared = await channel.declare_queue(
            topology.queue(routing_key), durable=True, arguments={**_QUORUM, **arguments}
        )
        await declared.bind(exchange, routing_key)

    for job in JOBS:
        await queue(
            job,
            **{
                "x-dead-letter-exchange": topology.exchange,
                "x-dead-letter-routing-key": dlq(job),
            },
        )
        for attempt, delay in enumerate(topology.retry_delays_ms, start=1):
            await queue(
                topology.retry_key(job, attempt),
                **{
                    "x-message-ttl": delay,
                    "x-dead-letter-exchange": topology.exchange,
                    "x-dead-letter-routing-key": job,
                },
            )
        await queue(dlq(job))


async def publish(
    channel: AbstractChannel,
    topology: Topology,
    routing_key: str,
    body: BaseModel,
    *,
    message_id: str,
    attempt: int = 1,
    headers: dict[str, str | int] | None = None,
) -> None:
    """Publish a persistent JSON message and wait for the broker's confirmation.

    `mandatory=True` (with `on_return_raises` on the channel) turns an unroutable message into
    an error instead of a silent drop.
    """
    exchange = await channel.get_exchange(topology.exchange, ensure=False)
    message = aio_pika.Message(
        body=body.model_dump_json().encode(),
        content_type="application/json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        message_id=message_id,
        headers={ATTEMPT_HEADER: attempt, **(headers or {})},
    )
    await exchange.publish(message, routing_key, mandatory=True)


class Broker:
    """The API's publisher: one robust connection, opened lazily on first use.

    Lazy, so the API starts (and /health can report RabbitMQ as down) without RabbitMQ.
    Once connected, aio-pika's robust connection reconnects by itself.
    """

    def __init__(self, url: str, topology: Topology) -> None:
        self._url = url
        self.topology = topology
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractChannel | None = None
        self._lock = asyncio.Lock()

    async def _get_channel(self) -> AbstractChannel:
        async with self._lock:
            if self._channel is None:
                connection = await aio_pika.connect_robust(
                    self._url, timeout=CONNECT_TIMEOUT_SECONDS
                )
                try:
                    channel = await connection.channel(on_return_raises=True)
                    await declare(channel, self.topology)
                except BaseException:
                    await connection.close()
                    raise
                self._connection, self._channel = connection, channel
            return self._channel

    async def publish_resume_parse(self, message: ResumeParseMessage) -> None:
        channel = await self._get_channel()
        await publish(
            channel,
            self.topology,
            RESUME_PARSE,
            message,
            message_id=str(message.application_id),
        )

    async def publish_approval_resume(self, message: ApprovalResumeMessage) -> None:
        channel = await self._get_channel()
        await publish(
            channel, self.topology, APPROVAL_RESUME, message, message_id=str(message.approval_id)
        )

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
        self._connection = self._channel = None
