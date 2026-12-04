"""add idempotency keys

Revision ID: 7b3d9e2a4c11
Revises: ae8d50f55d0c
Create Date: 2026-12-04 09:00:00.000000

Module 9, Phase 9a: POST /api/v1/urls accepts an Idempotency-Key header. A row here
says "this user's request with this key already created that URL", so a retried
request gets the same URL back instead of a second one.

- Primary key (owner_id, key): keys belong to one user; the lookup is one index read.
- request_hash: sha256 of the first request's body (same key + other body = refused).
- url_id: the URL the first request created; deleting it deletes the key too.
- created_at: keys live 24 hours; indexed for the nightly clean-up.

A new, empty table: no existing row changes.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "7b3d9e2a4c11"
down_revision: Union[str, Sequence[str], None] = "ae8d50f55d0c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "idempotency_keys",
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("url_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_idempotency_keys_owner_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["url_id"],
            ["urls.id"],
            name=op.f("fk_idempotency_keys_url_id_urls"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("owner_id", "key", name=op.f("pk_idempotency_keys")),
    )
    op.create_index(
        op.f("ix_idempotency_keys_created_at"), "idempotency_keys", ["created_at"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_idempotency_keys_created_at"), table_name="idempotency_keys")
    op.drop_table("idempotency_keys")
