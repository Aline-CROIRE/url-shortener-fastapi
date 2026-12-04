"""The outbox relay: moves saved events from the outbox table into RabbitMQ.

Run it as its own process:  python -m app.messaging.outbox_relay

Each round, in ONE database transaction:
  1. SELECT the oldest waiting events ... FOR UPDATE SKIP LOCKED   (claim them)
  2. publish each one to RabbitMQ and wait for its confirm
  3. DELETE them                                                    (then COMMIT)
If RabbitMQ fails half-way, the transaction rolls back and every event stays in the
table for the next round. Some may then be published twice: delivery is AT LEAST
once, and the worker is written to accept duplicates.

Polling (Aline's choice): when a round finds fewer events than a full batch, the
relay sleeps outbox_poll_seconds (1 s) and looks again. A full batch means there may
be more, so it goes again at once.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import OutboxEvent
from app.repositories.outbox import OutboxRepository

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AsyncSession]
Sleep = Callable[[float], Awaitable[None]]


class EventPublisher(Protocol):
    """Anything that can publish one outbox event and confirm it (RabbitMQ, or a fake)."""

    async def publish(self, event: OutboxEvent) -> None:
        """Publish the event; return only once it is safely stored."""
        ...


async def relay_once(
    session_factory: SessionFactory,
    publisher: EventPublisher,
    batch_size: int,
    event_types: Sequence[str] | None = None,
) -> int:
    """Publish up to batch_size waiting events (of these types), oldest first.

    Returns how many were published.

    Raises:
        Exception: Whatever the publisher raised; nothing was deleted then.
    """
    claim = OutboxRepository.claim_statement(batch_size, event_types)
    async with session_factory() as session, session.begin():
        events = list(await session.scalars(claim))
        for event in events:
            await publisher.publish(event)  # one failure -> rollback, all stay
        if events:
            await session.execute(OutboxRepository.delete_statement([e.id for e in events]))
    if events:
        logger.info("Published %d outbox events", len(events))
    return len(events)


async def run_relay(
    session_factory: SessionFactory,
    publisher: EventPublisher,
    *,
    batch_size: int,
    poll_seconds: float,
    event_types: Sequence[str] | None = None,
    sleep: Sleep = asyncio.sleep,
    once: Callable[..., Awaitable[int]] = relay_once,
) -> None:
    """Relay forever. A failed round is logged and tried again; it never stops the loop."""
    while True:
        try:
            sent = await once(session_factory, publisher, batch_size, event_types)
        except Exception:
            logger.exception("Outbox relay round failed; trying again")
            sent = 0
        if sent < batch_size:  # a full batch: there may be more, go again at once
            await sleep(poll_seconds)


async def main() -> None:  # pragma: no cover - the process entry point, run in Docker
    """Connect to the database and RabbitMQ, declare the queues, relay forever."""
    import aio_pika

    from app.core.config import get_settings
    from app.core.logging import setup_logging
    from app.db.database import create_engine, create_session_factory
    from app.messaging.events import RABBITMQ_EVENTS
    from app.messaging.rabbit import (
        RabbitPublisher,
        Topology,
        declare_topology,
        open_publisher_channel,
    )

    settings = get_settings()
    setup_logging(settings.debug, settings.log_format)
    # One relay needs one connection at a time (plus one spare)
    engine = create_engine(settings.database_url, settings.db_echo, 1, 1, settings.db_pool_timeout)
    # connect_robust: reconnects by itself after a RabbitMQ restart
    connection = await aio_pika.connect_robust(settings.rabbitmq_url.get_secret_value())
    async with connection:
        channel = await open_publisher_channel(connection)  # confirms + loud returns
        names = Topology()
        await declare_topology(channel, names, settings.preview_job_retry_seconds)
        exchange = await channel.get_exchange(names.exchange)
        logger.info("Outbox relay started")
        await run_relay(
            create_session_factory(engine),
            RabbitPublisher(exchange),
            batch_size=settings.outbox_batch_size,
            poll_seconds=settings.outbox_poll_seconds,
            event_types=RABBITMQ_EVENTS,  # click events are the Kafka relay's
        )


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())
