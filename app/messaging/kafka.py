"""Kafka: publish click events (Module 9, Phase 10).

Why Kafka here, when we already have RabbitMQ?
- RabbitMQ is a to-do list: a message is a JOB for one worker, and is gone once done.
- Kafka is a diary (a log): every click is an EVENT, kept for days, in order, and any
  number of readers (consumer groups) can read it, each at its own pace, and replay
  it from the start to rebuild a read model. That is what analytics needs.

Run the relay as its own process:  python -m app.messaging.kafka
"""

import asyncio
import logging

from aiokafka import AIOKafkaProducer

from app.messaging.rabbit import json_bytes
from app.models import OutboxEvent

logger = logging.getLogger(__name__)

EVENT_ID_HEADER = "event-id"
EVENT_TYPE_HEADER = "event-type"


def new_producer(bootstrap_servers: str) -> AIOKafkaProducer:
    """Create a producer that never loses or duplicates a send on its own.

    acks="all": the send counts only when every in-sync copy of the partition has it.
    enable_idempotence: if a send is retried after a network blip, Kafka drops the
    duplicate (per producer). Duplicates from the outbox relay re-sending after a
    crash are still possible: the consumer handles those (event id).
    """
    return AIOKafkaProducer(
        bootstrap_servers=bootstrap_servers, acks="all", enable_idempotence=True
    )


class KafkaPublisher:
    """Publishes outbox events to one Kafka topic, keyed by URL."""

    def __init__(self, producer: AIOKafkaProducer, topic: str) -> None:
        """Use a started producer (see new_producer)."""
        self._producer = producer
        self._topic = topic

    async def publish(self, event: OutboxEvent) -> None:
        """Send one event and wait for Kafka's acknowledgement.

        The KEY is the url_id: Kafka puts every event with the same key in the same
        partition, so the clicks of one URL are always read in order.
        """
        await self._producer.send_and_wait(
            self._topic,
            value=json_bytes(event.payload),
            key=str(event.payload["url_id"]).encode(),
            headers=[
                (EVENT_ID_HEADER, str(event.event_id).encode()),
                (EVENT_TYPE_HEADER, event.event_type.encode()),
            ],
        )


async def main() -> None:  # pragma: no cover - the process entry point, run in Docker
    """Run the Kafka relay: click events from the outbox to the url.clicks topic."""
    from app.core.config import get_settings
    from app.core.logging import setup_logging
    from app.db.database import create_engine, create_session_factory
    from app.messaging.events import KAFKA_EVENTS
    from app.messaging.outbox_relay import run_relay

    settings = get_settings()
    setup_logging(settings.debug, settings.log_format)
    engine = create_engine(settings.database_url, settings.db_echo, 1, 1, settings.db_pool_timeout)
    producer = new_producer(settings.kafka_bootstrap_servers)
    await producer.start()
    try:
        logger.info("Kafka relay started")
        await run_relay(
            create_session_factory(engine),
            KafkaPublisher(producer, settings.kafka_clicks_topic),
            batch_size=settings.outbox_batch_size,
            poll_seconds=settings.outbox_poll_seconds,
            event_types=KAFKA_EVENTS,  # preview events are the RabbitMQ relay's
        )
    finally:
        await producer.stop()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())
