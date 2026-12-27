"""Record how a lead was sent, and let the team grant free access to one.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("quote_matches", sa.Column("source", sa.String(length=16), nullable=True))
    op.add_column(
        "quote_matches",
        sa.Column("free_access", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("quote_matches", "free_access")
    op.drop_column("quote_matches", "source")
