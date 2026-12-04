"""The analytics READ MODEL (CQRS, Module 9 Phase 10).

CQRS = Command Query Responsibility Segregation: the side that WRITES (urls, clicks)
and the side that READS (these tables) are separate models. The read side is built
by the analytics consumer from click.recorded events, in exactly the shape the
dashboard asks for, so a read is a primary-key lookup instead of COUNT(*) over
millions of click rows.

It is EVENTUALLY consistent: a click shows up here a moment after it happened.
It can be thrown away and rebuilt from the events at any time.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UrlClickTotal(Base):
    """One row per URL: its total clicks and the last one."""

    __tablename__ = "url_click_totals"

    url_id: Mapped[int] = mapped_column(ForeignKey("urls.id", ondelete="CASCADE"), primary_key=True)
    total_clicks: Mapped[int] = mapped_column(BigInteger, default=0)
    last_clicked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UrlDailyClicks(Base):
    """One row per URL and UTC day: that day's clicks."""

    __tablename__ = "url_daily_clicks"

    url_id: Mapped[int] = mapped_column(ForeignKey("urls.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    clicks: Mapped[int] = mapped_column(BigInteger, default=0)


class ProcessedEvent(Base):
    """Events a consumer already applied: the "inbox" that makes it idempotent.

    Kafka delivers AT LEAST once. Before applying an event, the consumer inserts its
    id here, in the same transaction: if it is already there, the event is a
    duplicate and is skipped, so a click is never counted twice.
    """

    __tablename__ = "processed_events"

    consumer: Mapped[str] = mapped_column(String(100), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
