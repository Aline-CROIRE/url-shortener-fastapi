"""Database access for short URLs: list queries, lookups and click counting."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Select, Update, exists, func, literal, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, joinedload, selectinload

from app.models import URL, Tag
from app.models.url import PreviewStatus

MAX_LIMIT = 100
MAX_POPULAR_LIMIT = 100

# What URLRead needs, loaded together with the URLs (relationships are lazy="raise"):
#   owner: many-to-one  -> joinedload   (JOIN in the same query: adds columns, not rows)
#   tags:  many-to-many -> selectinload (ONE extra query "... WHERE url_id IN (...)";
#                          a JOIN would repeat each URL once per tag)
# = 2 queries for any number of URLs, never 1 + N.
WITH_OWNER_AND_TAGS = (joinedload(URL.owner), selectinload(URL.tags))

# Where the previous page ended: (created_at, id) of its last URL.
# Only the "newest" order has pages: created_at and id never change, so a bookmark
# stays correct. click_count changes on every visit, so a "most clicked" bookmark
# would skip or repeat URLs that moved while the client was paging.
CursorPosition = tuple[datetime, int]


def utc_now() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(UTC)


class URLSort(StrEnum):
    """The ways a URL list can be sorted."""

    NEWEST = "newest"  # created_at DESC, id DESC (has pages)
    MOST_CLICKED = "most_clicked"  # click_count DESC, id DESC (one "top N" page)


@dataclass(frozen=True)
class URLFilters:
    """Optional filters for the URL list. None = "not asked for" (no condition added)."""

    tag: str | None = None
    is_active: bool | None = None
    expired: bool | None = None
    search: str | None = None


def escape_like(text: str) -> str:
    r"""Make %, _ and \ in user input match literally inside LIKE / ILIKE."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def sort_column(sort: URLSort) -> InstrumentedAttribute[Any]:
    """Return the column a URL list is sorted by for this sort choice."""
    return URL.created_at if sort is URLSort.NEWEST else URL.click_count


class URLRepository:
    """All database access for short URLs.

    The *_urls() methods return a select() statement, not results, so callers
    can keep adding .where(), .order_by() or .limit() before running it once.
    Never commits (see F2.2).
    """

    def __init__(self, session: AsyncSession) -> None:
        """Keep the session used for every query."""
        self._session = session

    # ---------- composable statements (nothing is sent to the database yet) ----------

    @staticmethod
    def active_urls(now: datetime | None = None) -> Select[tuple[URL]]:
        """Return a statement for the live URLs.

        Live means: not deleted, switched on, and no expiry or expiry still in the future.
        """
        return select(URL).where(URL.is_live(now or utc_now()))

    @staticmethod
    def expired_urls(now: datetime | None = None) -> Select[tuple[URL]]:
        """Return a statement for URLs whose expiry is reached.

        "<=" (not "<"): a URL expiring exactly now is expired, so no URL falls
        between active_urls() and expired_urls().
        """
        return select(URL).where(URL.is_expired(now or utc_now()))

    @staticmethod
    def popular_urls(limit: int = 10) -> Select[tuple[URL]]:
        """Return a statement for the most clicked URLs first.

        The id breaks ties so the order is always the same.

        Raises:
            ValueError: If limit is not between 1 and MAX_POPULAR_LIMIT.
        """
        if not 1 <= limit <= MAX_POPULAR_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_POPULAR_LIMIT}")
        return select(URL).order_by(URL.click_count.desc(), URL.id).limit(limit)

    @staticmethod
    def list_owned(
        owner_id: int,
        filters: URLFilters,
        sort: URLSort = URLSort.NEWEST,
        after: CursorPosition | None = None,
        now: datetime | None = None,
    ) -> Select[tuple[URL]]:
        """One owner's (not deleted) URLs, filtered, sorted, starting after a bookmark.

        The caller adds .limit(): keyset pagination never uses OFFSET.

        Raises:
            ValueError: If a bookmark is given for a sort other than newest.
        """
        if after is not None and sort is not URLSort.NEWEST:
            raise ValueError("only the newest sort can start after a bookmark")
        now = now or utc_now()
        statement = select(URL).where(URL.owner_id == owner_id, URL.deleted_at.is_(None))

        # Each filter is added ONLY when the client asked for it
        if filters.tag is not None:
            # .any() = EXISTS (SELECT ... FROM url_tags JOIN tags ...): never duplicates
            # a URL, unlike a JOIN would
            statement = statement.where(URL.tags.any(func.lower(Tag.name) == filters.tag.lower()))
        if filters.is_active is not None:
            statement = statement.where(URL.is_active.is_(filters.is_active))
        if filters.expired is True:
            statement = statement.where(URL.is_expired(now))
        elif filters.expired is False:
            # Written out on purpose: NOT (expires_at <= now) is NULL, not true, when
            # expires_at is NULL, so "never expires" URLs would silently disappear
            statement = statement.where(or_(URL.expires_at.is_(None), URL.expires_at > now))
        if filters.search is not None:
            pattern = f"%{escape_like(filters.search)}%"
            statement = statement.where(
                or_(
                    URL.original_url.ilike(pattern, escape="\\"),
                    URL.title.ilike(pattern, escape="\\"),
                )
            )

        # Keyset: rows that come AFTER the bookmark in (created_at DESC, id DESC) order.
        # (a, b) < (x, y) compares a first, and b only when a is equal (the tie-breaker)
        if after is not None:
            after_created_at, after_id = after
            bookmark = tuple_(literal(after_created_at), literal(after_id))  # bind values
            statement = statement.where(tuple_(URL.created_at, URL.id) < bookmark)

        column = sort_column(sort)
        return statement.order_by(column.desc(), URL.id.desc()).options(*WITH_OWNER_AND_TAGS)

    # ---------- running statements ----------

    async def fetch_all(self, statement: Select[tuple[URL]]) -> list[URL]:
        """Run the statement and return every URL it finds."""
        return list(await self._session.scalars(statement))

    async def fetch_first(self, statement: Select[tuple[URL]]) -> URL | None:
        """Run the statement and return the first URL, or None."""
        return (await self._session.scalars(statement)).first()

    # ---------- single URLs ----------

    async def get(self, url_id: int) -> URL | None:
        """Return the URL with this id, or None."""
        return await self._session.get(URL, url_id)

    async def get_with_tags(self, url_id: int) -> URL | None:
        """Return the URL with this id (deleted ones too), with owner and tags loaded."""
        return await self._session.scalar(
            select(URL).where(URL.id == url_id).options(*WITH_OWNER_AND_TAGS)
        )

    async def get_by_short_code(self, short_code: str) -> URL | None:
        """Return the URL with this short code (deleted ones too), or None."""
        return await self._session.scalar(select(URL).where(URL.short_code == short_code))

    async def get_visible(self, short_code: str, *, for_update: bool = False) -> URL | None:
        """Return the NOT deleted URL with this code (anyone's), with owner and tags loaded.

        It does not filter by owner on purpose: the service must tell "no such URL"
        (404) apart from "not yours" (403). The service checks the owner.

        They are loaded now because async code cannot lazy-load them later.

        for_update=True adds SELECT ... FOR UPDATE OF urls: the URL row stays locked
        until the transaction ends, so a second update of the same URL waits here
        and then reads the FIRST update's result (fresh tags), instead of both
        working from the same old tags and mixing their tag lists.
        """
        statement = (
            select(URL)
            .where(URL.short_code == short_code, URL.deleted_at.is_(None))
            .options(*WITH_OWNER_AND_TAGS)
        )
        if for_update:
            # OF urls: lock only the URL row. The owner comes in through a LEFT JOIN,
            # and Postgres refuses FOR UPDATE on the nullable side of an outer join.
            statement = statement.with_for_update(of=URL)
        return await self._session.scalar(statement)

    async def owner_id_of(self, short_code: str) -> int | None:
        """Return the owner's id of the NOT deleted URL with this code, or None.

        Only one number, no lock: a URL never changes owner, so it is safe to read
        it before taking the locks (user row first, then the URL row).
        """
        return await self._session.scalar(
            select(URL.owner_id).where(URL.short_code == short_code, URL.deleted_at.is_(None))
        )

    async def id_and_owner_id(self, short_code: str) -> tuple[int, int] | None:
        """Return (id, owner_id) of the NOT deleted URL with this code, or None."""
        row = (
            await self._session.execute(
                select(URL.id, URL.owner_id).where(
                    URL.short_code == short_code, URL.deleted_at.is_(None)
                )
            )
        ).first()
        return (row.id, row.owner_id) if row else None

    async def count_live(self, owner_id: int, now: datetime | None = None) -> int:
        """Count the owner's LIVE URLs (switched on, not deleted, not expired), in SQL.

        SELECT count(*) ... uses the owner index; no URL is loaded into Python.
        """
        statement = select(func.count()).where(
            URL.owner_id == owner_id, URL.is_live(now or utc_now())
        )
        return await self._session.scalar(statement) or 0

    async def short_code_exists(self, short_code: str) -> bool:
        """Return True if any URL already uses this short code."""
        # SELECT EXISTS(...): Postgres stops at the first match, no row is loaded
        return bool(
            await self._session.scalar(select(exists().where(URL.short_code == short_code)))
        )

    async def add(self, url: URL) -> URL:
        """Add the URL and flush so its id is filled in (no commit)."""
        self._session.add(url)
        await self._session.flush()
        return url

    @staticmethod
    def archive_expired_statement(now: datetime) -> Update:
        """Switch off every live URL whose expiry is reached, in ONE bulk UPDATE.

        UPDATE urls SET is_active = false, updated_at = now()
        WHERE is_active AND deleted_at IS NULL AND expires_at <= :now
        RETURNING id, short_code

        - One statement for any number of rows (never one UPDATE per URL).
        - RETURNING gives ids (for their url.archived events) and short codes (to
          clear their cache) back in the same trip.
        - "Expired" is the same rule as the redirect's (URL.is_expired: <= now).
        - If an owner is changing a row at that moment, Postgres waits for the
          owner's commit and checks the WHERE again on the new row: a link the
          owner just extended is not archived.
        """
        return (
            update(URL)
            .where(URL.is_active.is_(True), URL.deleted_at.is_(None), URL.is_expired(now))
            .values(is_active=False)  # updated_at = now() too (TimestampMixin onupdate)
            .returning(URL.id, URL.short_code)
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    def increment_click_count_statement(url_id: int) -> Update:
        """Add 1 INSIDE the database: UPDATE urls SET click_count = click_count + 1.

        Postgres reads and writes the value in one step under a row lock, so two
        visits at the same moment both count (no "lost update"). Reading the
        number into Python, adding 1 and writing it back would lose one of them.

        updated_at keeps its value: a visit is not an edit. Without it, the
        onupdate=now() of TimestampMixin would set updated_at on every click.

        A statement, not a method that runs it: the Celery worker runs it on a
        SYNC session (app/worker/tasks.py), the same SQL as on an async one.
        """
        return (
            update(URL)
            .where(URL.id == url_id)
            .values(click_count=URL.click_count + 1, updated_at=URL.updated_at)
            # a URL object in the session may be stale now; don't try to
            # recompute it in Python, just leave it for a fresh read if needed
            .execution_options(synchronize_session=False)
        )

    @staticmethod
    def save_preview_statement(
        url_id: int,
        *,
        status: str,
        title: str | None = None,
        description: str | None = None,
        favicon: str | None = None,
        fetched_at: datetime | None = None,
        only_if_pending: bool = False,
    ) -> Update:
        """Store a preview: UPDATE urls SET title = COALESCE(title, :new), ...

        COALESCE(title, :new) keeps a value that is already there: a title the
        owner typed is never replaced by the page's own one. Empty fields are filled.

        updated_at keeps its value: the system filled the preview, the owner
        changed nothing. A statement (like the click count above), so the async
        API and the preview worker run the same SQL.

        only_if_pending=True (the worker): only a URL still waiting for its preview is
        updated. A message delivered twice then changes nothing the second time.
        """
        statement = update(URL).where(URL.id == url_id)
        if only_if_pending:
            statement = statement.where(URL.preview_status == PreviewStatus.PENDING)
        return statement.values(
            title=func.coalesce(URL.title, title),
            description=func.coalesce(URL.description, description),
            favicon=func.coalesce(URL.favicon, favicon),
            preview_status=status,
            preview_fetched_at=fetched_at,
            updated_at=URL.updated_at,
        ).execution_options(synchronize_session=False)
