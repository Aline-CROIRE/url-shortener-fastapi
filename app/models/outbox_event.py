"""The OutboxEvent model: events waiting to be published to RabbitMQ (the transactional outbox).

The problem: "save the URL, then publish a message" are two systems. If the app
crashes between them, or RabbitMQ is down, the URL exists but nobody ever hears
about it. Writing to both "at the same time" is impossible without a distributed
transaction.

The outbox: the event is written to THIS table in the SAME database transaction as
the URL. Both are saved, or neither. A separate relay then reads this table and
publishes each event to RabbitMQ, deleting it once RabbitMQ confirmed it.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Identity, String, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OutboxEvent(Base):
    """The outbox_events table: one row per event not yet published."""

    __tablename__ = "outbox_events"

    # BIGINT, always increasing: the relay publishes oldest first (ORDER BY id)
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # The event's own id, sent as the message_id: lets a consumer spot duplicates
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, default=uuid.uuid4, unique=True)
    # e.g. "preview.requested"; also the RabbitMQ routing key
    event_type: Mapped[str] = mapped_column(String(100))
    # The message body (JSON)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self) -> str:
        """Return a short text form for logs and debugging."""
        return f"<OutboxEvent id={self.id} type={self.event_type}>"
