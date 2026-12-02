"""merge the preview fields and the access-token denylist

Revision ID: ae8d50f55d0c
Revises: 3f6c750ae2d8, 5d2e8a1f9c3b
Create Date: 2026-12-02 19:14:34.185346

Module 9 (preview fields, 3f6c750ae2d8) and the Module 8 review fixes
(revoked_access_tokens, 5d2e8a1f9c3b) both start from c4115b8d6643, so Alembic
had two heads. This revision joins them into one; it changes no table. The two
migrations touch different tables, so their order does not matter.
"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "ae8d50f55d0c"
down_revision: Union[str, Sequence[str], None] = ("3f6c750ae2d8", "5d2e8a1f9c3b")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema (nothing to change: it only joins two branches)."""


def downgrade() -> None:
    """Downgrade schema (nothing to change: it only splits the two branches again)."""
