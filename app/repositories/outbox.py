"""Write and claim outbox events (SQL only)."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Delete, Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import OutboxEvent


class OutboxRepository:
    """Outbox events of the current session's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        """Keep the session: an event is added in the SAME transaction as its change."""
        self._session = session

    async def add(self, event_type: str, payload: dict[str, Any]) -> None:
        """Add an event (flushed, not committed: it commits with the caller's change)."""
        self._session.add(OutboxEvent(event_type=event_type, payload=payload))
        await self._session.flush()

    @staticmethod
    def claim_statement(
        batch_size: int, event_types: Sequence[str] | None = None
    ) -> Select[tuple[OutboxEvent]]:
        """SELECT the oldest waiting events, locking them; skip rows others have locked.

        FOR UPDATE: these rows are ours until our transaction ends.
        SKIP LOCKED: rows another relay is publishing right now are skipped, not
        waited for, so two relays share the work and never send an event twice.
        event_types: only these (the RabbitMQ relay takes preview.*, the Kafka relay
        click.*); None = all.
        """
        statement = select(OutboxEvent)
        if event_types is not None:
            statement = statement.where(OutboxEvent.event_type.in_(event_types))
        return (
            statement.order_by(OutboxEvent.id).limit(batch_size).with_for_update(skip_locked=True)
        )

    @staticmethod
    def delete_statement(ids: Sequence[int]) -> Delete:
        """DELETE the events RabbitMQ has confirmed."""
        return delete(OutboxEvent).where(OutboxEvent.id.in_(ids))
