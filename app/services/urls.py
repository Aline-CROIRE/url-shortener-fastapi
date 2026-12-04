"""The URL service: create, list, read, update and delete short URLs, with ownership checks."""

import logging
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.cache import NullRedirectCache, RedirectCache
from app.clients.preview_client import PreviewClient
from app.core.config import normalize_host
from app.core.exceptions import (
    AliasTakenError,
    ForbiddenError,
    FreeTierLimitError,
    IdempotencyKeyReusedError,
    InsufficientTierError,
    InvalidCursorError,
    InvalidTokenError,
    RedirectLoopError,
    ShortCodeGenerationError,
    UrlNotFoundError,
)
from app.core.logging import request_id_var
from app.db.errors import unique_violation_constraint
from app.messaging.events import PREVIEW_REQUESTED, PreviewRequested
from app.models import URL, User, UserTier
from app.models.url import PreviewStatus
from app.repositories import (
    IdempotencyKeyRepository,
    TagRepository,
    URLRepository,
    UserRepository,
)
from app.repositories.outbox import OutboxRepository
from app.repositories.url import URLFilters, URLSort, utc_now
from app.repositories.url_events import UrlEventRepository
from app.schemas.url import (
    URLCreate,
    URLEventRead,
    URLHistory,
    URLReplayedState,
    URLUpdate,
)
from app.services.idempotency import IDEMPOTENCY_KEY_TTL, request_fingerprint
from app.services.pagination import decode_cursor, encode_cursor
from app.services.url_events import (
    URL_CREATED,
    URL_DELETED,
    URL_UPDATED,
    differences,
    replay,
    snapshot,
)
from app.services.url_events import changes as url_changes
from app.utils.codes import generate_code

MAX_CODE_ATTEMPTS = 5
# A Free account may have at most this many LIVE URLs (switched on, not deleted,
# not expired). Premium and Admin accounts have no limit.
FREE_URL_LIMIT = 10
ALIAS_NEEDS_PREMIUM = (
    "Custom aliases are a Premium feature. Leave custom_alias empty to get a random "
    "code, or upgrade to Premium."
)
# The two unique constraints a new short code can clash with
SHORT_CODE_CONSTRAINTS = {"ix_urls_short_code", "uq_urls_custom_alias"}
# The columns a preview writes (read back after the UPDATE)
PREVIEW_COLUMNS = ["title", "description", "favicon", "preview_status", "preview_fetched_at"]

logger = logging.getLogger(__name__)


class URLService:
    """Create, read, update and (soft) delete the current owner's URLs.

    TRANSACTION RULE: every method that writes opens ONE transaction with
    "async with session.begin()": commit on success, rollback on any error.
    """

    def __init__(
        self,
        session: AsyncSession,
        urls: URLRepository,
        users: UserRepository,
        tags: TagRepository,
        cache: RedirectCache | None = None,
        own_hosts: frozenset[str] = frozenset(),
        previews: PreviewClient | None = None,
        idempotency: IdempotencyKeyRepository | None = None,
        queue_previews: bool = False,
    ) -> None:
        """Keep the session, repositories and cache (no cache -> a cache that stores nothing)."""
        # own_hosts: every host name of this shortener (BASE_URL's host + OWN_HOSTS,
        # normalised). Original URLs on them are refused, because they would loop
        self._session = session
        self._urls = urls
        self._users = users
        self._tags = tags
        self._cache = cache or NullRedirectCache()
        self._own_hosts = own_hosts
        # None = PREVIEW_MODE=off: new URLs get no preview (preview_status stays NULL)
        self._previews = previews
        # Same session = same transaction as the URL it protects
        self._idempotency = idempotency or IdempotencyKeyRepository(session)
        # PREVIEW_MODE=async: write a preview.requested event to the outbox instead
        # of calling the Preview Service while the user waits
        self._queue_previews = queue_previews
        self._outbox = OutboxRepository(session)
        # Event sourcing (Phase 11): every change also appends to the URL's history
        self._events = UrlEventRepository(session)

    def _refuse_own_links(self, original_url: str) -> None:
        """Refuse an original URL that points back to this shortener.

        Example: abc1234 -> http://our-host/abc1234 would redirect to itself forever
        (and count a click each time); two links pointing at each other loop too.
        Only the host is compared, in normalised form (lower-case, no trailing dot),
        so another scheme, port or spelling of our host is refused as well. Only
        exact names match: "blog.sho.rt" or "sho.rt.example.org" are someone else's.

        Raises:
            RedirectLoopError: If the original URL's host is one of our own hosts.
        """
        host = urlsplit(original_url).hostname
        if host is not None and normalize_host(host) in self._own_hosts:
            raise RedirectLoopError(original_url)

    @staticmethod
    def _check_access(url: URL | None, short_code: str, actor_id: int, is_admin: bool) -> URL:
        """Return the URL if the caller may use it: the owner, or an Admin.

        Raises:
            UrlNotFoundError: No such URL, or it is deleted (404): nothing to protect.
            ForbiddenError: The URL exists but belongs to someone else (403).
        """
        if url is None:
            raise UrlNotFoundError(short_code)
        if url.owner_id != actor_id and not is_admin:
            raise ForbiddenError()
        return url

    async def _lock_owner(self, owner_id: int) -> User:
        """Lock the owner's row (SELECT ... FOR UPDATE) and return it, fresh.

        Every write that can add a LIVE URL takes this lock FIRST, so for one user
        "count the live URLs, then add one" runs one request at a time, and the
        lock order is always the same: user row, then URL row, then tags (sorted).

        Raises:
            InvalidTokenError: The user was deleted after their token was checked.
        """
        owner = await self._users.get_for_update(owner_id)
        if owner is None:
            raise InvalidTokenError()
        return owner

    async def _check_free_limit(self, owner: User) -> None:
        """Refuse one more live URL for a Free owner who already has FREE_URL_LIMIT.

        Must run while the owner's row is locked (see _lock_owner), in the same
        transaction as the change, or two requests could both see 9 and both add one.

        Raises:
            FreeTierLimitError: The Free owner already has FREE_URL_LIMIT live URLs.
        """
        if owner.tier != UserTier.FREE:
            return
        if await self._urls.count_live(owner.id) >= FREE_URL_LIMIT:
            raise FreeTierLimitError(FREE_URL_LIMIT)

    async def create(self, data: URLCreate, owner_id: int) -> URL:
        """Save the URL and its tags together (see create_once for the rules)."""
        url, _ = await self.create_once(data, owner_id, idempotency_key=None)
        return url

    async def create_once(
        self, data: URLCreate, owner_id: int, idempotency_key: str | None
    ) -> tuple[URL, bool]:
        """Save the URL and its tags together; with a key, at most once per key.

        Returns (url, replayed). replayed=True: this user already sent this request
        with this key (within 24 h), and we give back the URL it created instead of
        making a second one.

        The key is checked under the owner's row lock and stored in the SAME
        transaction as the URL, so two requests with one key can't both create, and
        a crash can never leave a URL without its key (or a key without its URL).
        A request that fails stores nothing: the key may be used again.

        A chosen alias becomes the short code. No "does this code exist?" check
        first: the unique constraint is the real guard (also when two requests
        race), so we try and react to its error.

        The tier rules use the owner's row read under a lock (never the token):
        a Free owner may not choose an alias and may have at most FREE_URL_LIMIT
        live URLs.

        Raises:
            InsufficientTierError: A Free owner sent a custom alias (403).
            FreeTierLimitError: A Free owner already has FREE_URL_LIMIT live URLs (403).
            AliasTakenError: If the chosen alias is already used.
            RedirectLoopError: If the original URL points back to this shortener.
            ShortCodeGenerationError: If no free random code was found after
                MAX_CODE_ATTEMPTS tries.
            IdempotencyKeyReusedError: The key was used for a different request (422).
        """
        self._refuse_own_links(str(data.original_url))
        fingerprint = request_fingerprint(data)
        attempts = 1 if data.custom_alias else MAX_CODE_ATTEMPTS
        for _ in range(attempts):
            short_code = data.custom_alias or generate_code()
            try:
                async with self._session.begin():
                    owner = await self._lock_owner(owner_id)  # waits for the user's other writes
                    if idempotency_key is not None:
                        # BEFORE the tier rules: a replay is the earlier answer, even if
                        # the owner has reached the Free limit since then
                        earlier = await self._earlier_result(owner_id, idempotency_key, fingerprint)
                        if earlier is not None:
                            return earlier, True
                    if data.custom_alias and not owner.is_premium:
                        raise InsufficientTierError(ALIAS_NEEDS_PREMIUM)
                    await self._check_free_limit(owner)
                    url = URL(
                        original_url=str(data.original_url),
                        short_code=short_code,
                        custom_alias=data.custom_alias,
                        expires_at=data.expires_at,
                        owner=owner,
                        tags=await self._tags.get_or_create_many(data.tags),
                        # async: the worker will fill it in; the user sees "pending" now
                        preview_status=PreviewStatus.PENDING if self._queue_previews else None,
                    )
                    await self._urls.add(url)  # INSERT url + url_tags rows
                    if idempotency_key is not None:  # same transaction: both or neither
                        await self._idempotency.add(owner_id, idempotency_key, fingerprint, url.id)
                    if self._queue_previews:  # the outbox: saved exactly when the URL is
                        await self._outbox.add(PREVIEW_REQUESTED, self._preview_job(url))
                    # History, version 1: everything the URL starts with
                    await self._events.append(url.id, URL_CREATED, snapshot(url), owner_id)
            except IntegrityError as exc:  # the block already ROLLED BACK
                if unique_violation_constraint(exc) not in SHORT_CODE_CONSTRAINTS:
                    raise
                if data.custom_alias:
                    raise AliasTakenError(data.custom_alias) from exc
                continue  # a random code clashed (very rare): try again with a new one
            # The block ended normally: COMMITTED. Only now, with the row lock and the
            # transaction released, do we wait on the network for the preview.
            await self._attach_preview(url)
            return url, False
        raise ShortCodeGenerationError()

    @staticmethod
    def _preview_job(url: URL) -> dict[str, Any]:
        """Build the preview.requested event body for this URL (with the trace id)."""
        job = PreviewRequested(
            url_id=url.id, original_url=url.original_url, request_id=request_id_var.get()
        )
        return job.model_dump()

    async def _earlier_result(self, owner_id: int, key: str, fingerprint: str) -> URL | None:
        """Return the URL this key already created, or None if the key is new (or expired).

        Raises:
            IdempotencyKeyReusedError: The key belongs to a different request.
        """
        record = await self._idempotency.get(owner_id, key)
        if record is None:
            return None
        if record.created_at <= utc_now() - IDEMPOTENCY_KEY_TTL:
            await self._idempotency.remove(record)  # too old: a new request after all
            return None
        if record.request_hash != fingerprint:
            raise IdempotencyKeyReusedError()
        url = await self._urls.get_with_tags(record.url_id)
        if url is None:  # cannot happen (deleting the URL deletes its key): start fresh
            await self._idempotency.remove(record)
        return url

    async def _attach_preview(self, url: URL) -> None:
        """Ask the Preview Service for the page's preview and store it (PREVIEW_MODE=sync).

        Runs AFTER the URL is committed, so:
        - no row lock or transaction stays open while we wait on the network
          (up to PREVIEW_TIMEOUT_SECONDS);
        - a refused request (alias taken, Free limit) never costs a preview call;
        - whatever happens here, the URL already exists. Failures are stored as
          preview_status = "failed", never answered with a 500.
        """
        if self._previews is None:
            return
        outcome = await self._previews.fetch(url.original_url)  # never raises
        statement = URLRepository.save_preview_statement(
            url.id,
            status=outcome.status,
            title=outcome.title,
            description=outcome.description,
            favicon=outcome.favicon,
            fetched_at=outcome.fetched_at,
        )
        async with self._session.begin():
            try:
                # SAVEPOINT: if the UPDATE fails, only IT is undone. A full rollback
                # would expire every loaded object, including the url we return.
                async with self._session.begin_nested():
                    await self._session.execute(statement)
            except SQLAlchemyError:
                # The URL is saved and works; only its preview is missing. Log, don't fail.
                logger.exception("Could not save the preview of URL %s", url.id)
                return
        # The UPDATE ran in SQL; read the new values back into the object we return
        await self._session.refresh(url, attribute_names=PREVIEW_COLUMNS)

    async def list_page(
        self,
        owner_id: int,
        filters: URLFilters,
        sort: URLSort,
        limit: int,
        cursor: str | None = None,
    ) -> tuple[list[URL], str | None]:
        """Return one page of the owner's URLs and the cursor of the next page (or None).

        "newest" has pages. "most_clicked" is ONE "top N" page (next cursor always
        None): click counts change on every visit, so a bookmark on them would skip
        or repeat URLs that moved between two requests.

        Raises:
            InvalidCursorError: If the cursor text is broken, or sent with most_clicked.
        """
        if sort is URLSort.MOST_CLICKED:
            if cursor:
                raise InvalidCursorError(
                    "most_clicked is a top list with one page: send it without a cursor."
                )
            statement = self._urls.list_owned(owner_id, filters, sort)
            return await self._urls.fetch_all(statement.limit(limit)), None

        after = decode_cursor(cursor) if cursor else None
        statement = self._urls.list_owned(owner_id, filters, sort, after)
        # Ask for ONE extra row: if it exists, there is a next page (no COUNT(*) needed)
        rows = await self._urls.fetch_all(statement.limit(limit + 1))
        page = rows[:limit]
        if len(rows) <= limit:
            return page, None
        last = page[-1]
        return page, encode_cursor((last.created_at, last.id))

    async def get(self, short_code: str, actor_id: int, *, is_admin: bool = False) -> URL:
        """Return one URL to its owner (or to an Admin).

        Read only: no explicit transaction needed (get_db closes the session).

        Raises:
            UrlNotFoundError: If the URL does not exist or is deleted.
            ForbiddenError: If it is someone else's and the caller is not an Admin.
        """
        url = await self._urls.get_visible(short_code)
        return self._check_access(url, short_code, actor_id, is_admin)

    async def history(
        self, short_code: str, actor_id: int, *, is_admin: bool = False
    ) -> URLHistory:
        """Return the URL's event log, the state replayed from it, and whether they agree.

        Raises:
            UrlNotFoundError: If the URL does not exist or is deleted.
            ForbiddenError: If it is someone else's and the caller is not an Admin.
        """
        url = self._check_access(
            await self._urls.get_visible(short_code), short_code, actor_id, is_admin
        )
        events = await self._events.for_url(url.id)
        state = replay(events)
        return URLHistory(
            short_code=short_code,
            events=[URLEventRead.model_validate(event) for event in events],
            state=URLReplayedState.model_validate(state) if state else None,
            matches_current=state is not None and not differences(state, url),
        )

    @staticmethod
    def _comes_back_to_life(url: URL, changes: dict[str, Any]) -> bool:
        """Return True if the changes turn a URL that is not live into a live one.

        Editing a URL that is already live (or that stays not live) adds no live
        URL, so it never counts against the Free limit.
        """
        now = utc_now()
        if url.is_live(now):
            return False
        is_active = changes.get("is_active", url.is_active)
        expires_at = changes.get("expires_at", url.expires_at)
        not_expired = expires_at is None or expires_at > now
        return url.deleted_at is None and bool(is_active) and not_expired

    async def update(
        self, short_code: str, actor_id: int, data: URLUpdate, *, is_admin: bool = False
    ) -> URL:
        """Change only the fields the client sent (partial update).

        Raises:
            UrlNotFoundError: If the URL does not exist or is deleted.
            ForbiddenError: If it is someone else's and the caller is not an Admin.
            FreeTierLimitError: The change would give a Free owner more than
                FREE_URL_LIMIT live URLs (switching one back on, or giving an
                expired one a new date). An Admin cannot go past it either: the
                limit belongs to the owner's account.
            RedirectLoopError: If the new original URL points back to this shortener.
        """
        changes = data.model_dump(exclude_unset=True)
        if "original_url" in changes:
            changes["original_url"] = str(changes["original_url"])
            self._refuse_own_links(changes["original_url"])  # before any database work
        # Only these two fields can bring a URL back to life
        may_revive = changes.get("is_active") is True or "expires_at" in changes
        async with self._session.begin():
            owner: User | None = None
            if may_revive:
                # Lock order: the OWNER's row first (as in create), then the URL row,
                # then tags (sorted). Redirects lock only the URL row: no lock cycle.
                owner_id = await self._urls.owner_id_of(short_code)  # never changes
                if owner_id is None:
                    raise UrlNotFoundError(short_code)
                if owner_id != actor_id and not is_admin:
                    raise ForbiddenError()  # before locking someone else's row
                owner = await self._lock_owner(owner_id)
            found = await self._urls.get_visible(short_code, for_update=True)
            url = self._check_access(found, short_code, actor_id, is_admin)
            if owner is not None and self._comes_back_to_life(url, changes):
                await self._check_free_limit(owner)

            new_tags = changes.pop("tags", None)
            for field, value in changes.items():
                setattr(url, field, value)
            if new_tags is not None:
                url.tags = await self._tags.get_or_create_many(new_tags)  # replaces all tags
            if changes or new_tags is not None:
                # Also when only the tags changed: the URL did change
                url.updated_at = func.now()
                sent = {**changes, **({"tags": new_tags} if new_tags is not None else {})}
                await self._events.append(url.id, URL_UPDATED, url_changes(sent), actor_id)
            await self._session.flush()
        # AFTER the commit: invalidating earlier would let another request re-cache
        # the old version before our change is saved
        await self._cache.invalidate(short_code)
        return url

    async def delete(self, short_code: str, actor_id: int, *, is_admin: bool = False) -> None:
        """Soft-delete the URL (by its owner or an Admin).

        The row stays, so the code is never reused and clicks are kept.

        Raises:
            UrlNotFoundError: If the URL does not exist or is already deleted.
            ForbiddenError: If it is someone else's and the caller is not an Admin.
        """
        async with self._session.begin():
            # FOR UPDATE: a second delete of the same URL waits here, then reads the
            # row again, finds it deleted and answers 404 (not a second 204)
            found = await self._urls.get_visible(short_code, for_update=True)
            url = self._check_access(found, short_code, actor_id, is_admin)
            url.deleted_at = func.now()
            await self._events.append(url.id, URL_DELETED, {}, actor_id)
        await self._cache.invalidate(short_code)  # after the commit (see update)
