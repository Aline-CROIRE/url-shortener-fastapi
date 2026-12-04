"""Transactional outbox + relay (Module 9, Phase 9b).

PREVIEW_MODE=async: creating a URL writes the URL AND a "preview.requested" event in
ONE transaction (the outbox table). The user gets 201 at once, with
preview_status "pending". A relay later moves each event to RabbitMQ.

Why: "save the URL, then publish to RabbitMQ" can fail in the middle (the URL saved,
the message lost). With the outbox, the event is saved exactly when the URL is.
"""

import asyncio
import itertools
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.messaging.events import PREVIEW_REQUESTED, PreviewRequested
from app.messaging.outbox_relay import relay_once, run_relay
from app.models import URL, OutboxEvent, User

API = "/api/v1/urls/"
_numbers = itertools.count(1)


@pytest.fixture
def test_settings(test_settings: Settings) -> Settings:
    return test_settings.model_copy(
        update={
            "preview_mode": "async",
            "rabbitmq_url": SecretStr("amqp://guest:guest@rabbit.test:5672/"),
            "preview_service_url": "http://preview.test:8001",
        }
    )


def outbox(run_db: Callable[..., Any]) -> list[OutboxEvent]:
    async def work(session: AsyncSession) -> list[OutboxEvent]:
        return list(await session.scalars(select(OutboxEvent).order_by(OutboxEvent.id)))

    return run_db(work)


# ------------------------------------------------------------------ writing the event


def test_async_mode_answers_at_once_with_a_pending_preview(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    response = db_client.post(
        API, json={"original_url": "https://www.python.org/"}, headers={"X-Request-ID": "req-9b"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["preview_status"] == "pending"
    [event] = outbox(run_db)
    assert event.event_type == PREVIEW_REQUESTED
    job = PreviewRequested.model_validate(event.payload)
    assert (job.url_id, job.original_url, job.request_id) == (
        body["id"],
        "https://www.python.org/",
        "req-9b",  # the trace continues in the worker
    )


def test_a_refused_create_writes_no_event(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    db_client.post(API, json={"original_url": "https://a.example/", "custom_alias": "taken-1"})

    db_client.post(API, json={"original_url": "https://b.example/", "custom_alias": "taken-1"})

    # Only the first URL's event: the failed transaction rolled its event back too
    assert len(outbox(run_db)) == 1


def test_a_replayed_create_writes_no_second_event(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    headers = {"Idempotency-Key": "once-9b"}
    db_client.post(API, json={"original_url": "https://www.python.org/"}, headers=headers)
    db_client.post(API, json={"original_url": "https://www.python.org/"}, headers=headers)

    assert len(outbox(run_db)) == 1


# ------------------------------------------------------------------ the relay


class RecordingPublisher:
    """Stands in for RabbitMQ: remembers what was published, can be made to fail."""

    def __init__(self, fail_after: int | None = None) -> None:
        self.published: list[OutboxEvent] = []
        self.fail_after = fail_after

    async def publish(self, event: OutboxEvent) -> None:
        if self.fail_after is not None and len(self.published) >= self.fail_after:
            raise ConnectionError("RabbitMQ is down")
        self.published.append(event)


@pytest.fixture
async def committed(test_settings: Settings) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions on the test database that really COMMIT (the relay's view).

    SKIP LOCKED is about other transactions, so these tests need real commits.
    Everything they write is deleted afterwards.
    """
    engine = create_async_engine(test_settings.test_database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    async with factory() as session, session.begin():
        await session.execute(delete(OutboxEvent))
        await session.execute(delete(User).where(User.email.like("relay%@example.com")))
    await engine.dispose()


async def add_events(factory: async_sessionmaker[AsyncSession], count: int) -> list[int]:
    n = next(_numbers)
    async with factory() as session, session.begin():
        user = User(email=f"relay{n}@example.com", username=f"relay{n}", hashed_password="!")
        url = URL(original_url="https://www.python.org/", short_code=f"relay{n:02d}", owner=user)
        session.add(url)
        await session.flush()
        events = [
            OutboxEvent(
                event_type=PREVIEW_REQUESTED,
                payload=PreviewRequested(
                    url_id=url.id, original_url=f"https://x{n}.example/"
                ).model_dump(),
            )
            for n in range(count)
        ]
        session.add_all(events)
        await session.flush()
        return [event.id for event in events]


async def remaining(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(OutboxEvent)) or 0


@pytest.mark.anyio
async def test_the_relay_publishes_in_order_and_then_removes_the_events(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    ids = await add_events(committed, 3)
    publisher = RecordingPublisher()

    sent = await relay_once(committed, publisher, batch_size=10)

    assert sent == 3
    assert [event.id for event in publisher.published] == ids  # oldest first
    assert await remaining(committed) == 0  # now in RabbitMQ: nothing left to send


@pytest.mark.anyio
async def test_an_empty_outbox_publishes_nothing(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    publisher = RecordingPublisher()

    assert await relay_once(committed, publisher, batch_size=10) == 0
    assert publisher.published == []


def test_an_event_shows_its_id_and_type() -> None:
    event = OutboxEvent(id=7, event_type=PREVIEW_REQUESTED, payload={})

    assert repr(event) == "<OutboxEvent id=7 type=preview.requested>"


@pytest.mark.anyio
async def test_a_batch_takes_at_most_batch_size_events(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    await add_events(committed, 5)

    assert await relay_once(committed, RecordingPublisher(), batch_size=2) == 2
    assert await remaining(committed) == 3


@pytest.mark.anyio
async def test_if_rabbitmq_fails_nothing_is_lost(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    await add_events(committed, 3)

    with pytest.raises(ConnectionError):
        await relay_once(committed, RecordingPublisher(fail_after=1), batch_size=10)

    # Rolled back: all 3 are still waiting. The 1 already sent will be sent again
    # (AT LEAST once), which is why the worker must accept duplicates
    assert await remaining(committed) == 3


@pytest.mark.anyio
async def test_two_relays_never_take_the_same_event(
    committed: async_sessionmaker[AsyncSession],
) -> None:
    await add_events(committed, 4)
    first_holds_its_rows = asyncio.Event()
    release_first = asyncio.Event()

    class SlowPublisher(RecordingPublisher):
        async def publish(self, event: OutboxEvent) -> None:
            await super().publish(event)
            first_holds_its_rows.set()
            await release_first.wait()  # keep the transaction (and row locks) open

    slow = SlowPublisher()
    first = asyncio.create_task(relay_once(committed, slow, batch_size=2))
    await first_holds_its_rows.wait()

    # The second relay SKIPS the 2 locked rows instead of waiting for them
    second = RecordingPublisher()
    assert await relay_once(committed, second, batch_size=10) == 2
    release_first.set()
    assert await first == 2

    sent_ids = [e.id for e in slow.published] + [e.id for e in second.published]
    assert len(sent_ids) == len(set(sent_ids)) == 4


@pytest.mark.anyio
async def test_the_loop_waits_only_when_there_is_nothing_more_to_send() -> None:
    rounds = iter([2, 2, 1, 0])  # a full batch -> go again at once
    waits: list[float] = []

    async def fake_relay_once(*args: Any, **kwargs: Any) -> int:
        try:
            return next(rounds)
        except StopIteration:
            raise asyncio.CancelledError from None  # end the endless loop

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    with pytest.raises(asyncio.CancelledError):
        await run_relay(
            None,
            None,
            batch_size=2,
            poll_seconds=1.0,
            sleep=sleep,
            once=fake_relay_once,  # type: ignore[arg-type]
        )

    assert waits == [1.0, 1.0]  # after the round of 1 and the round of 0


@pytest.mark.anyio
async def test_the_loop_survives_a_failed_round(caplog: pytest.LogCaptureFixture) -> None:
    calls = 0

    async def flaky(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("RabbitMQ is restarting")
        raise asyncio.CancelledError

    async def sleep(seconds: float) -> None:
        return None

    with pytest.raises(asyncio.CancelledError):
        await run_relay(None, None, batch_size=2, poll_seconds=1.0, sleep=sleep, once=flaky)  # type: ignore[arg-type]

    assert calls == 2
    assert "Outbox relay round failed" in caplog.text


def test_the_event_body_is_plain_json() -> None:
    job = PreviewRequested(url_id=7, original_url="https://www.python.org/", request_id="r-1")

    assert json.loads(job.model_dump_json()) == {
        "url_id": 7,
        "original_url": "https://www.python.org/",
        "request_id": "r-1",
    }
