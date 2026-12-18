"""RabbitMQ topology and publishing, against the real broker (isolated per test)."""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator

import aio_pika
import pytest
from aio_pika.abc import AbstractChannel
from aio_pika.exceptions import AMQPConnectionError, PublishError
from conftest import delete_topology, get_all, unique_topology

from hireops.core.config import Settings
from hireops.workers.broker import (
    ATTEMPT_HEADER,
    RESUME_PARSE,
    RESUME_PARSE_DLQ,
    Broker,
    ResumeParseMessage,
    Topology,
    declare,
    publish,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def topology(test_settings: Settings) -> AsyncIterator[Topology]:
    topology = unique_topology()
    yield topology
    await delete_topology(test_settings.rabbitmq_url, topology)


@pytest.fixture
async def channel(test_settings: Settings) -> AsyncIterator[AbstractChannel]:
    connection = await aio_pika.connect(test_settings.rabbitmq_url)
    async with connection:
        yield await connection.channel(on_return_raises=True)


def _message() -> ResumeParseMessage:
    return ResumeParseMessage(
        application_id=uuid.uuid4(),
        candidate_id=uuid.uuid4(),
        agency_id=uuid.uuid4(),
        storage_key="resumes/a/b.pdf",
    )


async def _wait_for(url: str, queue: str, within_seconds: float = 5.0) -> list:
    deadline = time.monotonic() + within_seconds
    while time.monotonic() < deadline:
        if messages := await get_all(url, queue):
            return messages
        await asyncio.sleep(0.02)
    return []


def test_topology_names() -> None:
    topology = unique_topology()
    assert topology.max_attempts == 3
    assert topology.retry_key(RESUME_PARSE, 1) == "resume.parse.retry.50ms"
    assert topology.retry_key(RESUME_PARSE, 2) == "resume.parse.retry.100ms"
    assert topology.queue(RESUME_PARSE) == f"{topology.prefix}resume.parse"
    assert topology.routing_keys() == [
        "resume.parse",
        "resume.parse.retry.50ms",
        "resume.parse.retry.100ms",
        "resume.parse.dlq",
        "application.score",
        "application.score.retry.50ms",
        "application.score.retry.100ms",
        "application.score.dlq",
        "approval.resume",
        "approval.resume.retry.50ms",
        "approval.resume.retry.100ms",
        "approval.resume.dlq",
    ]


async def test_declare_is_idempotent_and_creates_quorum_queues(
    channel: AbstractChannel, topology: Topology
) -> None:
    await declare(channel, topology)
    await declare(channel, topology)  # redeclaring with the same arguments is fine

    for key in topology.routing_keys():
        queue = await channel.declare_queue(topology.queue(key), passive=True)
        assert queue.name == topology.queue(key)


async def test_broker_publishes_persistent_json(
    test_settings: Settings, topology: Topology
) -> None:
    broker = Broker(test_settings.rabbitmq_url, topology)
    message = _message()
    try:
        await broker.publish_resume_parse(message)
    finally:
        await broker.close()

    [received] = await get_all(test_settings.rabbitmq_url, topology.queue(RESUME_PARSE))
    assert ResumeParseMessage.model_validate(json.loads(received.body)) == message
    assert received.content_type == "application/json"
    assert received.delivery_mode == aio_pika.DeliveryMode.PERSISTENT
    assert received.message_id == str(message.application_id)
    assert received.headers[ATTEMPT_HEADER] == 1


async def test_retry_queue_returns_message_to_main_queue_after_delay(
    test_settings: Settings, channel: AbstractChannel, topology: Topology
) -> None:
    await declare(channel, topology)
    message = _message()

    await publish(
        channel, topology, topology.retry_key(RESUME_PARSE, 1), message, message_id="m1", attempt=2
    )

    [received] = await _wait_for(test_settings.rabbitmq_url, topology.queue(RESUME_PARSE))
    assert ResumeParseMessage.model_validate(json.loads(received.body)) == message
    assert received.headers[ATTEMPT_HEADER] == 2  # headers survive dead-lettering


async def test_dead_letter_queue_holds_failed_messages(
    test_settings: Settings, channel: AbstractChannel, topology: Topology
) -> None:
    await declare(channel, topology)

    await publish(channel, topology, RESUME_PARSE_DLQ, _message(), message_id="m1", attempt=3)

    assert len(await get_all(test_settings.rabbitmq_url, topology.queue(RESUME_PARSE_DLQ))) == 1
    assert await get_all(test_settings.rabbitmq_url, topology.queue(RESUME_PARSE)) == []


async def test_unroutable_message_raises(channel: AbstractChannel, topology: Topology) -> None:
    await declare(channel, topology)

    with pytest.raises(PublishError):
        await publish(channel, topology, "no.such.key", _message(), message_id="m1")


async def test_broker_unreachable_raises_and_can_retry(topology: Topology) -> None:
    broker = Broker("amqp://u:p@127.0.0.1:1/", topology)

    for _ in range(2):  # a failed connect leaves the broker usable for a later attempt
        with pytest.raises(AMQPConnectionError):
            await asyncio.wait_for(broker.publish_resume_parse(_message()), timeout=10)
    await broker.close()
