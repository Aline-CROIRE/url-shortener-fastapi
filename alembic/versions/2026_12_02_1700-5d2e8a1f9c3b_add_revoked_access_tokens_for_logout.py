"""add revoked_access_tokens for logout

Revision ID: 5d2e8a1f9c3b
Revises: c4115b8d6643
Create Date: 2026-12-02 17:00:00.000000

A denylist: POST /auth/logout/ writes the id (jti) of the device's access token
here, so that token is refused at once instead of working until it expires.
Rows live only until their token's own expiry. A new, empty table: nobody is
logged out by this migration. Downgrading drops it: tokens ended by a logout
would work again until they expire (at most ACCESS_TOKEN_MINUTES).
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "5d2e8a1f9c3b"
down_revision: Union[str, Sequence[str], None] = "c4115b8d6643"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "revoked_access_tokens",
        sa.Column("jti", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_revoked_access_tokens_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("jti", name=op.f("pk_revoked_access_tokens")),
    )
    op.create_index(
        op.f("ix_revoked_access_tokens_user_id"), "revoked_access_tokens", ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_revoked_access_tokens_expires_at"),
        "revoked_access_tokens",
        ["expires_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_revoked_access_tokens_expires_at"), table_name="revoked_access_tokens")
    op.drop_index(op.f("ix_revoked_access_tokens_user_id"), table_name="revoked_access_tokens")
    op.drop_table("revoked_access_tokens")
