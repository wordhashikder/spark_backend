"""The one-time reset of the Free, Pro and Premium rules (migration 0017)."""

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Plan

BACKEND_DIR = Path(__file__).resolve().parent.parent

RULES = {
    "free": (False, False, True, False, None, 4, 0),
    "pro": (True, True, True, True, None, 24, 1),
    "premium": (True, True, True, True, None, 100, 2),
}


async def _rules(db: AsyncSession) -> dict[str, tuple]:
    plans = (await db.scalars(select(Plan))).all()
    return {
        plan.key: (
            plan.receives_leads,
            plan.accepts_direct_quotes,
            plan.full_public_profile,
            plan.shows_website_link,
            plan.public_service_limit,
            plan.max_gallery_photos,
            plan.sort_rank,
        )
        for plan in plans
    }


async def test_the_plans_hold_the_agreed_rules_after_the_migrations(db: AsyncSession):
    assert await _rules(db) == RULES


async def test_the_reset_runs_once_and_later_edits_survive_a_redeploy(db: AsyncSession):
    # The Dashboard changes Free after the reset: the website link is switched on again.
    await db.execute(update(Plan).where(Plan.key == "free").values(shows_website_link=True))
    await db.commit()

    # A redeploy runs `alembic upgrade head` again: nothing is left to apply.
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    await asyncio.to_thread(command.upgrade, config, "head")

    db.expire_all()
    assert (await _rules(db))["free"][3] is True