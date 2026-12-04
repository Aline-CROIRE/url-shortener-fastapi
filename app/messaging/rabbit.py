"""RabbitMQ: the exchanges and queues we use, and publishing an outbox event.

The post office:
- EXCHANGE (topic) "url_shortener.events": the sorting office. A message goes in with a
  routing key ("preview.requested") and is copied to every queue bound to that key.
- QUEUE "preview.requests": the preview worker's mailbox.
- QUEUE "preview.requests.retry": a waiting room. A message sits here retry_seconds
  (its TTL), then RabbitMQ sends it back to the exchange -> the mailbox again.
- DEAD-LETTER exchange + QUEUE "preview.requests.dead": where a message goes when the
  worker REJECTS it (broken, or failed too often). A human can look at it, or replay it.

    publisher ──► events exchange ──► preview.requests ──► worker
                       ▲                     │ reject
         TTL expired   │                     ▼
       preview.requests.retry        dead exchange ──► preview.requests.dead
"""

import json
from dataclasses import dataclass
from typing import Any

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractConnection, AbstractExchange

from app.messaging.events import PREVIEW_REQUESTED
from app.models import OutboxEvent

REQUEST_ID_HEADER = "x-request-id"
ATTEMPT_HEADER = "x-attempt"


@dataclass(frozen=True)
class Topology:
    """The names of our exchanges and queues; tests use a prefix of their own."""

    prefix: str = ""

    @property
    def exchange(self) -> str:
        """The topic exchange every event is published to."""
        return f"{self.prefix}url_shortener.events"

    @property
    def dead_exchange(self) -> str:
        """Where rejected messages are sent (dead-letter exchange)."""
        return f"{self.prefix}url_shortener.dead"

    @property
    def queue(self) -> str:
        """The preview worker's queue."""
        return f"{self.prefix}preview.requests"

    @property
    def retry_queue(self) -> str:
        """The waiting room: messages come back to the queue after a delay."""
        return f"{self.prefix}preview.requests.retry"

    @property
    def dead_queue(self) -> str:
        """Messages that will not be retried any more."""
        return f"{self.prefix}preview.requests.dead"


async def declare_topology(channel: AbstractChannel, names: Topology, retry_seconds: float) -> None:
    """Create the exchanges, queues and bindings (if they don't exist yet).

    Declaring is idempotent: the relay and the worker both do it at start, whoever
    comes first creates them. Everything is DURABLE: it survives a RabbitMQ restart.
    A queue's arguments (like the retry delay) can't change once it exists: delete the
    queue first (RabbitMQ refuses a declaration with other arguments).
    """
    events = await channel.declare_exchange(
        names.exchange, aio_pika.ExchangeType.TOPIC, durable=True
    )
    dead = await channel.declare_exchange(
        names.dead_exchange, aio_pika.ExchangeType.DIRECT, durable=True
    )
    queue = await channel.declare_queue(
        names.queue,
        durable=True,
        # A rejected message goes to the dead-letter exchange, with this routing key
        arguments={
            "x-dead-letter-exchange": names.dead_exchange,
            "x-dead-letter-routing-key": names.queue,
        },
    )
    await queue.bind(events, routing_key=PREVIEW_REQUESTED)
    # The waiting room: nobody consumes it. When a message's TTL runs out, RabbitMQ
    # "dead-letters" it to the events exchange with the original routing key
    await channel.declare_queue(
        names.retry_queue,
        durable=True,
        arguments={
            "x-message-ttl": round(retry_seconds * 1000),
            "x-dead-letter-exchange": names.exchange,
            "x-dead-letter-routing-key": PREVIEW_REQUESTED,
        },
    )
    dead_queue = await channel.declare_queue(names.dead_queue, durable=True)
    await dead_queue.bind(dead, routing_key=names.queue)


async def open_publisher_channel(connection: AbstractConnection) -> AbstractChannel:
    """Open a channel on which a publish fails LOUDLY if RabbitMQ can't take the message.

    - publisher confirms (on by default): publish() waits until RabbitMQ stored it.
    - on_return_raises=True: a message no queue is bound to comes back RETURNED, and
      publish() raises. Without it aio-pika only logs a warning, and the relay would
      delete an event that never reached any queue (found by a test, Phase 9b).
    """
    return await connection.channel(publisher_confirms=True, on_return_raises=True)


class RabbitPublisher:
    """Publishes outbox events to the events exchange, and waits for RabbitMQ's OK."""

    def __init__(self, exchange: AbstractExchange) -> None:
        """Use an exchange from a channel made by open_publisher_channel()."""
        self._exchange = exchange

    async def publish(self, event: OutboxEvent) -> None:
        """Publish one event; returns only once RabbitMQ has safely stored it.

        - PERSISTENT: written to disk, survives a RabbitMQ restart.
        - message_id = the event's id: a consumer can recognise a duplicate.
        - mandatory=True: if no queue is bound to the routing key, RabbitMQ returns
          the message and this raises, instead of silently dropping it.

        Raises:
            aio_pika.exceptions.DeliveryError: RabbitMQ could not route or store it.
        """
        request_id = event.payload.get("request_id")
        message = aio_pika.Message(
            body=json_bytes(event.payload),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=str(event.event_id),
            type=event.event_type,
            headers={REQUEST_ID_HEADER: request_id} if request_id else {},
        )
        await self._exchange.publish(message, routing_key=event.event_type, mandatory=True)


def json_bytes(payload: dict[str, Any]) -> bytes:
    """Return compact JSON bytes, the same as a pydantic model_dump_json()."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
