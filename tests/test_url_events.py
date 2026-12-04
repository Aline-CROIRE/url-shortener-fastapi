"""Event sourcing for URLs (Module 9, Phase 11).

- Every change appends an event, in the same transaction, numbered per URL.
- replay(events) rebuilds the URL; the history endpoint shows both.
- History is append-only: the database refuses to change an event.
- The rebuild script finds rows that disagree with their history, and repairs them.
"""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.models import URL, Tag, UrlEvent, User, UserTier
from app.repositories.url_events import UrlEventRepository
from app.scripts.rebuild_urls import Report, print_report, rebuild
from app.services.url_events import (
    URL_ARCHIVED,
    URL_CREATED,
    URL_DELETED,
    URL_IMPORTED,
    URL_UPDATED,
    UrlState,
    apply,
    replay,
)
from app.worker.tasks import archive_expired_urls_task

API = "/api/v1/urls/"
FUTURE = (datetime.now(UTC) + timedelta(days=30)).replace(microsecond=0)


def event(version: int, event_type: str, data: dict[str, Any]) -> UrlEvent:
    return UrlEvent(url_id=1, version=version, event_type=event_type, data=data)


CREATED = {
    "short_code": "abc1234",
    "original_url": "https://www.python.org/",
    "custom_alias": None,
    "expires_at": None,
    "is_active": True,
    "title": None,
    "description": None,
    "tags": ["docs"],
}


# ------------------------------------------------------------------ replay (pure)


def test_replay_folds_the_events_in_order() -> None:
    events = [
        event(3, URL_ARCHIVED, {"is_active": False}),  # given out of order on purpose
        event(1, URL_CREATED, CREATED),
        event(2, URL_UPDATED, {"original_url": "https://docs.python.org/", "tags": ["a", "b"]}),
    ]

    state = replay(events)

    assert state == UrlState(
        short_code="abc1234",
        original_url="https://docs.python.org/",
        is_active=False,
        tags=["a", "b"],
        version=3,
    )


def test_a_deleted_url_replays_as_deleted() -> None:
    state = replay([event(1, URL_CREATED, CREATED), event(2, URL_DELETED, {})])

    assert state is not None and state.deleted and state.version == 2


def test_no_events_means_no_state() -> None:
    assert replay([]) is None


def test_an_unknown_newer_event_only_moves_the_version() -> None:
    # A future event type must not break an older reader
    state = apply(UrlState(original_url="x"), "url.renamed", {"original_url": "y"}, 7)

    assert (state.original_url, state.version) == ("x", 7)


def test_an_imported_snapshot_can_start_deleted() -> None:
    state = replay([event(1, URL_IMPORTED, {**CREATED, "deleted": True})])

    assert state is not None and state.deleted


# ------------------------------------------------------------------ the API writes events


def events_of(run_db: Callable[..., Any], short_code: str) -> list[UrlEvent]:
    async def work(session: AsyncSession) -> list[UrlEvent]:
        url_id = await session.scalar(select(URL.id).where(URL.short_code == short_code))
        return await UrlEventRepository(session).for_url(url_id)

    return run_db(work)


def test_creating_a_url_writes_version_1_with_everything(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    body = {"original_url": "https://www.python.org/", "tags": ["Docs", "Python"]}
    code = db_client.post(API, json=body).json()["short_code"]

    [created] = events_of(run_db, code)

    assert (created.version, created.event_type, created.actor_id) == (1, URL_CREATED, owner_id)
    assert created.data["original_url"] == "https://www.python.org/"
    assert created.data["short_code"] == code
    assert created.data["tags"] == ["Docs", "Python"]  # stored as names, sorted


def test_an_update_writes_only_what_changed(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    code = db_client.post(API, json={"original_url": "https://www.python.org/"}).json()[
        "short_code"
    ]

    db_client.put(f"{API}{code}/", json={"is_active": False, "tags": ["b", "a"]})
    db_client.put(f"{API}{code}/", json={"expires_at": FUTURE.isoformat()})
    db_client.put(f"{API}{code}/", json={})  # nothing sent: nothing changed, no event

    events = events_of(run_db, code)
    assert [(e.version, e.event_type) for e in events] == [
        (1, URL_CREATED),
        (2, URL_UPDATED),
        (3, URL_UPDATED),
    ]
    assert events[1].data == {"is_active": False, "tags": ["a", "b"]}
    assert datetime.fromisoformat(events[2].data["expires_at"]) == FUTURE


def test_deleting_writes_a_last_event(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    code = db_client.post(API, json={"original_url": "https://www.python.org/"}).json()[
        "short_code"
    ]

    db_client.delete(f"{API}{code}/")

    assert [e.event_type for e in events_of(run_db, code)] == [URL_CREATED, URL_DELETED]


def test_a_refused_change_writes_no_event(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    db_client.post(API, json={"original_url": "https://a.example/", "custom_alias": "same-1"})
    db_client.post(API, json={"original_url": "https://b.example/", "custom_alias": "same-1"})

    assert len(events_of(run_db, "same-1")) == 1  # the 409 rolled its event back too


# ------------------------------------------------------------------ the history endpoint


def test_the_history_shows_the_events_and_the_replayed_state(
    db_client: TestClient, owner_id: int
) -> None:
    code = db_client.post(API, json={"original_url": "https://www.python.org/"}).json()[
        "short_code"
    ]
    db_client.put(f"{API}{code}/", json={"original_url": "https://docs.python.org/"})

    body = db_client.get(f"{API}{code}/history/").json()

    assert [e["event_type"] for e in body["events"]] == [URL_CREATED, URL_UPDATED]
    assert body["state"]["original_url"] == "https://docs.python.org/"
    assert body["state"]["version"] == 2
    assert body["matches_current"] is True


def test_history_has_the_same_access_rules(
    db_client: TestClient, make_user: Callable[..., Any]
) -> None:
    owner, other, admin = make_user(UserTier.PREMIUM), make_user(), make_user(UserTier.ADMIN)
    code = db_client.post(
        API, json={"original_url": "https://www.python.org/"}, headers=owner.headers
    ).json()["short_code"]
    path = f"{API}{code}/history"

    assert db_client.get(path).status_code == 401
    assert db_client.get(path, headers=other.headers).status_code == 403
    assert db_client.get(path, headers=admin.headers).status_code == 200
    assert db_client.get(f"{API}nope123/history/", headers=owner.headers).status_code == 404


# ------------------------------------------------------------------ the database itself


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
    return lambda: AsyncSession(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )


async def a_url_with_history(sessions: Callable[[], AsyncSession], code: str) -> int:
    async with sessions() as session, session.begin():
        user = User(email=f"{code}@example.com", username=code, hashed_password="!")
        url = URL(
            original_url="https://www.python.org/",
            short_code=code,
            owner=user,
            tags=[Tag(name=f"t-{code}")],
        )
        session.add(url)
        await session.flush()
        data = {**CREATED, "short_code": code, "tags": [f"t-{code}"]}
        await UrlEventRepository(session).append(url.id, URL_CREATED, data, user.id)
        return url.id


@pytest.mark.anyio
async def test_history_can_not_be_rewritten(
    sessions: Callable[[], AsyncSession], connection: AsyncConnection
) -> None:
    url_id = await a_url_with_history(sessions, "hist001")

    with pytest.raises(DBAPIError, match="append-only"):
        async with sessions() as session, session.begin():
            await session.execute(
                update(UrlEvent).where(UrlEvent.url_id == url_id).values(event_type="url.hacked")
            )


@pytest.mark.anyio
async def test_deleting_a_user_only_forgets_who_did_it(
    sessions: Callable[[], AsyncSession],
) -> None:
    # Privacy: the one change the trigger allows is ON DELETE SET NULL on actor_id
    url_id = await a_url_with_history(sessions, "hist002")
    async with sessions() as session, session.begin():
        other = User(email="admin-x@example.com", username="admin-x", hashed_password="!")
        session.add(other)
        await session.flush()
        await UrlEventRepository(session).append(
            url_id, URL_UPDATED, {"is_active": False}, other.id
        )
    async with sessions() as session, session.begin():
        await session.execute(delete(User).where(User.email == "admin-x@example.com"))

    async with sessions() as session:
        events = await UrlEventRepository(session).for_url(url_id)
    assert [e.actor_id is None for e in events] == [False, True]
    assert events[1].data == {"is_active": False}  # the event itself is kept


@pytest.mark.anyio
async def test_two_events_can_not_share_a_version(
    sessions: Callable[[], AsyncSession],
) -> None:
    url_id = await a_url_with_history(sessions, "hist003")

    with pytest.raises(IntegrityError):
        async with sessions() as session, session.begin():
            session.add(UrlEvent(url_id=url_id, version=1, event_type=URL_UPDATED, data={}))


# ------------------------------------------------------------------ the nightly archive


def test_the_nightly_archive_writes_its_events(worker_db: Session) -> None:
    owner = User(email="arch-ev@example.com", username="arch-ev", hashed_password="!")
    expired = URL(
        original_url="https://www.python.org/",
        short_code="archev1",
        owner=owner,
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    worker_db.add(expired)
    worker_db.flush()
    worker_db.add(UrlEvent(url_id=expired.id, version=1, event_type=URL_CREATED, data=CREATED))
    worker_db.commit()

    archive_expired_urls_task.apply().get()

    worker_db.expire_all()
    events = worker_db.scalars(
        select(UrlEvent).where(UrlEvent.url_id == expired.id).order_by(UrlEvent.version)
    ).all()
    assert [(e.version, e.event_type, e.actor_id) for e in events] == [
        (1, URL_CREATED, None),
        (2, URL_ARCHIVED, None),  # the system did it
    ]
    state = replay(events)
    assert state is not None and state.is_active is False  # a replay won't revive it


# ------------------------------------------------------------------ the rebuild script


async def load(sessions: Callable[[], AsyncSession], url_id: int) -> URL:
    async with sessions() as session:
        url = await session.scalar(
            select(URL).where(URL.id == url_id).options(selectinload(URL.tags))
        )
        assert url is not None
        return url


@pytest.mark.anyio
async def test_a_row_that_matches_its_history_is_left_alone(
    sessions: Callable[[], AsyncSession],
) -> None:
    await a_url_with_history(sessions, "rb00001")

    report = await rebuild(sessions)

    assert "rb00001" not in report.differences
    assert report.matching >= 1


@pytest.mark.anyio
async def test_a_changed_row_is_reported_and_repaired_with_apply(
    sessions: Callable[[], AsyncSession], capsys: pytest.CaptureFixture[str]
) -> None:
    url_id = await a_url_with_history(sessions, "rb00002")
    # Someone changed the row WITHOUT an event (a manual UPDATE)
    async with sessions() as session, session.begin():
        await session.execute(
            text(
                "UPDATE urls SET original_url = 'https://evil.example/', is_active = false "
                "WHERE id = :id"
            ),
            {"id": url_id},
        )

    found = await rebuild(sessions)
    assert set(found.differences["rb00002"]) == {"original_url", "is_active"}
    assert (await load(sessions, url_id)).original_url == "https://evil.example/"  # report only

    fixed = await rebuild(sessions, apply=True)
    assert fixed.repaired >= 1
    url = await load(sessions, url_id)
    assert (url.original_url, url.is_active) == ("https://www.python.org/", True)

    print_report(found, apply=False)
    assert "rb00002.original_url" in capsys.readouterr().out
    assert "rb00002" not in (await rebuild(sessions)).differences  # fixed for good


@pytest.mark.anyio
async def test_old_urls_get_a_starting_event_with_backfill(
    sessions: Callable[[], AsyncSession],
) -> None:
    async with sessions() as session, session.begin():
        user = User(email="old@example.com", username="old-user", hashed_password="!")
        old = URL(original_url="https://old.example/", short_code="old0001", owner=user)
        session.add(old)
        await session.flush()
        old_id = old.id

    before = await rebuild(sessions)
    assert before.without_history >= 1

    await rebuild(sessions, backfill=True)

    async with sessions() as session:
        [imported] = await UrlEventRepository(session).for_url(old_id)
    assert (imported.event_type, imported.actor_id) == (URL_IMPORTED, None)
    assert imported.data["original_url"] == "https://old.example/"
    assert "old0001" not in (await rebuild(sessions)).differences  # matches now


@pytest.mark.anyio
async def test_a_deleted_row_that_should_be_live_is_brought_back(
    sessions: Callable[[], AsyncSession],
) -> None:
    url_id = await a_url_with_history(sessions, "rb00003")
    async with sessions() as session, session.begin():
        await session.execute(
            text("UPDATE urls SET deleted_at = now() WHERE id = :id"), {"id": url_id}
        )

    await rebuild(sessions, apply=True)

    assert (await load(sessions, url_id)).deleted_at is None


@pytest.mark.anyio
async def test_small_batches_check_every_url_exactly_once(
    sessions: Callable[[], AsyncSession],
) -> None:
    for n in range(3):
        await a_url_with_history(sessions, f"rbb000{n}")

    one_by_one = await rebuild(sessions, batch_size=1)
    all_at_once = await rebuild(sessions, batch_size=1000)

    # Keyset paging (id > last): no URL skipped, none counted twice
    assert one_by_one.checked == all_at_once.checked >= 3


@pytest.mark.anyio
async def test_repair_restores_an_owners_title_and_a_deletion(
    sessions: Callable[[], AsyncSession],
) -> None:
    url_id = await a_url_with_history(sessions, "rb00004")
    async with sessions() as session, session.begin():
        events = UrlEventRepository(session)
        await events.append(url_id, URL_UPDATED, {"title": "Mine", "description": "Notes"}, None)
        await events.append(url_id, URL_DELETED, {}, None)
        # ...but the row says otherwise (changed without events)
        await session.execute(
            text("UPDATE urls SET title = 'Other', description = 'X' WHERE id = :id"),
            {"id": url_id},
        )

    await rebuild(sessions, apply=True)

    url = await load(sessions, url_id)
    assert (url.title, url.description) == ("Mine", "Notes")
    assert url.deleted_at is not None  # the history says it was deleted


def test_an_event_shows_its_url_version_and_type() -> None:
    assert repr(event(2, URL_UPDATED, {})) == "<UrlEvent url_id=1 v2 url.updated>"


def test_an_empty_report_prints_no_advice(capsys: pytest.CaptureFixture[str]) -> None:
    print_report(Report(checked=3, matching=3), apply=False)

    assert "--apply" not in capsys.readouterr().out
