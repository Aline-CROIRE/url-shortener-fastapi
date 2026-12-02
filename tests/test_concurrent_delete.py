"""Two deletes of the same URL at the same moment: one 204, the other 404.

Without a row lock, both deletes read the URL while it is still live (the first
one has not committed yet), so both "succeed" and both answer 204. With
SELECT ... FOR UPDATE, the second waits for the first, then reads the row again:
it is deleted now, so the second answers 404 (nothing left to delete).

    delete 1:  lock the row, set deleted_at .............. commit -> 204
    delete 2:        read the row -> WAIT for the lock ............ row is deleted -> 404
"""

import asyncio
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.core.exceptions import UrlNotFoundError
from app.models import URL, User
from app.repositories import TagRepository, URLRepository, UserRepository
from app.services.urls import URLService
from tests.concurrency import wait_until_blocked

EMAIL = "delete-race@example.com"
CODE = "delrace1"


@pytest.fixture
async def engine(test_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(test_settings.test_database_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        async with engine.begin() as connection:  # these rows were really committed
            await connection.execute(delete(URL).where(URL.short_code == CODE))
            await connection.execute(delete(User).where(User.email == EMAIL))
        await engine.dispose()


@pytest.mark.anyio
async def test_the_second_of_two_deletes_at_once_gets_404(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as setup, setup.begin():
        owner = User(email=EMAIL, username="delete-race", hashed_password="h")
        setup.add(URL(original_url="https://example.com/", short_code=CODE, owner=owner))
    owner_id = owner.id

    async with sessions() as first, sessions() as second:
        service = URLService(
            second, URLRepository(second), UserRepository(second), TagRepository(second)
        )
        async with first.begin():
            # Delete 1 is half-way: the row is deleted but NOT committed yet
            await first.execute(
                update(URL).where(URL.short_code == CODE).values(deleted_at=func.now())
            )
            delete_2 = asyncio.create_task(service.delete(CODE, owner_id))
            await wait_until_blocked(engine, delete_2)  # delete 2 waits for the lock
        # Delete 1 committed here: delete 2 reads the row again and finds nothing
        with pytest.raises(UrlNotFoundError):
            await asyncio.wait_for(delete_2, timeout=5)

    async with sessions() as check:
        deleted_at = await check.scalar(select(URL.deleted_at).where(URL.short_code == CODE))
    assert deleted_at is not None  # deleted once, by delete 1
