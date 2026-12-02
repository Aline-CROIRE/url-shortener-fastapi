"""Database access for the access-token denylist (logout ends an access token at once)."""

from datetime import datetime

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import CLOCK_LEEWAY
from app.models import RevokedAccessToken


class RevokedAccessTokenRepository:
    """All database access for revoked access tokens. Never commits (see F2.2)."""

    def __init__(self, session: AsyncSession) -> None:
        """Keep the session used for every query."""
        self._session = session

    async def add(self, jti: str, user_id: int, expires_at: datetime) -> None:
        """Refuse this access token from now on (until it would expire anyway).

        ON CONFLICT DO NOTHING: logging out twice with the same token is fine.
        """
        await self._session.execute(
            insert(RevokedAccessToken)
            .values(jti=jti, user_id=user_id, expires_at=expires_at)
            .on_conflict_do_nothing(index_elements=[RevokedAccessToken.jti])
        )

    async def delete_expired(self) -> None:
        """Remove rows whose token has expired: those tokens are refused anyway.

        Tokens are still accepted CLOCK_LEEWAY after their expiry (servers' clocks
        differ a little), so a row is kept that much longer.
        """
        await self._session.execute(
            delete(RevokedAccessToken).where(
                RevokedAccessToken.expires_at <= func.now() - CLOCK_LEEWAY
            )
        )
