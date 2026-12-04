"""The IdempotencyKey model: "this user's request with this key already created that URL".

A client sends an Idempotency-Key header with POST /api/v1/urls. If its answer is
lost and it sends the same request again, we find the key here and give back the
URL it created the first time, instead of creating a second one.

The row is written in the SAME transaction as the URL: either both exist or
neither does (no half-done "in progress" state to clean up after a crash).
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

IDEMPOTENCY_KEY_MAX_LENGTH = 255
# sha256 of the request body, as 64 hex characters
REQUEST_HASH_LENGTH = 64


class IdempotencyKey(Base):
    """The idempotency_keys table."""

    __tablename__ = "idempotency_keys"

    # The primary key is (owner, key): keys belong to ONE user, and "find this
    # user's key" is one index lookup
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(IDEMPOTENCY_KEY_MAX_LENGTH), primary_key=True)
    # A fingerprint of the first request: the same key with ANOTHER body is a client bug
    request_hash: Mapped[str] = mapped_column(String(REQUEST_HASH_LENGTH))
    # The URL the first request created
    url_id: Mapped[int] = mapped_column(ForeignKey("urls.id", ondelete="CASCADE"))
    # Keys are kept 24 hours; indexed for the nightly clean-up (DELETE ... WHERE created_at < ...)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    def __repr__(self) -> str:
        """Return a short text form for logs and debugging."""
        return f"<IdempotencyKey owner_id={self.owner_id} url_id={self.url_id}>"
