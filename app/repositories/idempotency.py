"""Read and write idempotency keys (SQL only; the rules are in the URL service)."""

from datetime import datetime

from sqlalchemy import Delete, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import IdempotencyKey


class IdempotencyKeyRepository:
    """Idempotency keys of the current session's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        """Keep the session (the URL service's: same transaction as the URL)."""
        self._session = session

    async def get(self, owner_id: int, key: str) -> IdempotencyKey | None:
        """Return this user's key, or None (one primary-key lookup)."""
        return await self._session.get(IdempotencyKey, (owner_id, key))

    async def add(self, owner_id: int, key: str, request_hash: str, url_id: int) -> None:
        """Remember that this key created this URL (flushed, not committed)."""
        self._session.add(
            IdempotencyKey(owner_id=owner_id, key=key, request_hash=request_hash, url_id=url_id)
        )
        await self._session.flush()

    async def remove(self, record: IdempotencyKey) -> None:
        """Forget an expired key, so the same key can start a new request."""
        await self._session.delete(record)
        await self._session.flush()

    @staticmethod
    def delete_expired_statement(before: datetime) -> Delete:
        """DELETE every key created before this time (the nightly clean-up)."""
        return delete(IdempotencyKey).where(IdempotencyKey.created_at < before)
