"""The RabbitMQ side, against a REAL RabbitMQ (skipped when none is running).

Each test declares its own queues (a unique prefix) and deletes them afterwards,
so it never touches the queues of a running worker.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import aio_pika
import pytest
from aio_pika.abc import AbstractChannel, AbstractQueue

from app.messaging.events import PREVIEW_REQUESTED
from app.messaging.preview_worker import Decision, process_message, retry_sender
from app.messaging.rabbit import (
    RabbitPublisher,
    Topology,
    declare_topology,
    open_publisher_channel,
)
from app.models import OutboxEvent

pytestmark = pytest.mark.anyio

TEST_RABBITMQ_URL = os.environ.get("TEST_RABBITMQ_URL", "amqp://guest:guest@127.0.0.1:5672/")


@pytest.fixture
async def channel() -> AsyncIterator[AbstractChannel]:
    try:
        connection = await aio_pika.connect(TEST_RABBITMQ_URL, timeout=2)
    except (OSError, aio_pika.exceptions.AMQPConnectionError):  # pragma: no cover
        pytest.skip(f"No RabbitMQ at {TEST_RABBITMQ_URL}")
    async with connection:
        # The relay's own channel set-up, so these tests check what production does
        yield await open_publisher_channel(connection)


@pytest.fixture
async def topology(channel: AbstractChannel) -> AsyncIterator[Topology]:
    names = Topology(prefix=f"test-{uuid.uuid4().hex[:8]}.")
    await declare_topology(channel, names, retry_seconds=0.3)
    yield names
    for queue in (names.queue, names.retry_queue, names.dead_queue):
        await channel.queue_delete(queue)
    for exchange in (names.exchange, names.dead_exchange):
        await channel.exchange_delete(exchange)


async def get_one(
    channel: AbstractChannel, name: str, wait: float = 3.0
) -> aio_pika.abc.AbstractIncomingMessage:
    queue: AbstractQueue = await channel.get_queue(name, ensure=False)
    deadline = asyncio.get_running_loop().time() + wait
    while asyncio.get_running_loop().time() < deadline:
        message = await queue.get(fail=False, no_ack=False)
        if message is not None:
            return message
        await asyncio.sleep(0.05)
    raise AssertionError(f"no message in {name}")


def event(n: int = 1) -> OutboxEvent:
    return OutboxEvent(
        id=n,
        event_id=uuid.uuid4(),
        event_type=PREVIEW_REQUESTED,
        payload={"url_id": n, "original_url": "https://www.python.org/", "request_id": "req-mq"},
    )


async def publish(channel: AbstractChannel, topology: Topology, outbox_event: OutboxEvent) -> None:
    exchange = await channel.get_exchange(topology.exchange)
    await RabbitPublisher(exchange).publish(outbox_event)


async def test_a_published_event_reaches_the_preview_queue_durably(
    channel: AbstractChannel, topology: Topology
) -> None:
    outbox_event = event()
    await publish(channel, topology, outbox_event)

    message = await get_one(channel, topology.queue)

    assert (
        message.body
        == b'{"url_id":1,"original_url":"https://www.python.org/","request_id":"req-mq"}'
    )
    assert message.message_id == str(outbox_event.event_id)  # one id per event
    assert message.type == PREVIEW_REQUESTED
    assert message.content_type == "application/json"
    assert message.delivery_mode == aio_pika.DeliveryMode.PERSISTENT  # survives a restart
    assert message.headers["x-request-id"] == "req-mq"
    await message.ack()


async def test_a_retried_message_comes_back_after_the_delay(
    channel: AbstractChannel, topology: Topology
) -> None:
    await publish(channel, topology, event())
    first = await get_one(channel, topology.queue)

    class Retry:
        async def handle(self, raw: bytes, attempt: int) -> Decision:
            return Decision.RETRY

    await process_message(first, Retry(), retry_sender(channel, topology))

    # It waits in the retry queue (TTL 0.3 s), then RabbitMQ sends it back
    again = await get_one(channel, topology.queue)
    assert again.headers["x-attempt"] == 2
    assert again.body == first.body
    await again.ack()


async def test_a_dead_message_lands_in_the_dead_letter_queue(
    channel: AbstractChannel, topology: Topology
) -> None:
    await publish(channel, topology, event())
    message = await get_one(channel, topology.queue)

    class Dead:
        async def handle(self, raw: bytes, attempt: int) -> Decision:
            return Decision.DEAD

    await process_message(message, Dead(), retry_sender(channel, topology))

    dead = await get_one(channel, topology.dead_queue)
    assert dead.body == message.body  # kept for a human to look at, or replay
    await dead.ack()


async def test_declaring_the_topology_twice_is_harmless(
    channel: AbstractChannel, topology: Topology
) -> None:
    # The relay AND the worker declare it at start: whoever comes first creates it
    await declare_topology(channel, topology, retry_seconds=0.3)


async def test_an_unroutable_event_is_an_error_not_a_silent_loss(
    channel: AbstractChannel, topology: Topology
) -> None:
    lost = event()
    lost.event_type = "nobody.listens"

    # mandatory=True + publisher confirms: RabbitMQ says it could not route it, so
    # the relay's transaction rolls back and the event stays in the outbox
    with pytest.raises(aio_pika.exceptions.DeliveryError):
        await publish(channel, topology, lost)
