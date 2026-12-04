"""The UrlEvent model: the append-only HISTORY of every URL (event sourcing, Phase 11).

A bank statement, not just a balance: every change to a URL (created, updated,
archived, deleted) is a new row here, numbered 1, 2, 3... per URL, written in the
SAME transaction as the change. Replaying a URL's events in order gives its state
at any version, so the urls row is a fast copy that can be checked and rebuilt.

Rows are never changed: a database trigger refuses UPDATE (see the migration).
"""

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UrlEvent(Base):
    """The url_events table."""

    __tablename__ = "url_events"
    # (url_id, version) unique: two changes racing for the same version can't both win
    __table_args__ = (UniqueConstraint("url_id", "version"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    url_id: Mapped[int] = mapped_column(ForeignKey("urls.id", ondelete="CASCADE"))
    # 1 for url.created, then +1 for each change of THIS url
    version: Mapped[int]
    event_type: Mapped[str] = mapped_column(String(50))
    # What changed (JSON): a full snapshot for created/imported, only the changed
    # fields for updated, {} for deleted
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # Who did it; NULL = the system (the nightly archive, a backfill)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        """Return a short text form for logs and debugging."""
        return f"<UrlEvent url_id={self.url_id} v{self.version} {self.event_type}>"
