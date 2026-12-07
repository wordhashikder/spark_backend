"""Seeing a profile that is waiting for approval: its owner and the team, by short-lived link."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.config import get_settings
from app.core.enums import InstallerStatus, Role
from tests.helpers import auth_headers, create_installer, create_user


async def _link(client: httpx.AsyncClient, slug: str, headers: dict[str, str]) -> httpx.Response:
    return await client.post(f"/api/v1/installers/{slug}/preview-link", headers=headers)


def _preview(client: httpx.AsyncClient, slug: str, token: str | None = None) -> object:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.get(f"/api/v1/installers/{slug}/preview", headers=headers)


async def test_owner_sees_their_pending_profile_through_a_link(
    client: httpx.AsyncClient, db: AsyncSession
):
    installer = await create_installer(db, "Fresh Sparks", status=InstallerStatus.PENDING)

    # Without a link the profile does not exist for the public, as before.
    assert (await client.get("/api/v1/installers/fresh-sparks")).status_code == 404
    assert (await _preview(client, "fresh-sparks")).status_code == 404

    created = await _link(client, "fresh-sparks", auth_headers(installer.user))
    assert created.status_code == 200
    assert created.json()["expires_in"] == 30 * 60

    shown = await _preview(client, "fresh-sparks", created.json()["token"])
    assert shown.status_code == 200
    body = shown.json()
    assert body["preview"] is True
    assert body["business_name"] == "Fresh Sparks"
    assert body["verified_review_count"] == 0

    # The public endpoints (directory, profile, search) still hide it.
    assert (await client.get("/api/v1/installers/fresh-sparks")).status_code == 404
    listing = (await client.get("/api/v1/installers")).json()
    assert listing["total"] == 0


async def test_team_can_preview_but_other_installers_and_customers_cannot(
    client: httpx.AsyncClient, db: AsyncSession
):
    await create_installer(db, "Fresh Sparks", status=InstallerStatus.PENDING)
    other = await create_installer(db, "Other Sparks")
    admin = await create_user(db, role=Role.ADMIN)

    assert (await _link(client, "fresh-sparks", auth_headers(admin))).status_code == 200
    # Another business gets the same "not found" a stranger would.
    assert (await _link(client, "fresh-sparks", auth_headers(other.user))).status_code == 404
    assert (await client.post("/api/v1/installers/fresh-sparks/preview-link")).status_code == 401


async def test_unclaimed_listing_can_only_be_previewed_by_the_team(
    client: httpx.AsyncClient, db: AsyncSession
):
    listing = await create_installer(db, "Added By Team", status=InstallerStatus.PENDING)
    listing.user_id = None
    await db.commit()
    someone = await create_installer(db, "Someone Else")
    admin = await create_user(db, role=Role.ADMIN)

    assert (await _link(client, "added-by-team", auth_headers(someone.user))).status_code == 404
    assert (await _link(client, "added-by-team", auth_headers(admin))).status_code == 200


async def test_link_only_opens_the_profile_it_was_made_for(
    client: httpx.AsyncClient, db: AsyncSession
):
    mine = await create_installer(db, "Fresh Sparks", status=InstallerStatus.PENDING)
    await create_installer(db, "Second Sparks", status=InstallerStatus.PENDING)

    token = (await _link(client, "fresh-sparks", auth_headers(mine.user))).json()["token"]
    assert (await _preview(client, "second-sparks", token)).status_code == 404
    assert (await _preview(client, "fresh-sparks", "not-a-token")).status_code == 404

    # A sign-in token is not a preview link, and a preview link is not a sign-in token.
    access, _ = security.create_access_token(mine.user.id, Role.INSTALLER)
    assert (await _preview(client, "fresh-sparks", access)).status_code == 404
    assert (
        await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    ).status_code == 401


async def test_expired_link_stops_working(client: httpx.AsyncClient, db: AsyncSession):
    installer = await create_installer(db, "Fresh Sparks", status=InstallerStatus.PENDING)
    now = datetime.now(UTC)
    expired = jwt.encode(
        {
            "ins": str(installer.id),
            "type": security.INSTALLER_PREVIEW_TOKEN_TYPE,
            "iat": now - timedelta(hours=1),
            "exp": now - timedelta(minutes=1),
        },
        get_settings().secret_key,
        algorithm=security.JWT_ALGORITHM,
    )
    assert (await _preview(client, "fresh-sparks", expired)).status_code == 404


async def test_rejected_and_suspended_profiles_have_no_preview(
    client: httpx.AsyncClient, db: AsyncSession
):
    rejected = await create_installer(db, "Rejected Ltd", status=InstallerStatus.REJECTED)
    suspended = await create_installer(db, "Suspended Ltd", status=InstallerStatus.SUSPENDED)

    assert (await _link(client, "rejected-ltd", auth_headers(rejected.user))).status_code == 404
    assert (await _link(client, "suspended-ltd", auth_headers(suspended.user))).status_code == 404
    token, _ = security.create_installer_preview_token(rejected.id)
    assert (await _preview(client, "rejected-ltd", token)).status_code == 404


async def test_approved_profile_is_public_and_not_marked_as_preview(
    client: httpx.AsyncClient, db: AsyncSession
):
    installer = await create_installer(db, "Live Sparks")

    shown = await _preview(client, "live-sparks")
    assert shown.status_code == 200
    assert shown.json()["preview"] is False
    # Nothing to preview once it is public.
    assert (await _link(client, "live-sparks", auth_headers(installer.user))).status_code == 404
    # A token for a profile that no longer needs one does no harm.
    token, _ = security.create_installer_preview_token(uuid.uuid4())
    assert (await _preview(client, "live-sparks", token)).json()["preview"] is False
