"""The Leads & Quotes list counts responses out of the places a request has, and the
"Send to more installers" list says truthfully which installers get it free of charge."""

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import Role, StaffRole
from app.models import Installer, QuoteMatch, QuoteRequest
from tests.helpers import (
    STOCKPORT,
    Plan,
    auth_headers,
    create_installer,
    create_user,
    quote_payload,
)

ADMIN = "/api/v1/admin"
BASE = "/api/v1/installers/me"


async def _owner(db: AsyncSession) -> dict[str, str]:
    user = await create_user(db, role=Role.ADMIN, staff_role=StaffRole.OWNER)
    return auth_headers(user)


async def _respond(client: httpx.AsyncClient, db: AsyncSession, installer: Installer) -> None:
    lead = await db.scalar(select(QuoteMatch).where(QuoteMatch.installer_id == installer.id))
    started = await client.post(
        f"{BASE}/conversations",
        json={"lead_id": str(lead.id)},
        headers=auth_headers(installer.user),
    )
    assert started.status_code == 200, started.text
    sent = await client.post(
        f"{BASE}/conversations/{started.json()['id']}/messages",
        json={"body": "Hello, when suits for a survey?"},
        headers=auth_headers(installer.user),
    )
    assert sent.status_code == 201, sent.text


async def test_list_counts_installers_who_responded_out_of_the_places_not_installers_told(
    client: httpx.AsyncClient, db: AsyncSession
):
    owner = await _owner(db)
    told = [await create_installer(db, f"Pro {n}") for n in range(1, 5)]
    await client.post("/api/v1/quotes", json=quote_payload())
    quote = await db.scalar(select(QuoteRequest))

    row = (await client.get(f"{ADMIN}/quotes", headers=owner)).json()["items"][0]
    assert (row["installers_matched"], row["installers_responded"]) == (4, 0)
    assert row["max_installers"] == 5

    await _respond(client, db, told[0])
    await _respond(client, db, told[1])
    row = (await client.get(f"{ADMIN}/quotes", headers=owner)).json()["items"][0]
    assert (row["installers_matched"], row["installers_responded"]) == (4, 2)
    assert row["max_installers"] == 5  # the places a request has, whatever number was told
    one = (await client.get(f"{ADMIN}/quotes/{quote.id}", headers=owner)).json()
    assert (one["installers_responded"], one["max_installers"]) == (2, 5)

    overview = (await client.get(f"{ADMIN}/overview", headers=owner)).json()
    recent = overview["recent_leads"][0]
    assert (recent["installers_responded"], recent["max_installers"]) == (2, 5)


async def test_only_the_first_five_installers_to_respond_can_take_a_place(
    client: httpx.AsyncClient, db: AsyncSession
):
    owner = await _owner(db)
    told = [await create_installer(db, f"Pro {n}") for n in range(1, 8)]
    await client.post("/api/v1/quotes", json=quote_payload())
    for installer in told[:5]:
        await _respond(client, db, installer)
    late = await db.scalar(select(QuoteMatch).where(QuoteMatch.installer_id == told[5].id))
    refused = await client.post(
        f"{BASE}/conversations",
        json={"lead_id": str(late.id)},
        headers=auth_headers(told[5].user),
    )
    assert refused.status_code == 409

    row = (await client.get(f"{ADMIN}/quotes", headers=owner)).json()["items"][0]
    assert (row["installers_matched"], row["installers_responded"]) == (7, 5)


async def test_free_of_charge_is_only_claimed_for_what_really_opens_free(
    client: httpx.AsyncClient, db: AsyncSession
):
    owner = await _owner(db)
    by_area = await create_installer(db, "Free By Area", plan=Plan.FREE)
    paid = await create_installer(db, "Paid By Area", plan=Plan.PRO)
    await client.post("/api/v1/quotes", json=quote_payload())
    quote = await db.scalar(select(QuoteRequest))
    far_free = await create_installer(
        db, "Far Free", at=STOCKPORT, location="stockport", plan=Plan.FREE
    )

    def flags(candidates):
        return {
            c["business_name"]: (c["already_matched"], c["free_access"], c["locked"])
            for c in candidates
        }

    found = flags((await client.get(f"{ADMIN}/quotes/{quote.id}/candidates", headers=owner)).json())
    # Already sent by area: the Free installer's lead is locked, so it is not "free of charge".
    assert found["Free By Area"] == (True, False, True)
    assert found["Paid By Area"] == (True, False, False)
    # Not sent yet: sending by hand would open it free of charge.
    assert found["Far Free"] == (False, True, False)

    sent = await client.post(
        f"{ADMIN}/quotes/{quote.id}/assign",
        json={"installer_ids": [str(far_free.id)]},
        headers=owner,
    )
    assert sent.status_code == 200, sent.text
    found = flags((await client.get(f"{ADMIN}/quotes/{quote.id}/candidates", headers=owner)).json())
    # Sent by hand: it really is free of charge for them now.
    assert found["Far Free"] == (True, True, False)
    assert found["Free By Area"] == (True, False, True)
    assert by_area.id != paid.id
