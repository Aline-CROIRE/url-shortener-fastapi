"""The preview worker: takes "preview.requested" messages from RabbitMQ, one at a time.

Run it as its own process:  python -m app.messaging.preview_worker

For each message it asks the Preview Service (with the same retries, circuit breakers
and Consul discovery as the API) and stores the result, then decides:

    DONE  -> ack            the preview was saved (ok, or failed because of the website)
    RETRY -> copy to the retry queue (x-attempt + 1), then ack
                            the Preview Service is down or its breaker is open
    DEAD  -> reject         broken message, or still failing after the last attempt:
                            RabbitMQ moves it to the dead-letter queue

It belongs to the shortener (it writes the shortener's own urls table), like the
Celery worker: a separate PROCESS, not a separate service. See docs/adr/0009.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any, Protocol

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.preview_client import Fault, PreviewClient, PreviewOutcome
from app.core.logging import request_id_var
from app.messaging.events import PreviewRequested
from app.messaging.rabbit import ATTEMPT_HEADER, Topology
from app.models.url import PreviewStatus
from app.repositories.url import URLRepository

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AsyncSession]


class Decision(StrEnum):
    """What to do with the message after handling it."""

    DONE = "done"
    RETRY = "retry"
    DEAD = "dead"


class JobHandler(Protocol):
    """Anything that turns a message body into a decision."""

    async def handle(self, raw: bytes, attempt: int) -> Decision:
        """Handle one message; attempt counts from 1."""
        ...


def service_unavailable(outcome: PreviewOutcome) -> bool:
    """Tell whether the SERVICE could not answer (down, or its circuit breaker is open).

    The website failing (502/504) or a decision (422) are final answers: we store
    "failed" and move on. Only a service problem is worth waiting for.
    """
    return outcome.status is PreviewStatus.SKIPPED or outcome.fault is Fault.SERVICE


class PreviewJobHandler:
    """Fetch the preview for one message and save it."""

    def __init__(
        self, session_factory: SessionFactory, previews: PreviewClient, max_attempts: int
    ) -> None:
        """Keep the database sessions, the Preview Service client and the attempt limit."""
        self._session_factory = session_factory
        self._previews = previews
        self._max_attempts = max_attempts

    async def handle(self, raw: bytes, attempt: int) -> Decision:
        """Handle one message body (see the module docstring for the decisions)."""
        try:
            job = PreviewRequested.model_validate_json(raw)
        except ValidationError:
            logger.error("Broken preview message, sent to the dead-letter queue")
            return Decision.DEAD  # a "poison" message would fail forever
        last_try = attempt >= self._max_attempts
        # The request id of the user's POST: in our logs AND sent to the Preview Service
        token = request_id_var.set(job.request_id)
        try:
            outcome = await self._previews.fetch(job.original_url)
            unavailable = service_unavailable(outcome)
            if unavailable and not last_try:
                logger.warning(
                    "Preview of URL %s: service unavailable (try %d)", job.url_id, attempt
                )
                return Decision.RETRY
            # Last try and still no service: the user gets an answer ("failed"), and the
            # message is kept in the dead-letter queue to be replayed later
            await self._save(job.url_id, PreviewOutcome.failed() if unavailable else outcome)
            return Decision.DEAD if unavailable else Decision.DONE
        except SQLAlchemyError:
            logger.exception("Preview of URL %s not saved (database)", job.url_id)
            return Decision.DEAD if last_try else Decision.RETRY
        finally:
            request_id_var.reset(token)

    async def _save(self, url_id: int, outcome: PreviewOutcome) -> None:
        """Store the outcome, only if the URL is still "pending" (duplicates do nothing)."""
        statement = URLRepository.save_preview_statement(
            url_id,
            status=outcome.status,
            title=outcome.title,
            description=outcome.description,
            favicon=outcome.favicon,
            fetched_at=outcome.fetched_at,
            only_if_pending=True,
        )
        async with self._session_factory() as session, session.begin():
            await session.execute(statement)
        logger.info("Preview of URL %s: %s", url_id, outcome.status)


RetrySender = Callable[[Any, int], Awaitable[None]]


def attempt_of(message: AbstractIncomingMessage) -> int:
    """Read the attempt number from the x-attempt header; a first delivery has none (= 1)."""
    value = (message.headers or {}).get(ATTEMPT_HEADER, 1)
    return value if isinstance(value, int) and value >= 1 else 1


async def process_message(
    message: AbstractIncomingMessage, handler: JobHandler, send_retry: RetrySender
) -> None:
    """Handle one delivery and then ack, retry or reject it. Never raises.

    RETRY: the copy goes to the retry queue FIRST, the original is acked AFTER. A crash
    in between gives a duplicate, never a lost message.
    """
    attempt = attempt_of(message)
    try:
        decision = await handler.handle(message.body, attempt)
    except Exception:  # a bug must not kill the worker: treat it as temporary
        logger.exception("Unexpected error handling message %s", message.message_id)
        decision = Decision.RETRY
    if decision is Decision.RETRY:
        await send_retry(message, attempt + 1)
        await message.ack()
    elif decision is Decision.DEAD:
        await message.reject(requeue=False)  # -> dead-letter exchange -> dead queue
    else:
        await message.ack()


def retry_sender(channel: AbstractChannel, names: Topology) -> RetrySender:
    """Return a function that puts a copy of a message in the retry queue."""

    async def send(message: AbstractIncomingMessage, attempt: int) -> None:
        copy = aio_pika.Message(
            body=message.body,
            headers={**(message.headers or {}), ATTEMPT_HEADER: attempt},
            content_type=message.content_type,
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=message.message_id,
            type=message.type,
        )
        # The default exchange routes by queue name, straight to the waiting room
        await channel.default_exchange.publish(copy, routing_key=names.retry_queue)

    return send


async def main() -> None:  # pragma: no cover - the process entry point, run in Docker
    """Connect everything, then handle messages until stopped."""
    import httpx
    from redis.asyncio import Redis

    from app.clients.factory import build_preview_client, build_preview_http
    from app.core.config import get_settings
    from app.core.logging import setup_logging
    from app.db.database import create_engine, create_session_factory
    from app.messaging.rabbit import declare_topology

    settings = get_settings()
    setup_logging(settings.debug, settings.log_format)
    prefetch = settings.preview_worker_prefetch
    engine = create_engine(settings.database_url, settings.db_echo, 2, prefetch, 10)
    redis = (
        Redis.from_url(settings.redis_url, decode_responses=True) if settings.redis_url else None
    )
    preview_http: httpx.AsyncClient = build_preview_http(
        settings, settings.preview_worker_timeout_seconds
    )
    previews = build_preview_client(
        settings, preview_http, redis, timeout_seconds=settings.preview_worker_timeout_seconds
    )
    handler = PreviewJobHandler(
        create_session_factory(engine), previews, settings.preview_job_max_attempts
    )
    connection = await aio_pika.connect_robust(settings.rabbitmq_url.get_secret_value())
    async with connection, preview_http:
        channel = await connection.channel()
        # At most `prefetch` unacknowledged messages at once: back-pressure
        await channel.set_qos(prefetch_count=prefetch)
        names = Topology()
        await declare_topology(channel, names, settings.preview_job_retry_seconds)
        queue = await channel.get_queue(names.queue)
        send_retry = retry_sender(channel, names)
        logger.info("Preview worker started")
        await queue.consume(lambda message: process_message(message, handler, send_retry))
        await asyncio.Future()  # run until the process is stopped


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())
