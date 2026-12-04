"""The preview worker (Module 9, Phase 9b): one "preview.requested" message at a time.

Decisions:
- DONE  : the preview was saved (ok, or failed because of the WEBSITE or a decision)
- RETRY : the Preview Service is down or its breaker is open -> try again later
- DEAD  : a broken message, or still failing after the last attempt -> dead-letter queue

At-least-once delivery means a message can arrive twice: only a URL whose
preview_status is still "pending" is updated, so a duplicate changes nothing.
"""

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.clients.preview_client import Fault, PreviewOutcome
from app.core.config import Settings
from app.core.logging import request_id_var
from app.messaging.events import PreviewRequested
from app.messaging.preview_worker import Decision, PreviewJobHandler, process_message
from app.messaging.rabbit import Topology
from app.models import URL, User
from app.models.url import PreviewStatus

pytestmark = pytest.mark.anyio

OK = PreviewOutcome(status=PreviewStatus.OK, title="Welcome to Python.org")


@pytest.fixture
async def connection(test_settings: Settings) -> AsyncIterator[AsyncConnection]:
    engine = create_async_engine(test_settings.test_database_url, poolclass=NullPool)
    async with engine.connect() as conn:
        transaction = await conn.begin()
        yield conn
        await transaction.rollback()
    await engine.dispose()


@pytest.fixture
def sessions(connection: AsyncConnection) -> Callable[[], AsyncSession]:
    # Like the worker's session factory, but inside the test's rolled-back transaction
    return lambda: AsyncSession(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )


@pytest.fixture
async def url_id(sessions: Callable[[], AsyncSession]) -> int:
    async with sessions() as session:
        user = User(email="worker@example.com", username="worker", hashed_password="!")
        url = URL(
            original_url="https://www.python.org/",
            short_code="wrk0001",
            owner=user,
            preview_status=PreviewStatus.PENDING,
        )
        session.add(url)
        await session.commit()
        return url.id


async def status_of(
    sessions: Callable[[], AsyncSession], url_id: int
) -> tuple[str | None, str | None]:
    async with sessions() as session:
        row = (
            await session.execute(select(URL.preview_status, URL.title).where(URL.id == url_id))
        ).one()
        return row.preview_status, row.title


class ScriptedPreviews:
    """A fake Preview Service client; remembers the request id it saw."""

    def __init__(self, *outcomes: PreviewOutcome) -> None:
        self.outcomes = list(outcomes)
        self.request_ids: list[str | None] = []

    async def fetch(self, url: str) -> PreviewOutcome:
        self.request_ids.append(request_id_var.get())
        return self.outcomes.pop(0)


def body(url_id: int, request_id: str | None = "req-w1") -> bytes:
    return (
        PreviewRequested(
            url_id=url_id, original_url="https://www.python.org/", request_id=request_id
        )
        .model_dump_json()
        .encode()
    )


def handler(sessions: Callable[[], AsyncSession], *outcomes: PreviewOutcome) -> PreviewJobHandler:
    return PreviewJobHandler(sessions, ScriptedPreviews(*outcomes), max_attempts=3)


# ------------------------------------------------------------------ decisions


async def test_a_good_preview_is_saved(sessions: Callable[[], AsyncSession], url_id: int) -> None:
    decision = await handler(sessions, OK).handle(body(url_id), attempt=1)

    assert decision is Decision.DONE
    assert await status_of(sessions, url_id) == ("ok", "Welcome to Python.org")


@pytest.mark.parametrize("outcome", [PreviewOutcome.failed(Fault.TARGET), PreviewOutcome.failed()])
async def test_a_website_failure_or_a_decision_is_final(
    sessions: Callable[[], AsyncSession], url_id: int, outcome: PreviewOutcome
) -> None:
    # The website is broken (502/504) or the URL is refused (422): retrying won't help
    decision = await handler(sessions, outcome).handle(body(url_id), attempt=1)

    assert decision is Decision.DONE
    assert await status_of(sessions, url_id) == ("failed", None)


@pytest.mark.parametrize(
    "outcome", [PreviewOutcome.failed(Fault.SERVICE), PreviewOutcome.skipped()]
)
async def test_a_service_problem_is_tried_again_later(
    sessions: Callable[[], AsyncSession], url_id: int, outcome: PreviewOutcome
) -> None:
    # The Preview Service is down, or its circuit breaker is open: wait and retry
    decision = await handler(sessions, outcome).handle(body(url_id), attempt=1)

    assert decision is Decision.RETRY
    assert await status_of(sessions, url_id) == ("pending", None)  # nothing saved yet


async def test_after_the_last_attempt_it_is_failed_and_dead_lettered(
    sessions: Callable[[], AsyncSession], url_id: int
) -> None:
    decision = await handler(sessions, PreviewOutcome.failed(Fault.SERVICE)).handle(
        body(url_id), attempt=3
    )

    assert decision is Decision.DEAD  # kept in the dead-letter queue, can be replayed
    assert await status_of(sessions, url_id) == ("failed", None)  # the user sees an answer


@pytest.mark.parametrize(
    "broken", [b"not json", b"{}", b'{"url_id": "x", "original_url": "y"}', b'{"url_id": -1}']
)
async def test_a_broken_message_goes_straight_to_the_dead_letter_queue(
    sessions: Callable[[], AsyncSession], broken: bytes
) -> None:
    # A "poison" message would fail forever: never retry it
    assert await handler(sessions).handle(broken, attempt=1) is Decision.DEAD


async def test_a_duplicate_message_changes_nothing(
    sessions: Callable[[], AsyncSession], url_id: int
) -> None:
    await handler(sessions, OK).handle(body(url_id), attempt=1)
    # The same message again (at-least-once), and this time the page answers badly
    decision = await handler(sessions, PreviewOutcome.failed(Fault.TARGET)).handle(
        body(url_id), attempt=1
    )

    assert decision is Decision.DONE
    assert await status_of(sessions, url_id) == ("ok", "Welcome to Python.org")  # untouched


async def test_a_message_for_a_deleted_url_is_simply_done(
    sessions: Callable[[], AsyncSession],
) -> None:
    assert await handler(sessions, OK).handle(body(999_999_999), attempt=1) is Decision.DONE


async def test_the_request_id_of_the_original_request_is_used(
    sessions: Callable[[], AsyncSession], url_id: int
) -> None:
    previews = ScriptedPreviews(OK)
    worker = PreviewJobHandler(sessions, previews, max_attempts=3)

    await worker.handle(body(url_id, request_id="req-trace-9b"), attempt=1)

    # The same id as the user's POST: one trace from the API, through RabbitMQ,
    # to the Preview Service
    assert previews.request_ids == ["req-trace-9b"]
    assert request_id_var.get() is None  # and it does not leak into the next message


async def test_a_database_problem_is_tried_again(
    sessions: Callable[[], AsyncSession], url_id: int
) -> None:
    def broken_sessions() -> AsyncSession:
        raise OperationalError("SELECT 1", {}, Exception("database restarting"))

    worker = PreviewJobHandler(broken_sessions, ScriptedPreviews(OK, OK), max_attempts=3)

    assert await worker.handle(body(url_id), attempt=1) is Decision.RETRY
    assert await worker.handle(body(url_id), attempt=3) is Decision.DEAD


# ------------------------------------------------------------------ what happens to the message


class FakeMessage:
    """Just enough of aio_pika's IncomingMessage."""

    def __init__(self, raw: bytes, headers: dict[str, Any] | None = None) -> None:
        self.body = raw
        self.headers = headers or {}
        self.message_id = "evt-1"
        self.type = "preview.requested"
        self.correlation_id = None
        self.acked = False
        self.rejected: bool | None = None

    async def ack(self) -> None:
        self.acked = True

    async def reject(self, requeue: bool = False) -> None:
        self.rejected = requeue


class FixedHandler:
    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.seen: list[int] = []

    async def handle(self, raw: bytes, attempt: int) -> Decision:
        self.seen.append(attempt)
        return self.decision


class RecordingRetries:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, dict[str, Any]]] = []

    async def __call__(self, message: Any, attempt: int) -> None:
        self.sent.append((message.body, {"x-attempt": attempt}))


async def test_done_is_acknowledged() -> None:
    message = FakeMessage(b"{}")

    await process_message(message, FixedHandler(Decision.DONE), RecordingRetries())

    assert message.acked
    assert message.rejected is None


async def test_retry_sends_a_copy_with_the_next_attempt_number_then_acknowledges() -> None:
    message = FakeMessage(b"{}", headers={"x-attempt": 2})
    retries = RecordingRetries()
    work = FixedHandler(Decision.RETRY)

    await process_message(message, work, retries)

    assert work.seen == [2]
    assert retries.sent == [(b"{}", {"x-attempt": 3})]
    assert message.acked  # the copy is safely queued first, THEN the original goes


async def test_dead_is_rejected_without_requeue_so_rabbitmq_dead_letters_it() -> None:
    message = FakeMessage(b"{}")

    await process_message(message, FixedHandler(Decision.DEAD), RecordingRetries())

    assert message.rejected is False
    assert not message.acked


async def test_a_first_delivery_counts_as_attempt_one() -> None:
    work = FixedHandler(Decision.DONE)

    await process_message(
        FakeMessage(b"{}", headers={"x-attempt": "garbage"}), work, RecordingRetries()
    )
    await process_message(FakeMessage(b"{}"), work, RecordingRetries())

    assert work.seen == [1, 1]


async def test_an_unexpected_error_never_kills_the_worker() -> None:
    class Exploding:
        async def handle(self, raw: bytes, attempt: int) -> Decision:
            raise RuntimeError("bug")

    message = FakeMessage(b"{}")
    retries = RecordingRetries()

    await process_message(message, Exploding(), retries)

    assert retries.sent  # treated like a temporary problem
    assert message.acked


def test_test_topologies_never_touch_the_real_queues() -> None:
    real, test = Topology(), Topology(prefix="test-abc.")

    assert real.queue == "preview.requests"
    assert test.queue == "test-abc.preview.requests"
    assert {test.exchange, test.dead_exchange, test.retry_queue, test.dead_queue}.isdisjoint(
        {real.exchange, real.dead_exchange, real.retry_queue, real.dead_queue}
    )
