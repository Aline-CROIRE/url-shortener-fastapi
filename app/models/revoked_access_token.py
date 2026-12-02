"""The RevokedAccessToken model: access tokens ended by a logout (a denylist).

An access token is not stored when it is handed out: any valid signature is
accepted until it expires. To end ONE access token before that (logout), its id
(jti) is written here, and every request checks this table.

A row is only needed while its token could still be used: after expires_at the
token is refused anyway, so the row is deleted (cleanup at each logout). The
table therefore holds at most ACCESS_TOKEN_MINUTES of logouts.
Only the jti is stored, never the token.

Why PostgreSQL and not Redis: production Redis evicts keys that have a TTL when
memory is full (volatile-lru), which would bring a logged-out token back to
life. And the user row is read on every request anyway, so the check is part of
that same query (no extra round trip), and the logout saves it in the same
transaction as the refresh token's "used" mark.
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.refresh_token import JTI_MAX_LENGTH


class RevokedAccessToken(Base):
    """The revoked_access_tokens table."""

    __tablename__ = "revoked_access_tokens"

    # The token's own id: the primary key, so "is this token revoked?" is one lookup
    jti: Mapped[str] = mapped_column(String(JTI_MAX_LENGTH), primary_key=True)
    # Deleting a user deletes their rows. Indexed for that cascade.
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # The token's own expiry. Indexed: the cleanup deletes every row past it.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    def __repr__(self) -> str:
        """Return a short text form for logs and debugging (no secrets in it)."""
        return f"<RevokedAccessToken user_id={self.user_id} expires_at={self.expires_at}>"
