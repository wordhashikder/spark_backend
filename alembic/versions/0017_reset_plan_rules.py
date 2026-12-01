"""One-time reset of what the Free, Pro and Premium plans allow.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The agreed rules of the three plans. A migration runs once per database (Alembic records
# it), so this resets them on the deploy that carries it and never again: edits made in the
# Dashboard afterwards are left alone. Only the "What the plan allows" settings and the order
# are set; names, taglines, benefit lists, prices, "Most popular" and "On sale" are not touched.
# `public_service_limit` None = every service is shown.
_RULES: dict[str, dict[str, bool | int | None]] = {
    "free": {
        "receives_leads": False,
        "accepts_direct_quotes": False,
        "full_public_profile": True,
        "shows_website_link": False,
        "public_service_limit": None,
        "max_gallery_photos": 4,
        "sort_rank": 0,
    },
    "pro": {
        "receives_leads": True,
        "accepts_direct_quotes": True,
        "full_public_profile": True,
        "shows_website_link": True,
        "public_service_limit": None,
        "max_gallery_photos": 24,
        "sort_rank": 1,
    },
    "premium": {
        "receives_leads": True,
        "accepts_direct_quotes": True,
        "full_public_profile": True,
        "shows_website_link": True,
        "public_service_limit": None,
        "max_gallery_photos": 100,
        "sort_rank": 2,
    },
}

_UPDATE = sa.text(
    "UPDATE plans SET receives_leads = :receives_leads,"
    " accepts_direct_quotes = :accepts_direct_quotes,"
    " full_public_profile = :full_public_profile,"
    " shows_website_link = :shows_website_link,"
    " public_service_limit = :public_service_limit,"
    " max_gallery_photos = :max_gallery_photos,"
    " sort_rank = :sort_rank"
    " WHERE key = :key"
)


def upgrade() -> None:
    bind = op.get_bind()
    for key, rules in _RULES.items():
        # A plan that does not exist in this database is simply skipped.
        bind.execute(_UPDATE, {"key": key, **rules})


def downgrade() -> None:
    # The values the plans held before are not kept, so there is nothing to restore.
    pass