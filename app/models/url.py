"""The URL model: a short link owned by a user."""

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    ColumnElement,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    and_,
    or_,
    true,
)
from sqlalchemy.ext.hybrid import hybrid_method
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.tag import url_tags

if TYPE_CHECKING:  # only for type checkers: avoids a circular import at runtime
    from app.models.click import Click
    from app.models.tag import Tag
    from app.models.user import User

SHORT_CODE_MAX_LENGTH = 10


class PreviewStatus(StrEnum):
    """Where the link's preview (title, description, favicon) stands.

    NULL in the column = never asked (links made before Module 9, or PREVIEW_MODE=off).
    """

    PENDING = "pending"  # asked for, not done yet (async mode, Phase 9)
    OK = "ok"  # the Preview Service answered; the fields hold what the page says
    FAILED = "failed"  # the Preview Service or the website failed; fields stay empty
    SKIPPED = "skipped"  # not even tried (a circuit breaker is open, Phase 6)


class URL(TimestampMixin, Base):
    """The urls table: a short link owned by a user."""

    __tablename__ = "urls"
    __table_args__ = (
        CheckConstraint("click_count >= 0", name="click_count_non_negative"),
        # A chosen alias IS the short code (one shared space for all codes)
        CheckConstraint(
            "custom_alias IS NULL OR custom_alias = short_code",
            name="custom_alias_matches_short_code",
        ),
        # A typo in the code can never store a status nobody understands
        CheckConstraint(
            "preview_status IN ('pending', 'ok', 'failed', 'skipped')",
            name="preview_status_valid",
        ),
        Index("ix_urls_created_at", "created_at"),  # fast "newest first" lists
        # The URL list: "this owner's URLs, newest first, after this bookmark".
        # Leftmost prefix: also serves "WHERE owner_id = ?" (FK lookups, cascades),
        # so owner_id needs no index of its own.
        Index("ix_urls_owner_id_created_at_id", "owner_id", "created_at", "id"),
    )

    original_url: Mapped[str] = mapped_column(Text)
    short_code: Mapped[str] = mapped_column(String(SHORT_CODE_MAX_LENGTH), unique=True, index=True)
    custom_alias: Mapped[str | None] = mapped_column(String(SHORT_CODE_MAX_LENGTH), unique=True)
    # Indexed by ix_urls_owner_id_created_at_id (Postgres does not index FKs itself)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    is_active: Mapped[bool] = mapped_column(default=True, server_default=true())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Soft delete: the row stays (its short code is never reused, its clicks are kept)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Filled by the URL Preview Service (Module 9); nullable and NOT unique: two links
    # to one site share a favicon (docs/adr/0002-preview-metadata-fields-not-unique.md)
    title: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    favicon: Mapped[str | None] = mapped_column(Text)
    # A PreviewStatus value; NULL = never asked
    preview_status: Mapped[str | None] = mapped_column(String(20))
    # When the Preview Service read the page (NULL until a preview succeeded)
    preview_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    click_count: Mapped[int] = mapped_column(default=0, server_default="0")

    # lazy="raise" on every relationship: touching one that was not loaded on purpose
    # raises a clear error instead of silently sending one query per row (N+1)
    owner: Mapped["User"] = relationship(back_populates="urls", lazy="raise")
    clicks: Mapped[list["Click"]] = relationship(
        back_populates="url",
        lazy="raise",
        cascade="all, delete-orphan",
        passive_deletes=True,  # let Postgres' ON DELETE CASCADE remove the clicks
    )
    # Many-to-many through the url_tags table. No delete-orphan: deleting a URL
    # must never delete the tags other URLs still use.
    tags: Mapped[list["Tag"]] = relationship(
        secondary=url_tags,
        back_populates="urls",
        lazy="raise",
        passive_deletes=True,
    )

    # ---------- the "is this link usable?" rules, written once ----------
    # A hybrid method works in two places:
    #   url.is_live(now)  -> True/False, computed in Python on a loaded object
    #   URL.is_live(now)  -> a SQL condition, usable in select(URL).where(...)

    @hybrid_method
    def is_expired(self, now: datetime) -> bool:
        """Return True if the expiry time is reached (Python side).

        Exactly at expires_at counts as expired.
        """
        return self.expires_at is not None and self.expires_at <= now

    # ".inplace.expression" + @classmethod: SQLAlchemy 2.0's typed way to give a
    # hybrid its SQL side under a separate (private) name
    @is_expired.inplace.expression  # type: ignore[attr-defined]  # mypy sees a plain function here
    @classmethod
    def _is_expired_expression(cls, now: datetime) -> ColumnElement[bool]:
        """Build the SQL condition "expiry time is reached" (SQL side)."""
        return cls.expires_at <= now  # NULL <= now is not true, so "no expiry" never matches

    @hybrid_method
    def is_live(self, now: datetime) -> bool:
        """Return True if the link may redirect (Python side).

        Live means: not deleted, switched on and not expired.
        """
        return self.deleted_at is None and self.is_active and not self.is_expired(now)

    @is_live.inplace.expression  # type: ignore[attr-defined]  # same descriptor limitation
    @classmethod
    def _is_live_expression(cls, now: datetime) -> ColumnElement[bool]:
        """Build the SQL condition "the link may redirect" (SQL side)."""
        return and_(
            cls.deleted_at.is_(None),
            cls.is_active.is_(True),
            or_(cls.expires_at.is_(None), cls.expires_at > now),
        )

    def __repr__(self) -> str:
        """Return a short text form of the URL for logs and debugging."""
        return f"<URL id={self.id} short_code={self.short_code!r} owner_id={self.owner_id}>"
