"""The analytics service: click statistics for one short URL."""

from datetime import datetime, time, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenError, UrlNotFoundError
from app.repositories import ClickRepository, URLRepository
from app.repositories.analytics_read_model import read_days, read_totals
from app.repositories.url import utc_now
from app.schemas.analytics import (
    CityCount,
    CountryCount,
    DailyCount,
    ReferrerCount,
    URLAnalytics,
    URLDailyClicks,
)


def window_start(now: datetime, days: int) -> datetime:
    """Return midnight (UTC) at the start of the window.

    days=1 -> today, days=7 -> 6 days ago.
    """
    today_midnight = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    return today_midnight - timedelta(days=days - 1)


class AnalyticsService:
    """Builds the analytics report of one URL.

    Postgres does every count (see ClickRepository). This class only checks the
    owner and turns the few result rows into schemas: it never counts in Python.
    Read only, so no transaction is opened.
    """

    def __init__(
        self, urls: URLRepository, clicks: ClickRepository, session: AsyncSession | None = None
    ) -> None:
        """Keep the repositories the service reads from (session: the read model's)."""
        self._urls = urls
        self._clicks = clicks
        self._session = session

    async def _owned_url_id(self, short_code: str, actor_id: int, is_admin: bool) -> int:
        """Return the URL's id if the caller may see it.

        Raises:
            UrlNotFoundError: If the URL does not exist or is deleted.
            ForbiddenError: If it is someone else's and the caller is not an Admin.
        """
        found = await self._urls.id_and_owner_id(short_code)
        if found is None:  # unknown or deleted
            raise UrlNotFoundError(short_code)
        url_id, owner_id = found
        if owner_id != actor_id and not is_admin:
            raise ForbiddenError()
        return url_id

    async def daily_from_read_model(
        self,
        short_code: str,
        actor_id: int,
        days: int,
        now: datetime | None = None,
        *,
        is_admin: bool = False,
    ) -> URLDailyClicks:
        """Return clicks per day from the CQRS read model (two primary-key lookups).

        Same access rules as for_url. No COUNT over the clicks table: the analytics
        consumer has already counted.
        """
        if self._session is None:  # pragma: no cover - always given by the dependency
            raise RuntimeError("AnalyticsService needs a session for the read model")
        url_id = await self._owned_url_id(short_code, actor_id, is_admin)
        since = window_start(now or utc_now(), days).date()
        totals = await read_totals(self._session, url_id)
        rows = await read_days(self._session, url_id, since)
        return URLDailyClicks(
            short_code=short_code,
            total_clicks=totals.total_clicks if totals else 0,
            last_clicked_at=totals.last_clicked_at if totals else None,
            days=[DailyCount.model_validate(row) for row in rows],
        )

    async def for_url(
        self,
        short_code: str,
        actor_id: int,
        days: int,
        now: datetime | None = None,
        *,
        is_admin: bool = False,
    ) -> URLAnalytics:
        """Build the analytics report of one URL, for its owner or an Admin.

        The tier (Premium or Admin) is checked before this, by the route's
        dependency; this method checks the OWNER.

        Args:
            short_code: The short code of the URL.
            actor_id: The id of the user asking.
            days: How many days the clicks_per_day list covers (today included).
            now: The current time; tests pass a fixed value.
            is_admin: True lets the caller see any URL's analytics.

        Raises:
            UrlNotFoundError: If the URL does not exist or is deleted.
            ForbiddenError: If it is someone else's and the caller is not an Admin.
        """
        url_id = await self._owned_url_id(short_code, actor_id, is_admin)
        now = now or utc_now()
        clicks = self._clicks
        summary = await clicks.fetch_one_row(ClickRepository.summary(url_id))
        countries = await clicks.fetch_rows(ClickRepository.per_country(url_id))
        cities = await clicks.fetch_rows(ClickRepository.per_city(url_id))
        per_day = await clicks.fetch_rows(ClickRepository.per_day(url_id, window_start(now, days)))
        referrers = await clicks.fetch_rows(ClickRepository.top_referrers(url_id))

        # from_attributes: each labelled row (row.country, row.clicks) -> schema
        return URLAnalytics(
            short_code=short_code,
            days=days,
            total_clicks=summary.total_clicks,
            unique_visitors=summary.unique_visitors,
            first_click_at=summary.first_click_at,
            last_click_at=summary.last_click_at,
            clicks_per_country=[CountryCount.model_validate(row) for row in countries],
            clicks_per_city=[CityCount.model_validate(row) for row in cities],
            clicks_per_day=[DailyCount.model_validate(row) for row in per_day],
            top_referrers=[ReferrerCount.model_validate(row) for row in referrers],
        )
