"""The Kafka side, against a REAL Kafka (skipped when none is running).

Each test uses its own topic name, so it never touches url.clicks.
"""

import os
import uuid

import pytest
from aiokafka import AIOKafkaConsumer
from aiokafka.errors import KafkaConnectionError

from app.messaging.events import CLICK_RECORDED
from app.messaging.kafka import EVENT_ID_HEADER, EVENT_TYPE_HEADER, KafkaPublisher, new_producer
from app.models import OutboxEvent

pytestmark = pytest.mark.anyio

TEST_KAFKA = os.environ.get("TEST_KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9094")


async def test_an_event_is_published_keyed_by_url_with_its_id() -> None:
    topic = f"test-clicks-{uuid.uuid4().hex[:8]}"
    producer = new_producer(TEST_KAFKA)
    try:
        await producer.start()
    except KafkaConnectionError:  # pragma: no cover - only when no Kafka runs
        pytest.skip(f"No Kafka at {TEST_KAFKA}")
    event = OutboxEvent(
        id=1,
        event_id=uuid.uuid4(),
        event_type=CLICK_RECORDED,
        payload={"url_id": 42, "clicked_at": "2026-12-04T15:30:00Z", "country": "RW"},
    )
    try:
        await KafkaPublisher(producer, topic).publish(event)
    finally:
        await producer.stop()

    consumer = AIOKafkaConsumer(
        topic, bootstrap_servers=TEST_KAFKA, auto_offset_reset="earliest", group_id=None
    )
    await consumer.start()
    try:
        record = await consumer.getone()
    finally:
        await consumer.stop()

    assert record.key == b"42"  # same URL -> same partition -> in order
    assert record.value == b'{"url_id":42,"clicked_at":"2026-12-04T15:30:00Z","country":"RW"}'
    assert dict(record.headers) == {
        EVENT_ID_HEADER: str(event.event_id).encode(),  # lets the consumer skip duplicates
        EVENT_TYPE_HEADER: CLICK_RECORDED.encode(),
    }
