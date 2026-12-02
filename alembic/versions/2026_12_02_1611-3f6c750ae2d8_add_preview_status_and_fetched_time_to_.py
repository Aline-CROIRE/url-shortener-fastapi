"""add preview status and fetched time to urls

Revision ID: 3f6c750ae2d8
Revises: c4115b8d6643
Create Date: 2026-12-02 16:11:30.070783

Module 9: the URL Preview Service fills title, description and favicon (columns
from Module 6). These two columns say how that went:

- preview_status: pending / ok / failed / skipped. NULL = never asked, which is
  what every existing link gets: nobody fetched a preview for them.
- preview_fetched_at: when the page was read (NULL until a preview succeeded).

Both nullable, no default: adding them changes no existing row and needs no table
rewrite. The CHECK constraint is written by hand (autogenerate does not see it).
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "3f6c750ae2d8"
down_revision: Union[str, Sequence[str], None] = "c4115b8d6643"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("urls", sa.Column("preview_status", sa.String(length=20), nullable=True))
    op.add_column(
        "urls", sa.Column("preview_fetched_at", sa.DateTime(timezone=True), nullable=True)
    )
    # op.f(): the name is final as written (the model's naming convention gives the same)
    op.create_check_constraint(
        op.f("ck_urls_preview_status_valid"),
        "urls",
        "preview_status IN ('pending', 'ok', 'failed', 'skipped')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(op.f("ck_urls_preview_status_valid"), "urls", type_="check")
    op.drop_column("urls", "preview_fetched_at")
    op.drop_column("urls", "preview_status")
