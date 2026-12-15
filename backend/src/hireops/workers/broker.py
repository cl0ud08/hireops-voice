"""RabbitMQ topology and publishing for background jobs (RabbitMQ is for background jobs only).

Topology (all durable quorum queues, on one direct exchange):

    exchange `hireops`
      resume.parse                    -> queue resume.parse            (the worker consumes this;
                                         rejected or over-delivered messages dead-letter to the
                                         DLQ instead of being dropped)
      resume.parse.retry.<delay>ms    -> queue resume.parse.retry.<delay>ms
                                         (message TTL = delay, then dead-lettered back to
                                          `resume.parse`: a delayed retry without plugins)
      resume.parse.dlq                -> queue resume.parse.dlq        (failed for good; inspect
                                                                         in the management UI)

Retry queues are named after their delay because RabbitMQ refuses to redeclare a queue with
different arguments: changing RESUME_PARSE_RETRY_DELAYS_MS simply creates new queues. (Changing
the arguments of an existing queue means deleting it first; production would use policies.)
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
RESUME_PARSE_DLQ = "resume.parse.dlq"
ATTEMPT_HEADER = "x-attempt"
CONNECT_TIMEOUT_SECONDS = 5.0

_QUORUM = {"x-queue-type": "quorum"}


class ResumeParseMessage(BaseModel):
    application_id: uuid.UUID
    candidate_id: uuid.UUID
    agency_id: uuid.UUID
    storage_key: str


@dataclass(frozen=True)
class Topology:
    prefix: str
    retry_delays_ms: tuple[int, ...]

    @classmethod
    def from_settings(cls, settings: Settings) -> "Topology":
        return cls(settings.rabbitmq_prefix, tuple(settings.resume_parse_retry_delays_ms))

    @property
    def exchange(self) -> str:
        return f"{self.prefix}hireops"

    def queue(self, routing_key: str) -> str:
        return f"{self.prefix}{routing_key}"

    @property
    def max_attempts(self) -> int:
        return 1 + len(self.retry_delays_ms)

    def retry_key(self, attempt: int) -> str:
        """Routing key for the retry after failed attempt `attempt` (1-based)."""
        return f"{RESUME_PARSE}.retry.{self.retry_delays_ms[attempt - 1]}ms"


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

    await queue(
        RESUME_PARSE,
        **{
            "x-dead-letter-exchange": topology.exchange,
            "x-dead-letter-routing-key": RESUME_PARSE_DLQ,
        },
    )
    for attempt, delay in enumerate(topology.retry_delays_ms, start=1):
        await queue(
            topology.retry_key(attempt),
            **{
                "x-message-ttl": delay,
                "x-dead-letter-exchange": topology.exchange,
                "x-dead-letter-routing-key": RESUME_PARSE,
            },
        )
    await queue(RESUME_PARSE_DLQ)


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

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
        self._connection = self._channel = None
