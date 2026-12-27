"""The team can send a request by hand to a Free installer or an unclaimed listing, free of
charge, without touching automatic matching or the plans."""

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import InstallerSource, InstallerStatus, QuoteStatus, Role, StaffRole
from app.models import Installer, QuoteMatch, QuoteRequest
from tests.helpers import (
    STOCKPORT,
    Fakes,
    Plan,
    auth_headers,
    create_installer,
    create_user,
    quote_payload,
)

ADMIN = "/api/v1/admin"
BASE = "/api/v1/installers/me"
OFFER = {
    "amount": "949.00",
    "includes_vat": True,
    "description": "Supply and fit a 7kW tethered charger, 10m cable run, testing and certificate.",
}
PASSWORD = "Another-s3cret-pass"


async def _owner(db: AsyncSession) -> dict[str, str]:
    user = await create_user(db, role=Role.ADMIN, staff_role=StaffRole.OWNER)
    return auth_headers(user)


async def _unclaimed(
    db: AsyncSession, name: str, *, email: str | None = "office@sparkbros.co.uk", **kwargs
) -> Installer:
    installer = await create_installer(db, name, plan=Plan.FREE, **kwargs)
    user = installer.user
    installer.user = None
    installer.source = InstallerSource.IMPORTED
    installer.contact_email = email
    await db.flush()
    await db.delete(user)
    await db.commit()
    return installer


async def _quote(client: httpx.AsyncClient, db: AsyncSession) -> QuoteRequest:
    await client.post("/api/v1/quotes", json=quote_payload())
    quote = await db.scalar(select(QuoteRequest))
    assert quote is not None
    return quote


async def _assign(client, quote, owner, *installers):
    return await client.post(
        f"{ADMIN}/quotes/{quote.id}/assign",
        json={"installer_ids": [str(i.id) for i in installers]},
        headers=owner,
    )


async def test_candidates_list_unclaimed_listings_with_an_email_in_their_own_group(
    client: httpx.AsyncClient, db: AsyncSession
):
    owner = await _owner(db)
    await create_installer(db, "Claimed Pro")
    await _unclaimed(db, "Spark Bros Electrical")
    await _unclaimed(db, "No Email Ltd", email=None)
    await _unclaimed(db, "Pending Listing", email="p@example.com")
    pending = await db.scalar(select(Installer).where(Installer.business_name == "Pending Listing"))
    pending.status = InstallerStatus.PENDING
    await db.commit()
    quote = await _quote(client, db)

    found = (await client.get(f"{ADMIN}/quotes/{quote.id}/candidates", headers=owner)).json()
    assert [(c["business_name"], c["claimed"]) for c in found] == [
        ("Claimed Pro", True),
        ("Spark Bros Electrical", False),
    ]
    assert found[1]["plan"] == Plan.FREE
    assert (found[0]["free_access"], found[1]["free_access"]) == (False, True)

    searched = (
        await client.get(
            f"{ADMIN}/quotes/{quote.id}/candidates", params={"search": "bros"}, headers=owner
        )
    ).json()
    assert [c["business_name"] for c in searched] == ["Spark Bros Electrical"]


async def test_unclaimed_listing_gets_a_claim_link_and_opens_the_enquiry_free_after_claiming(
    client: httpx.AsyncClient, db: AsyncSession, fakes: Fakes
):
    owner = await _owner(db)
    listing = await _unclaimed(db, "Spark Bros Electrical")
    quote = await _quote(client, db)
    # Automatic matching never reaches an unclaimed listing.
    assert not (await db.scalars(select(QuoteMatch))).all()
    assert quote.status == QuoteStatus.UNMATCHED

    response = await _assign(client, quote, owner, listing)
    assert response.status_code == 200, response.text
    sent = response.json()[0]
    assert (sent["source"], sent["free_access"], sent["claimed"]) == ("team", True, False)

    email = fakes.emails.of("new_lead_free_access")[-1]
    assert email.to == "office@sparkbros.co.uk"
    assert email.context["claim"] is True
    assert "customer" not in email.context
    assert "email" not in email.context
    assert fakes.emails.of("new_lead") == []

    # Claiming asks for the terms; then the enquiry is theirs to open and answer, free.
    token = fakes.emails.token_from("new_lead_free_access")
    refused = await client.post(
        "/api/v1/auth/claim", json={"token": token, "password": PASSWORD, "accept_terms": False}
    )
    assert refused.status_code == 422
    claimed = await client.post(
        "/api/v1/auth/claim", json={"token": token, "password": PASSWORD, "accept_terms": True}
    )
    assert claimed.status_code == 200, claimed.text
    login = await client.post(
        "/api/v1/auth/login", json={"email": "office@sparkbros.co.uk", "password": PASSWORD}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    lead = (await client.get(f"{BASE}/leads", headers=headers)).json()["items"][0]
    assert lead["access"] == "open"
    assert lead["complimentary"] is True
    assert lead["quote"]["charger_location"] is not None
    assert lead["quote"]["postcode"] == "M1 1AA"

    started = await client.post(
        f"{BASE}/conversations", json={"lead_id": lead["id"]}, headers=headers
    )
    assert started.status_code == 200, started.text
    sent_offer = await client.post(
        f"{BASE}/conversations/{started.json()['id']}/quotes", json=OFFER, headers=headers
    )
    assert sent_offer.status_code in (200, 201), sent_offer.text
    moved = await client.patch(
        f"{BASE}/leads/{lead['id']}", json={"status": "contacted"}, headers=headers
    )
    assert moved.status_code == 200, moved.text
    # Still the Free plan: nothing else was unlocked.
    me = (await client.get(f"{BASE}/summary", headers=headers)).json()
    assert me["plan"] == Plan.FREE
    assert me["receives_leads"] is False


async def test_free_installer_with_an_account_opens_only_the_request_the_team_sent(
    client: httpx.AsyncClient, db: AsyncSession, fakes: Fakes
):
    owner = await _owner(db)
    free = await create_installer(db, "Free Installer", plan=Plan.FREE)
    quote = await _quote(client, db)  # Free installers are notified but locked, as before
    automatic = await db.scalar(select(QuoteMatch).where(QuoteMatch.installer_id == free.id))
    assert (automatic.source, automatic.free_access) == ("area", False)
    headers = auth_headers(free.user)
    locked = (await client.get(f"{BASE}/leads/{automatic.id}", headers=headers)).json()
    assert locked["access"] == "upgrade_required"
    assert locked["complimentary"] is False

    # A second request, sent by hand to the same installer, is open.
    other = await create_installer(
        db, "Far Free", at=STOCKPORT, location="stockport", plan=Plan.FREE
    )
    await _assign(client, quote, owner, other)
    email = fakes.emails.of("new_lead_free_access")[-1]
    team_lead = await db.scalar(select(QuoteMatch).where(QuoteMatch.installer_id == other.id))
    assert email.to == other.user.email
    assert email.context["claim"] is False
    assert email.context["link"].endswith(f"/leads/{team_lead.id}")
    opened = (
        await client.get(f"{BASE}/leads/{team_lead.id}", headers=auth_headers(other.user))
    ).json()
    assert opened["access"] == "open"
    assert opened["complimentary"] is True

    # The locked one stays locked: free access belongs to that one request only.
    assert (
        await client.post(
            f"{BASE}/conversations", json={"lead_id": str(automatic.id)}, headers=headers
        )
    ).status_code == 403


async def test_paid_installer_added_by_the_team_gets_the_usual_email_and_no_free_flag(
    client: httpx.AsyncClient, db: AsyncSession, fakes: Fakes
):
    owner = await _owner(db)
    quote = await _quote(client, db)
    pro = await create_installer(db, "Far Pro", at=STOCKPORT, location="stockport", radius=2)
    response = await _assign(client, quote, owner, pro)
    assert response.status_code == 200, response.text
    assert (response.json()[0]["source"], response.json()[0]["free_access"]) == ("team", False)
    assert fakes.emails.of("new_lead")[-1].to == pro.user.email
    assert fakes.emails.of("new_lead_free_access") == []


async def test_team_cannot_send_to_listings_without_an_email_or_not_approved(
    client: httpx.AsyncClient, db: AsyncSession
):
    owner = await _owner(db)
    quote = await _quote(client, db)
    no_email = await _unclaimed(db, "No Email Ltd", email=None)
    refused = await _assign(client, quote, owner, no_email)
    assert refused.status_code == 422
    assert "installer_ids" in refused.json()["error"]["fields"]

    pending = await create_installer(db, "Pending One", status=InstallerStatus.PENDING)
    assert (await _assign(client, quote, owner, pending)).status_code == 422


async def test_how_each_lead_was_sent_is_recorded_for_the_team(
    client: httpx.AsyncClient, db: AsyncSession
):
    owner = await _owner(db)
    named = await create_installer(db, "Named Installer", at=STOCKPORT, location="stockport")
    await client.post("/api/v1/quotes", json=quote_payload(installer_slug=named.slug))
    quote = await db.scalar(select(QuoteRequest))
    matches = (await client.get(f"{ADMIN}/quotes/{quote.id}/matches", headers=owner)).json()
    assert [m["source"] for m in matches] == ["customer"]
