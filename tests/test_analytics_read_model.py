"""Click events -> Kafka -> the analytics READ MODEL (CQRS, Module 9 Phase 10).

- Write side: saving a click also writes a click.recorded event to the outbox (same
  transaction) when ANALYTICS_EVENTS is on.
- The Kafka relay publishes only click events; the RabbitMQ relay only preview events.
- Read side: the consumer counts each event ONCE (processed_events), per URL and day.
- GET /api/v1/analytics/{code}/daily/ reads the read model only.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.messaging.analytics_consumer import (
    ClickProjection,
    Outcome,
    consume,
    handle_record,
    header,
)
from app.messaging.events import CLICK_RECORDED, KAFKA_EVENTS, RABBITMQ_EVENTS, ClickRecorded
from app.messaging.kafka import EVENT_ID_HEADER
from app.models import URL, OutboxEvent, UrlClickTotal, UrlDailyClicks, User, UserTier
from app.repositories.analytics_read_model import apply_click
from app.repositories.outbox import OutboxRepository
from app.services.clicks import ClickEvent, click_statements

NOW = datetime(2026, 12, 4, 15, 30, tzinfo=UTC)


async def a_url(session: AsyncSession, code: str = "rm00001") -> int:
    user = User(email=f"{code}@example.com", username=code, hashed_password="!")
    url = URL(original_url="https://www.python.org/", short_code=code, owner=user)
    session.add(url)
    await session.flush()
    return url.id


def sessions_on(db_session: AsyncSession) -> Callable[[], AsyncSession]:
    # The projection opens its own transaction: new sessions on the test's connection
    return lambda: AsyncSession(
        bind=db_session.bind, join_transaction_mode="create_savepoint", expire_on_commit=False
    )


def click(url_id: int, at: datetime = NOW, country: str | None = "RW") -> ClickRecorded:
    return ClickRecorded(url_id=url_id, clicked_at=at, country=country)


# ------------------------------------------------------------------ the write side


def test_a_saved_click_can_also_write_an_outbox_event() -> None:
    event = ClickEvent(url_id=5, clicked_at=NOW)

    without = click_statements(event, "RW", "Kigali")
    with_event = click_statements(event, "RW", "Kigali", publish_event=True)

    assert len(without) == 2  # off: exactly as before Phase 10
    assert len(with_event) == 3
    params = with_event[2].compile().params
    assert params["event_type"] == CLICK_RECORDED
    assert params["payload"] == {"url_id": 5, "clicked_at": "2026-12-04T15:30:00Z", "country": "RW"}


def test_the_click_event_carries_no_personal_data() -> None:
    event = ClickEvent(url_id=5, ip_address="203.0.113.9", user_agent="Firefox", clicked_at=NOW)

    payload = click_statements(event, publish_event=True)[2].compile().params["payload"]

    assert "ip_address" not in payload and "user_agent" not in payload


def test_each_relay_takes_only_its_own_events() -> None:
    assert set(RABBITMQ_EVENTS).isdisjoint(KAFKA_EVENTS)
    sql = str(
        OutboxRepository.claim_statement(10, KAFKA_EVENTS).compile(dialect=postgresql.dialect())
    )
    assert "event_type IN" in sql
    assert "SKIP LOCKED" in sql


def test_click_events_need_kafka() -> None:
    with pytest.raises(ValidationError, match="KAFKA_BOOTSTRAP_SERVERS"):
        Settings(_env_file=None, jwt_secret_key="x" * 32, analytics_events=True)


# ------------------------------------------------------------------ the projection


@pytest.mark.anyio
async def test_a_click_is_counted_in_the_totals_and_its_day(db_session: AsyncSession) -> None:
    url_id = await a_url(db_session)

    assert await apply_click(db_session, uuid.uuid4(), click(url_id))
    assert await apply_click(db_session, uuid.uuid4(), click(url_id, NOW + timedelta(hours=1)))
    assert await apply_click(db_session, uuid.uuid4(), click(url_id, NOW + timedelta(days=1)))

    totals = await db_session.get(UrlClickTotal, url_id)
    assert totals is not None
    assert totals.total_clicks == 3
    assert totals.last_clicked_at == NOW + timedelta(days=1)
    days = (await db_session.scalars(select(UrlDailyClicks).order_by(UrlDailyClicks.day))).all()
    assert [(d.day.isoformat(), d.clicks) for d in days] == [("2026-12-04", 2), ("2026-12-05", 1)]


@pytest.mark.anyio
async def test_the_same_event_twice_counts_once(db_session: AsyncSession) -> None:
    # Kafka delivers AT LEAST once: the processed_events inbox makes it count once
    url_id = await a_url(db_session)
    event_id = uuid.uuid4()

    assert await apply_click(db_session, event_id, click(url_id)) is True
    assert await apply_click(db_session, event_id, click(url_id)) is False

    totals = await db_session.get(UrlClickTotal, url_id)
    assert totals is not None and totals.total_clicks == 1


@pytest.mark.anyio
async def test_an_older_event_arriving_late_keeps_the_latest_click(
    db_session: AsyncSession,
) -> None:
    url_id = await a_url(db_session)

    await apply_click(db_session, uuid.uuid4(), click(url_id, NOW))
    await apply_click(db_session, uuid.uuid4(), click(url_id, NOW - timedelta(hours=5)))

    totals = await db_session.get(UrlClickTotal, url_id)
    assert totals is not None and totals.last_clicked_at == NOW


@pytest.mark.anyio
async def test_a_day_is_a_utc_day(db_session: AsyncSession) -> None:
    # 00:30 on the 5th in Kigali (UTC+2) is still 22:30 on the 4th in UTC
    url_id = await a_url(db_session)
    kigali = datetime(2026, 12, 5, 0, 30, tzinfo=timezone(timedelta(hours=2)))

    await apply_click(db_session, uuid.uuid4(), click(url_id, kigali))
    day = await db_session.scalar(select(UrlDailyClicks.day).where(UrlDailyClicks.url_id == url_id))

    assert day is not None and day.isoformat() == "2026-12-04"


# ------------------------------------------------------------------ the consumer


def headers(event_id: uuid.UUID | str | None) -> list[tuple[str, bytes]]:
    return [] if event_id is None else [(EVENT_ID_HEADER, str(event_id).encode())]


class FakeRecord:
    def __init__(self, value: bytes | None, event_id: uuid.UUID | str | None) -> None:
        self.topic = "url.clicks"
        self.key = b"1"
        self.value = value
        self.headers = headers(event_id)


@pytest.mark.anyio
async def test_the_projection_applies_then_spots_the_duplicate(
    db_session: AsyncSession,
) -> None:
    url_id = await a_url(db_session)
    projection = ClickProjection(sessions_on(db_session))
    body = click(url_id).model_dump_json().encode()
    event_id = uuid.uuid4()

    assert await projection.handle(body, headers(event_id)) is Outcome.APPLIED
    assert await projection.handle(body, headers(event_id)) is Outcome.DUPLICATE


@pytest.mark.parametrize(
    ("value", "event_id"),
    [
        (b"not json", uuid.uuid4()),
        (b'{"url_id": 1}', uuid.uuid4()),  # no clicked_at
        (b'{"url_id": 1, "clicked_at": "2026-12-04T10:00:00"}', uuid.uuid4()),  # no time zone
        (b'{"url_id": 1, "clicked_at": "2026-12-04T10:00:00Z"}', None),  # no event id
        (b'{"url_id": 1, "clicked_at": "2026-12-04T10:00:00Z"}', "not-a-uuid"),
        (None, uuid.uuid4()),  # a tombstone (no value)
    ],
)
@pytest.mark.anyio
async def test_a_broken_event_is_dead(value: bytes | None, event_id: Any) -> None:
    projection = ClickProjection(lambda: pytest.fail("must not touch the database"))  # type: ignore[arg-type,return-value]

    assert await projection.handle(value, headers(event_id)) is Outcome.DEAD


@pytest.mark.anyio
async def test_a_click_for_a_url_that_is_gone_is_skipped(db_session: AsyncSession) -> None:
    projection = ClickProjection(sessions_on(db_session))
    body = click(999_999_999).model_dump_json().encode()

    assert await projection.handle(body, headers(uuid.uuid4())) is Outcome.SKIPPED


@pytest.mark.anyio
async def test_a_database_problem_means_retry() -> None:
    def broken() -> AsyncSession:
        raise OperationalError("SELECT 1", {}, Exception("restarting"))

    body = click(1).model_dump_json().encode()

    assert await ClickProjection(broken).handle(body, headers(uuid.uuid4())) is Outcome.RETRY


class Scripted:
    def __init__(self, *outcomes: Outcome) -> None:
        self.outcomes = list(outcomes)

    async def handle(self, value: bytes | None, hdrs: Any) -> Outcome:
        return self.outcomes.pop(0)


@pytest.mark.anyio
async def test_retry_keeps_trying_the_same_event_until_it_works() -> None:
    waits: list[float] = []
    dead: list[Any] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    async def to_dead(record: Any) -> None:
        dead.append(record)

    outcome = await handle_record(
        FakeRecord(b"{}", uuid.uuid4()),
        Scripted(Outcome.RETRY, Outcome.RETRY, Outcome.APPLIED),
        to_dead,
        sleep=sleep,
        retry_seconds=5,
    )

    assert outcome is Outcome.APPLIED
    assert waits == [5, 5]  # the database came back; the event was not skipped
    assert dead == []


@pytest.mark.anyio
async def test_a_dead_event_goes_to_the_dead_letter_topic() -> None:
    dead: list[Any] = []

    async def to_dead(record: Any) -> None:
        dead.append(record)

    record = FakeRecord(b"broken", uuid.uuid4())
    assert await handle_record(record, Scripted(Outcome.DEAD), to_dead) is Outcome.DEAD
    assert dead == [record]


@pytest.mark.anyio
async def test_the_offset_is_committed_after_each_handled_event() -> None:
    class FakeConsumer:
        def __init__(self, records: list[Any]) -> None:
            self.records = records
            self.commits = 0
            self.handled_before_commit: list[int] = []

        def __aiter__(self) -> "FakeConsumer":
            return self

        async def __anext__(self) -> Any:
            if not self.records:
                raise StopAsyncIteration
            return self.records.pop(0)

        async def commit(self) -> None:
            self.commits += 1

    async def to_dead(record: Any) -> None:
        return None

    consumer = FakeConsumer([FakeRecord(b"{}", uuid.uuid4()) for _ in range(3)])
    await consume(consumer, Scripted(Outcome.APPLIED, Outcome.DUPLICATE, Outcome.SKIPPED), to_dead)

    assert consumer.commits == 3


def test_a_header_is_read_as_text() -> None:
    assert header([("a", b"1"), ("event-id", b"abc")], "event-id") == "abc"
    assert header([], "event-id") is None


# ------------------------------------------------------------------ the query side


def test_daily_clicks_come_from_the_read_model(
    db_client: TestClient, make_user: Callable[..., Any], run_db: Callable[..., Any]
) -> None:
    owner = make_user(UserTier.PREMIUM)
    created = db_client.post(
        "/api/v1/urls/", json={"original_url": "https://www.python.org/"}, headers=owner.headers
    ).json()
    today = datetime.now(UTC)

    async def project(session: AsyncSession) -> None:
        for at in (today, today, today - timedelta(days=2)):
            await apply_click(session, uuid.uuid4(), click(created["id"], at))

    run_db(project)
    response = db_client.get(
        f"/api/v1/analytics/{created['short_code']}/daily/?days=7", headers=owner.headers
    )

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "read_model"
    assert body["total_clicks"] == 3
    assert [d["clicks"] for d in body["days"]] == [1, 2]  # oldest first; empty days left out


def test_before_any_event_the_read_model_shows_zero(
    db_client: TestClient, make_user: Callable[..., Any]
) -> None:
    # Eventual consistency: right after a click, the read model may not have it yet
    owner = make_user(UserTier.PREMIUM)
    code = db_client.post(
        "/api/v1/urls/", json={"original_url": "https://www.python.org/"}, headers=owner.headers
    ).json()["short_code"]

    body = db_client.get(f"/api/v1/analytics/{code}/daily", headers=owner.headers).json()

    assert (body["total_clicks"], body["last_clicked_at"], body["days"]) == (0, None, [])


def test_the_read_model_has_the_same_access_rules(
    db_client: TestClient, make_user: Callable[..., Any]
) -> None:
    owner, other, free = make_user(UserTier.PREMIUM), make_user(UserTier.PREMIUM), make_user()
    admin = make_user(UserTier.ADMIN)
    code = db_client.post(
        "/api/v1/urls/", json={"original_url": "https://www.python.org/"}, headers=owner.headers
    ).json()["short_code"]
    path = f"/api/v1/analytics/{code}/daily/"

    assert db_client.get(path).status_code == 401
    assert db_client.get(path, headers=free.headers).status_code == 403  # Premium only
    assert db_client.get(path, headers=other.headers).status_code == 403  # not theirs
    assert db_client.get(path, headers=admin.headers).status_code == 200
    assert (
        db_client.get("/api/v1/analytics/nope123/daily/", headers=owner.headers).status_code == 404
    )


# ------------------------------------------------------------------ the outbox row itself


@pytest.mark.anyio
async def test_the_click_event_row_is_a_normal_outbox_event(db_session: AsyncSession) -> None:
    url_id = await a_url(db_session)
    for statement in click_statements(
        ClickEvent(url_id=url_id, clicked_at=NOW), publish_event=True
    ):
        await db_session.execute(statement)

    event = await db_session.scalar(
        select(OutboxEvent).where(OutboxEvent.event_type == CLICK_RECORDED)
    )

    assert event is not None
    assert ClickRecorded.model_validate(event.payload).url_id == url_id
