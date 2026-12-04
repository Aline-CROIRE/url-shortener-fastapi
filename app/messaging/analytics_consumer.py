"""The analytics consumer: builds the CQRS read model from Kafka click events.

Run it as its own process:  python -m app.messaging.analytics_consumer

It reads the url.clicks topic as the consumer group "analytics-read-model". Kafka
remembers, per group, how far it has read (the committed OFFSET). We commit an offset
only AFTER the event is safely in the read model, so a crash means "read it again",
never "skip it" (at least once; processed_events turns that into exactly-once counts).

    applied / duplicate / URL gone  -> commit, next
    database down                   -> wait and try the SAME event again (no commit)
    broken event (poison)           -> copy to url.clicks.dead, commit, next
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from enum import StrEnum
from typing import Any, Protocol

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.messaging.events import ClickRecorded
from app.messaging.kafka import EVENT_ID_HEADER
from app.repositories.analytics_read_model import apply_click

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AsyncSession]
Headers = Sequence[tuple[str, bytes]]
DEAD_SUFFIX = ".dead"
RETRY_SECONDS = 5.0


class Outcome(StrEnum):
    """What happened to one event."""

    APPLIED = "applied"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"  # its URL no longer exists
    RETRY = "retry"  # database problem: try the same event again
    DEAD = "dead"  # broken: never retry


class Record(Protocol):
    """The parts of a Kafka record we use (aiokafka's ConsumerRecord has them)."""

    topic: str
    key: bytes | None
    value: bytes | None
    headers: Headers


def header(headers: Headers, name: str) -> str | None:
    """Return a header's value as text, or None."""
    for key, value in headers:
        if key == name:
            return value.decode(errors="replace")
    return None


class ClickProjection:
    """Applies one click event to the read model, in one transaction."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Keep the database session factory."""
        self._session_factory = session_factory

    async def handle(self, value: bytes | None, headers: Headers) -> Outcome:
        """Validate the event and apply it (see the module docstring)."""
        try:
            event_id = uuid.UUID(header(headers, EVENT_ID_HEADER) or "")
            click = ClickRecorded.model_validate_json(value or b"")
        except (ValueError, ValidationError):  # bad id or bad body: a poison event
            logger.error("Broken click event, sent to the dead-letter topic")
            return Outcome.DEAD
        try:
            async with self._session_factory() as session, session.begin():
                applied = await apply_click(session, event_id, click)
        except IntegrityError:
            # The URL was removed for good (its rows cascade away): nothing to count
            logger.warning("Click for url_id=%s skipped: the URL no longer exists", click.url_id)
            return Outcome.SKIPPED
        except SQLAlchemyError:
            logger.exception("Read model not updated (database); will retry")
            return Outcome.RETRY
        return Outcome.APPLIED if applied else Outcome.DUPLICATE


class Handler(Protocol):
    """Anything that turns one event into an outcome."""

    async def handle(self, value: bytes | None, headers: Headers) -> Outcome:
        """Handle one event."""
        ...


DeadLetter = Callable[[Record], Awaitable[None]]


async def handle_record(
    record: Record,
    handler: Handler,
    dead_letter: DeadLetter,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    retry_seconds: float = RETRY_SECONDS,
) -> Outcome:
    """Handle one record until it is done; only then may its offset be committed."""
    while True:
        outcome = await handler.handle(record.value, record.headers)
        if outcome is not Outcome.RETRY:
            break
        await sleep(retry_seconds)  # the database is down: keep this place in the log
    if outcome is Outcome.DEAD:
        await dead_letter(record)
    return outcome


class Consumer(Protocol):
    """The parts of aiokafka's AIOKafkaConsumer we use."""

    def __aiter__(self) -> Any:
        """Iterate over records, forever."""
        ...

    async def commit(self) -> None:
        """Save the group's position (offset) in the topic."""
        ...


async def consume(consumer: Consumer, handler: Handler, dead_letter: DeadLetter) -> None:
    """Read records forever; commit each one's offset after it was handled."""
    async for record in consumer:
        await handle_record(record, handler, dead_letter)
        await consumer.commit()


async def main() -> None:  # pragma: no cover - the process entry point, run in Docker
    """Read url.clicks as the group analytics-read-model, forever."""
    from aiokafka import AIOKafkaConsumer

    from app.core.config import get_settings
    from app.core.logging import setup_logging
    from app.db.database import create_engine, create_session_factory
    from app.messaging.kafka import new_producer
    from app.repositories.analytics_read_model import ANALYTICS_CONSUMER

    settings = get_settings()
    setup_logging(settings.debug, settings.log_format)
    engine = create_engine(settings.database_url, settings.db_echo, 1, 1, settings.db_pool_timeout)
    topic = settings.kafka_clicks_topic
    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=ANALYTICS_CONSUMER,
        enable_auto_commit=False,  # we commit after the database write, not before
        auto_offset_reset="earliest",  # a new group reads the whole log from the start
    )
    producer = new_producer(settings.kafka_bootstrap_servers)

    async def to_dead_topic(record: Record) -> None:
        await producer.send_and_wait(
            topic + DEAD_SUFFIX, value=record.value, key=record.key, headers=list(record.headers)
        )

    await producer.start()
    await consumer.start()
    try:
        logger.info("Analytics consumer started")
        await consume(consumer, ClickProjection(create_session_factory(engine)), to_dead_topic)
    finally:
        await consumer.stop()
        await producer.stop()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())
