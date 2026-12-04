"""Append and read URL events (SQL only; the meaning is in app/services/url_events.py)."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import Insert, func, insert, literal, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UrlEvent
from app.services.url_events import URL_ARCHIVED


def next_version(url_id: Any) -> Any:
    """Return SQL for "this URL's last version + 1" (1 for its first event)."""
    return (
        select(func.coalesce(func.max(UrlEvent.version), 0) + 1)
        .where(UrlEvent.url_id == url_id)
        .scalar_subquery()
    )


class UrlEventRepository:
    """URL events of the current session's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        """Keep the session: an event is written in the SAME transaction as its change."""
        self._session = session

    async def append(
        self, url_id: int, event_type: str, data: dict[str, Any], actor_id: int | None
    ) -> None:
        """Add the URL's next event.

        The version is computed by Postgres (max + 1). Changes to one URL hold its
        row lock, so they get 1, 2, 3...; the UNIQUE (url_id, version) constraint
        refuses a second event with the same number if two ever raced anyway.
        """
        await self._session.execute(
            insert(UrlEvent).values(
                url_id=url_id,
                version=next_version(url_id),
                event_type=event_type,
                data=data,
                actor_id=actor_id,
            )
        )

    async def for_url(self, url_id: int) -> list[UrlEvent]:
        """Return the URL's events, oldest first."""
        statement = select(UrlEvent).where(UrlEvent.url_id == url_id).order_by(UrlEvent.version)
        return list(await self._session.scalars(statement))

    async def for_urls(self, url_ids: Sequence[int]) -> dict[int, list[UrlEvent]]:
        """Return the events of MANY URLs in one query, grouped by URL, oldest first."""
        statement = (
            select(UrlEvent)
            .where(UrlEvent.url_id.in_(url_ids))
            .order_by(UrlEvent.url_id, UrlEvent.version)
        )
        grouped: dict[int, list[UrlEvent]] = {}
        for event in await self._session.scalars(statement):
            grouped.setdefault(event.url_id, []).append(event)
        return grouped

    async def add_first_events(self, rows: Sequence[dict[str, Any]]) -> None:
        """Insert version 1 of URLs that have no history yet, in ONE bulk INSERT."""
        if rows:
            await self._session.execute(insert(UrlEvent), [{**row, "version": 1} for row in rows])

    @staticmethod
    def archived_statement(url_ids: Sequence[int]) -> Insert:
        """One url.archived event per URL the nightly archive switched off (one INSERT)."""
        ids = select(func.unnest(array(list(url_ids))).label("url_id")).subquery()
        return insert(UrlEvent).from_select(
            ["url_id", "version", "event_type", "data"],
            select(
                ids.c.url_id,
                next_version(ids.c.url_id),
                literal(URL_ARCHIVED),
                literal({"is_active": False}, UrlEvent.data.type),
            ),
        )
