"""
Installer directory (public), direct enquiries, and the signed-in installer's own profile,
media, leads and enquiries.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    BearerTokenDep,
    CacheRefreshDep,
    ClientIpDep,
    CurrentUserDep,
    EmailQueueDep,
    GeocoderDep,
    InstallerDep,
    PageDep,
    PlatformSettingsDep,
    SessionDep,
    StorageDep,
    read_upload,
)
from app.core.enums import Service
from app.core.plans import capabilities_for
from app.core.rate_limit import rate_limit
from app.models import Installer, QuoteMatch
from app.schemas.auth import ClaimRequest
from app.schemas.common import Message, Paginated
from app.schemas.conversation import (
    ConversationDetail,
    ConversationStart,
    ConversationSummary,
    InstallerQuote,
    InstallerSummary,
    MessageCreate,
    MessageOut,
    OfferCreate,
    OfferOut,
)
from app.schemas.enquiry import Enquiry, EnquiryCreate
from app.schemas.installer import (
    InstallerCard,
    InstallerPreview,
    InstallerPreviewLink,
    InstallerProfile,
    InstallerPublic,
    InstallerUpdate,
    Photo,
)
from app.schemas.quote import Lead, LeadUpdate
from app.schemas.review import ReviewOut
from app.services import claims, conversations, dashboard, enquiries, installers, leads, reviews
from app.services.installer_search import (
    DEFAULT_DISTANCE_MILES,
    MAX_DISTANCE_MILES,
    SearchQuery,
    search,
)

router = APIRouter(prefix="/installers", tags=["installers"])

# Website cache tags to refresh when a business changes what the public sees (the same ones
# the team's edits refresh, see `_INSTALLER_PAGES` in the admin endpoints).
_PUBLIC_PAGES = ("installers", "locations")

_DEFAULT_SIMILAR = 4
_ENQUIRY_SENT = "Your request has been sent. We've emailed you a copy."


@router.get("/search", dependencies=[Depends(rate_limit("installer-search", "60/minute"))])
async def search_installers(
    session: SessionDep,
    geocoder: GeocoderDep,
    page: PageDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    company: Annotated[str | None, Query(max_length=120)] = None,
    location: Annotated[str | None, Query(max_length=80)] = None,
    service: Service | None = None,
    accreditation: Annotated[str | None, Query(max_length=40)] = None,
    distance: Annotated[int, Query(ge=1, le=MAX_DISTANCE_MILES)] = DEFAULT_DISTANCE_MILES,
) -> Paginated[InstallerCard]:
    """The /search/ page: best plan first, rotating hourly inside each plan.

    A postcode in `q` finds installers based within `distance` miles of it.
    """
    query = SearchQuery(
        text=(q or "").strip() or None,
        company=(company or "").strip() or None,
        location=(location or "").strip() or None,
        service=service,
        accreditation=(accreditation or "").strip().lower() or None,
        distance_miles=distance,
    )
    found, total = await search(session, query, geocoder, offset=page.offset, limit=page.page_size)
    return Paginated.build(
        [InstallerCard.from_installer(installer) for installer in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.get("")
async def list_installers(
    session: SessionDep,
    page: PageDep,
    location: Annotated[str | None, Query(max_length=80)] = None,
    featured: bool | None = None,
) -> Paginated[InstallerCard]:
    found, total = await installers.list_public(
        session, location_slug=location, featured=featured, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(
        [InstallerCard.from_installer(installer) for installer in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.get("/me")
async def get_own_profile(installer: InstallerDep) -> InstallerProfile:
    return InstallerProfile.from_installer(installer)


@router.patch("/me")
async def update_own_profile(
    data: InstallerUpdate,
    installer: InstallerDep,
    session: SessionDep,
    geocoder: GeocoderDep,
    refresh: CacheRefreshDep,
) -> InstallerProfile:
    updated = await installers.update_profile(session, installer, data, geocoder)
    refresh(*_PUBLIC_PAGES)
    return InstallerProfile.from_installer(updated)


@router.post("/me/logo")
async def upload_logo(
    installer: InstallerDep,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
    file: Annotated[UploadFile, File()],
) -> InstallerProfile:
    updated = await installers.set_logo(session, installer, await read_upload(file), storage)
    refresh(*_PUBLIC_PAGES)
    return InstallerProfile.from_installer(updated)


@router.post("/me/photos", status_code=status.HTTP_201_CREATED)
async def upload_photo(
    installer: InstallerDep,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
    file: Annotated[UploadFile, File()],
    alt: Annotated[str | None, Form(max_length=160)] = None,
) -> Photo:
    photo = await installers.add_photo(
        session, installer, await read_upload(file), (alt or "").strip() or None, storage
    )
    refresh(*_PUBLIC_PAGES)
    return Photo.model_validate(photo)


@router.delete("/me/photos/{photo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_photo(
    photo_id: uuid.UUID,
    installer: InstallerDep,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
) -> None:
    await installers.delete_photo(session, installer, photo_id, storage)
    refresh(*_PUBLIC_PAGES)


async def _lead_out(
    session: AsyncSession, installer: Installer, found: list[QuoteMatch], slots: int
) -> list[Lead]:
    """Leads as this installer may see them: the whole enquiry only with full lead access.

    `access` tells the dashboard what to offer: "open" (view and respond), "upgrade_required"
    (Free plan) or "full" (the request already has `slots` responding installers).
    """
    plan_access = capabilities_for(installer.plan).receives_leads
    progress = await leads.progress(session, installer, found)
    out: list[Lead] = []
    for match in found:
        # A request the team sent free of charge opens even on a Free plan.
        full_access = plan_access or match.free_access
        stats = progress.get(match.id)
        if stats is not None:
            stats = stats.model_copy(update={"slots_total": slots})
        full = full_access and match.responded_at is None and stats and stats.responders >= slots
        # A full enquiry is shared no further: the customer agreed to be contacted by the
        # installers who responded in time, so latecomers see the headline only.
        lead = Lead.from_match(match, full_access=full_access and not full)
        if full:
            lead = lead.model_copy(update={"access": "full"})
        out.append(lead.model_copy(update={"progress": stats}))
    return out


@router.get("/me/leads")
async def list_leads(
    installer: InstallerDep,
    session: SessionDep,
    page: PageDep,
    platform_settings: PlatformSettingsDep,
) -> Paginated[Lead]:
    found, total = await leads.list_for_installer(
        session, installer, offset=page.offset, limit=page.page_size
    )
    items = await _lead_out(
        session, installer, found, platform_settings.lead_matching.max_installers
    )
    return Paginated.build(items, total=total, page=page.page, page_size=page.page_size)


@router.get("/me/leads/{lead_id}")
async def get_lead(
    lead_id: uuid.UUID,
    installer: InstallerDep,
    session: SessionDep,
    platform_settings: PlatformSettingsDep,
) -> Lead:
    """One lead: the page the "View Enquiry & Respond" email opens."""
    lead = await leads.get_for_installer(session, installer, lead_id)
    slots = platform_settings.lead_matching.max_installers
    return (await _lead_out(session, installer, [lead], slots))[0]


@router.patch("/me/leads/{lead_id}")
async def update_lead(
    lead_id: uuid.UUID,
    data: LeadUpdate,
    installer: InstallerDep,
    session: SessionDep,
    emails: EmailQueueDep,
    platform_settings: PlatformSettingsDep,
) -> Lead:
    slots = platform_settings.lead_matching.max_installers
    lead, outbox = await leads.update_status(session, installer, lead_id, data.status, slots)
    emails.send(outbox)
    return (await _lead_out(session, installer, [lead], slots))[0]


@router.get("/me/enquiries")
async def list_enquiries(
    installer: InstallerDep, session: SessionDep, page: PageDep
) -> Paginated[Enquiry]:
    found, total = await enquiries.list_for_installer(
        session, installer, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(
        [Enquiry.for_installer(enquiry) for enquiry in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


# ---- In-app quotes and messages ---------------------------------------------------------


@router.get("/me/summary")
async def get_summary(installer: InstallerDep, session: SessionDep) -> InstallerSummary:
    """Headline numbers for the installer's dashboard."""
    return await dashboard.installer_summary(session, installer)


@router.get("/me/conversations")
async def list_conversations(
    installer: InstallerDep, session: SessionDep, page: PageDep, unread: bool = False
) -> Paginated[ConversationSummary]:
    found, total = await conversations.list_for_installer(
        session, installer, unread_only=unread, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(found, total=total, page=page.page, page_size=page.page_size)


@router.post("/me/conversations")
async def start_conversation(
    data: ConversationStart,
    installer: InstallerDep,
    session: SessionDep,
    platform_settings: PlatformSettingsDep,
) -> ConversationDetail:
    """Open the conversation for a lead or enquiry (returns the existing one if open)."""
    slots = platform_settings.lead_matching.max_installers
    conversation = await conversations.start(session, installer, data, slots)
    return await conversations.get_for_installer(session, installer, conversation.id)


@router.get("/me/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: uuid.UUID, installer: InstallerDep, session: SessionDep
) -> ConversationDetail:
    return await conversations.get_for_installer(session, installer, conversation_id)


@router.post(
    "/me/conversations/{conversation_id}/messages",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("installer-messages", "60/hour"))],
)
async def send_message(
    conversation_id: uuid.UUID,
    data: MessageCreate,
    installer: InstallerDep,
    user: CurrentUserDep,
    session: SessionDep,
    emails: EmailQueueDep,
    platform_settings: PlatformSettingsDep,
) -> MessageOut:
    message, outbox = await conversations.installer_message(
        session,
        installer,
        user,
        conversation_id,
        data.body,
        platform_settings.lead_matching.max_installers,
    )
    emails.send(outbox)
    return message


@router.post(
    "/me/conversations/{conversation_id}/quotes",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("installer-quotes", "30/hour"))],
)
async def send_quote(
    conversation_id: uuid.UUID,
    data: OfferCreate,
    installer: InstallerDep,
    user: CurrentUserDep,
    session: SessionDep,
    emails: EmailQueueDep,
    platform_settings: PlatformSettingsDep,
) -> OfferOut:
    """Send the homeowner a priced quote they can accept or decline."""
    offer, outbox = await conversations.send_offer(
        session,
        installer,
        user,
        conversation_id,
        data,
        platform_settings.lead_matching.max_installers,
    )
    emails.send(outbox)
    return offer


@router.get("/me/quotes")
async def list_quotes(
    installer: InstallerDep, session: SessionDep, page: PageDep
) -> Paginated[InstallerQuote]:
    found, total = await conversations.installer_offers(
        session, installer, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(
        [InstallerQuote.build(offer, conversation) for offer, conversation in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.post("/me/quotes/{offer_id}/withdraw")
async def withdraw_quote(
    offer_id: uuid.UUID, installer: InstallerDep, session: SessionDep
) -> OfferOut:
    return await conversations.withdraw_offer(session, installer, offer_id)


# ---- Public ---------------------------------------------------------------------------


@router.post(
    "/{slug}/claim",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(rate_limit("claim-request", "5/hour"))],
)
async def request_claim(
    slug: str, data: ClaimRequest, session: SessionDep, emails: EmailQueueDep
) -> Message:
    """ "Is this your business?": email a claim link to the address on file for the listing."""
    emails.send(await claims.request_claim(session, slug, data.email))
    return Message(
        message="Thanks. If the email matches our records for this business, we've sent you "
        "a link to claim the listing. Otherwise our team will be in touch."
    )


@router.post(
    "/{slug}/enquiries",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(rate_limit("enquiries", "10/hour"))],
)
async def send_enquiry(
    slug: str,
    data: EnquiryCreate,
    session: SessionDep,
    client_ip: ClientIpDep,
    emails: EmailQueueDep,
) -> Message:
    """The "Request a Quote" form on a profile.

    Pro and Premium installers receive the request themselves; requests to Free-plan
    installers go to the PickASparky team. Either way the customer is emailed a copy.
    """
    if not data.website:  # a filled honeypot gets the same answer, and nothing is stored
        emails.send(await enquiries.create(session, slug, data, client_ip))
    return Message(message=_ENQUIRY_SENT)


@router.get("/{slug}")
async def get_installer(slug: str, session: SessionDep) -> InstallerPublic:
    installer = await installers.get_public(session, slug)
    verified_avg, verified_count = await reviews.verified_summary(session, installer.id)
    return InstallerPublic.build(
        installer, verified_rating_avg=verified_avg, verified_count=verified_count
    )


@router.post("/{slug}/preview-link")
async def create_preview_link(
    slug: str, session: SessionDep, user: CurrentUserDep
) -> InstallerPreviewLink:
    """A short-lived link token to see a profile that is waiting for approval.

    For that business's own account and for the team. The website opens the profile page with it.
    """
    token, expires_in = await installers.create_preview_link(session, slug, user)
    return InstallerPreviewLink(token=token, expires_in=expires_in)


@router.get("/{slug}/preview")
async def get_installer_preview(
    slug: str, session: SessionDep, preview_token: BearerTokenDep
) -> InstallerPreview:
    """The profile page's data: public for an approved business, token-only before approval."""
    installer, preview = await installers.get_for_preview(session, slug, preview_token)
    verified_avg, verified_count = await reviews.verified_summary(session, installer.id)
    return InstallerPreview.build_preview(
        installer, verified_rating_avg=verified_avg, verified_count=verified_count, preview=preview
    )


@router.get("/{slug}/reviews")
async def list_installer_reviews(
    slug: str, session: SessionDep, page: PageDep
) -> Paginated[ReviewOut]:
    found, total = await reviews.list_for_installer(
        session, slug, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(
        [ReviewOut.model_validate(review) for review in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.get("/{slug}/similar")
async def list_similar_installers(
    slug: str,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=installers.MAX_SIMILAR)] = _DEFAULT_SIMILAR,
) -> list[InstallerCard]:
    similar = await installers.list_similar(session, slug, limit)
    return [InstallerCard.from_installer(installer) for installer in similar]
