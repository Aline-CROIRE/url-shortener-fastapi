"""SQL for the analytics read model: apply one click event, and read the result."""

import uuid
from datetime import UTC, date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.messaging.events import ClickRecorded
from app.models import ProcessedEvent, UrlClickTotal, UrlDailyClicks

ANALYTICS_CONSUMER = "analytics-read-model"


async def apply_click(session: AsyncSession, event_id: uuid.UUID, click: ClickRecorded) -> bool:
    """Count one click in the read model, at most once per event. False = duplicate.

    Three statements in the caller's transaction:
    1. INSERT the event id into processed_events ... ON CONFLICT DO NOTHING
       -> nothing inserted = we saw this event before: stop (idempotent consumer)
    2. UPSERT url_click_totals: total + 1, last click = the later of the two
    3. UPSERT url_daily_clicks for the click's UTC day: clicks + 1
    Every count is done by Postgres (+ 1 under the row lock): two consumers can't
    lose an update.
    """
    seen = await session.scalar(
        insert(ProcessedEvent)
        .values(consumer=ANALYTICS_CONSUMER, event_id=event_id)
        .on_conflict_do_nothing()
        .returning(ProcessedEvent.event_id)
    )
    if seen is None:
        return False
    totals = insert(UrlClickTotal).values(
        url_id=click.url_id, total_clicks=1, last_clicked_at=click.clicked_at
    )
    await session.execute(
        totals.on_conflict_do_update(
            index_elements=[UrlClickTotal.url_id],
            set_={
                "total_clicks": UrlClickTotal.total_clicks + 1,
                # events may arrive out of order: keep the LATEST click
                "last_clicked_at": func.greatest(
                    UrlClickTotal.last_clicked_at, totals.excluded.last_clicked_at
                ),
            },
        )
    )
    day = click.clicked_at.astimezone(UTC).date()
    daily = insert(UrlDailyClicks).values(url_id=click.url_id, day=day, clicks=1)
    await session.execute(
        daily.on_conflict_do_update(
            index_elements=[UrlDailyClicks.url_id, UrlDailyClicks.day],
            set_={"clicks": UrlDailyClicks.clicks + 1},
        )
    )
    return True


async def read_totals(session: AsyncSession, url_id: int) -> UrlClickTotal | None:
    """Return the URL's totals row (None = no click counted yet)."""
    return await session.get(UrlClickTotal, url_id)


async def read_days(session: AsyncSession, url_id: int, since: date) -> list[UrlDailyClicks]:
    """Return the URL's day rows from `since` on, oldest first (primary-key range scan)."""
    statement = (
        select(UrlDailyClicks)
        .where(UrlDailyClicks.url_id == url_id, UrlDailyClicks.day >= since)
        .order_by(UrlDailyClicks.day)
    )
    return list(await session.scalars(statement))
