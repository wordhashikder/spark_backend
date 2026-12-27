"""
Back-office endpoints for the PickASparky team.

Every route checks the signed-in team member's staff role against the role matrix (see
`require_admin_access` and `app/core/permissions.py`). Changes that show on the public
website refresh its cached pages straight away (`CacheRefreshDep`).
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status

from app.api.deps import (
    AccessDep,
    BillingGatewayDep,
    CacheRefreshDep,
    EmailQueueDep,
    GeocoderDep,
    PageDep,
    PlatformSettingsDep,
    SessionDep,
    SettingsDep,
    StaffDep,
    StorageDep,
    read_upload,
    require_admin_access,
)
from app.core.enums import (
    BlogPostStatus,
    InstallerSource,
    InstallerStatus,
    QuoteStatus,
    ReviewStatus,
    StaffRole,
)
from app.core.exceptions import ForbiddenError
from app.schemas.accreditation import (
    AccreditationSchemeCreate,
    AccreditationSchemeUpdate,
    AdminAccreditationScheme,
)
from app.schemas.admin import (
    AccreditationVerification,
    AdminContactMessage,
    AdminCustomer,
    AdminInstaller,
    AdminInstallerCreate,
    AdminInstallerUpdate,
    AdminOverview,
    AdminQuote,
    AdminQuoteMatch,
    AdminReview,
    AdminReviewCreate,
    AdminReviewUpdate,
    AdminSettings,
    ImportReport,
    MediaUpload,
    NavCounts,
    QuoteAssign,
    QuoteCandidate,
    SearchResults,
    StageCounts,
    TeamMessageCreate,
)
from app.schemas.billing import AdminInvoice, InvoiceOut, PaymentsOverview, StripeSyncResult
from app.schemas.blog import AdminBlogPost, BlogPostCreate, BlogPostUpdate
from app.schemas.common import Message, Paginated
from app.schemas.content import ContentDocument, ContentRevision, ContentSummary, ContentUpdate
from app.schemas.conversation import ConversationDetail, ConversationSummary, MessageOut
from app.schemas.enquiry import AdminEnquiry
from app.schemas.location import AdminLocation, AdminLocationCreate, AdminLocationUpdate
from app.schemas.page import AdminPage, PageCreate, PagePreview, PageUpdate
from app.schemas.plan import AdminPlan, PlanChoice, PlanCreate, PlanUpdate
from app.schemas.team import (
    InviteCreate,
    RoleMatrix,
    RoleMatrixUpdate,
    TeamMember,
    TeamMemberUpdate,
)
from app.services import (
    accreditation_schemes,
    admin,
    billing,
    blog,
    claims,
    content,
    conversations,
    customers,
    enquiries,
    insights,
    installer_import,
    lead_stats,
    locations,
    pages,
    platform,
    team,
)
from app.services import plans as plan_service
from app.services.storage import validate_image

AltForm = Annotated[str | None, Form(max_length=160)]
SearchQuery = Annotated[str | None, Query(max_length=100)]

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin_access)])

# Website cache tags (see the website's `src/lib/api.ts`).
_INSTALLER_PAGES = ("installers", "locations")
_LOCATION_PAGES = ("locations",)


# ---- Overview, sidebar badges and global search -----------------------------------------


@router.get("/overview")
async def overview(
    session: SessionDep,
    platform_settings: PlatformSettingsDep,
    days: Annotated[int, Query(ge=7, le=365)] = 30,
) -> AdminOverview:
    return await insights.overview(
        session, days=days, max_installers=platform_settings.lead_matching.max_installers
    )


@router.get("/nav")
async def nav_counts(session: SessionDep, access: AccessDep) -> NavCounts:
    """Badges for the sidebar (only for the modules the member may use)."""
    return await insights.nav_counts(session, access)


@router.get("/search")
async def search(
    session: SessionDep, access: AccessDep, q: Annotated[str, Query(max_length=100)] = ""
) -> SearchResults:
    """Installers, leads, locations and conversations matching `q` (top bar search)."""
    return await insights.search(session, q, access)


# ---- Settings, team and roles -----------------------------------------------------------


@router.get("/settings")
async def get_settings(session: SessionDep, settings: SettingsDep) -> AdminSettings:
    return AdminSettings(
        settings=await platform.load(session, fresh=True),
        status=admin.platform_status(settings),
    )


@router.put("/settings")
async def save_settings(
    data: platform.PlatformSettingsUpdate,
    session: SessionDep,
    settings: SettingsDep,
    user: StaffDep,
    refresh: CacheRefreshDep,
) -> AdminSettings:
    saved = await platform.save(session, data, user)
    # The organisation's name and email appear on the website.
    refresh("content")
    return AdminSettings(settings=saved, status=admin.platform_status(settings))


@router.get("/roles")
async def role_matrix(session: SessionDep) -> RoleMatrix:
    return await team.matrix(session)


@router.put("/roles")
async def update_role_matrix(
    data: RoleMatrixUpdate, session: SessionDep, user: StaffDep
) -> RoleMatrix:
    """Change which modules each role may use (owners only; owners keep everything)."""
    return await team.update_matrix(session, user, data.access)


@router.get("/team")
async def list_team(session: SessionDep, user: StaffDep) -> list[TeamMember]:
    return await team.list_members(session, user)


@router.post("/team", status_code=status.HTTP_201_CREATED)
async def invite_member(
    data: InviteCreate, session: SessionDep, user: StaffDep, emails: EmailQueueDep
) -> TeamMember:
    """Invite someone to the team: they get an email link to set their password."""
    member, outbox = await team.invite(session, user, data)
    emails.send(outbox)
    return member


@router.patch("/team/{member_id}")
async def update_member(
    member_id: uuid.UUID, data: TeamMemberUpdate, session: SessionDep, user: StaffDep
) -> TeamMember:
    return await team.update_member(session, user, member_id, data)


@router.post("/team/{member_id}/resend", status_code=status.HTTP_202_ACCEPTED)
async def resend_invite(
    member_id: uuid.UUID, session: SessionDep, user: StaffDep, emails: EmailQueueDep
) -> TeamMember:
    member, outbox = await team.resend_invite(session, user, member_id)
    emails.send(outbox)
    return member


@router.delete("/team/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
async def withdraw_invite(member_id: uuid.UUID, session: SessionDep, user: StaffDep) -> None:
    """Withdraw an invitation nobody has accepted yet."""
    await team.remove_invite(session, user, member_id)


# ---- Website content ----------------------------------------------------------------------


@router.get("/content")
async def list_content(session: SessionDep) -> list[ContentSummary]:
    return await content.list_documents(session)


@router.get("/content/{key}", response_model_by_alias=True)
async def get_content(key: str, session: SessionDep) -> ContentDocument:
    return await content.get_for_editing(session, key)


@router.put("/content/{key}")
async def save_content(
    key: str, data: ContentUpdate, session: SessionDep, user: StaffDep, refresh: CacheRefreshDep
) -> ContentDocument:
    """Publish the page's content; the website shows it within seconds."""
    saved = await content.save(session, key, data.content, user)
    refresh(*content.cache_tags(key))
    return saved


@router.delete("/content/{key}")
async def reset_content(
    key: str, session: SessionDep, user: StaffDep, refresh: CacheRefreshDep
) -> ContentDocument:
    """Back to the original wording (the edited version stays in the history)."""
    restored = await content.reset(session, key, user)
    refresh(*content.cache_tags(key))
    return restored


@router.get("/content/{key}/revisions")
async def list_content_revisions(key: str, session: SessionDep) -> list[ContentRevision]:
    return await content.revisions(session, key)


@router.post("/content/{key}/revisions/{revision_id}/restore")
async def restore_content_revision(
    key: str,
    revision_id: uuid.UUID,
    session: SessionDep,
    user: StaffDep,
    refresh: CacheRefreshDep,
) -> ContentDocument:
    restored = await content.restore(session, key, revision_id, user)
    refresh(*content.cache_tags(key))
    return restored


@router.post("/media", status_code=status.HTTP_201_CREATED)
async def upload_media(storage: StorageDep, file: Annotated[UploadFile, File()]) -> MediaUpload:
    """Upload an image for page content (JPEG, PNG or WebP, 5 MB); returns its URL."""
    data = await read_upload(file)
    validate_image(data)
    stored = await storage.upload(data, folder="content")
    return MediaUpload(url=stored.url)


# ---- Installers ---------------------------------------------------------------------------


@router.get("/installers")
async def list_installers(
    session: SessionDep,
    page: PageDep,
    status: InstallerStatus | None = None,
    source: InstallerSource | None = None,
    plan: Annotated[str | None, Query(max_length=40)] = None,
    claimed: bool | None = None,
    q: SearchQuery = None,
) -> Paginated[AdminInstaller]:
    found, total = await admin.list_installers(
        session,
        status=status,
        source=source,
        plan=plan,
        claimed=claimed,
        search=q,
        offset=page.offset,
        limit=page.page_size,
    )
    return Paginated.build(
        [AdminInstaller.from_installer(installer) for installer in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.get("/installers/plan-options")
async def installer_plan_options(session: SessionDep) -> list[PlanChoice]:
    """Every plan an installer can be given or filtered by (for the Installers screen)."""
    return [
        PlanChoice(key=p.key, name=p.name, is_active=p.is_active, is_default=p.is_default)
        for p in await plan_service.list_plans(session)
    ]


@router.post("/installers", status_code=status.HTTP_201_CREATED)
async def create_installer(
    data: AdminInstallerCreate,
    session: SessionDep,
    geocoder: GeocoderDep,
    refresh: CacheRefreshDep,
) -> AdminInstaller:
    """Add a listing. It has no account until the business claims it."""
    installer = await admin.create_installer(session, data, geocoder)
    refresh(*_INSTALLER_PAGES)
    return AdminInstaller.from_installer(installer)


@router.post("/installers/import")
async def import_installers(
    session: SessionDep,
    geocoder: GeocoderDep,
    refresh: CacheRefreshDep,
    file: Annotated[UploadFile, File()],
    dry_run: Annotated[bool, Form()] = True,
) -> ImportReport:
    """Add listings from a CSV file. `dry_run` (the default) checks without saving."""
    report = await installer_import.import_csv(
        session, await file.read(installer_import.MAX_BYTES + 1), geocoder, dry_run=dry_run
    )
    if not dry_run and report.created:
        refresh(*_INSTALLER_PAGES)
    return report


@router.get("/installers/{installer_id}")
async def get_installer(installer_id: uuid.UUID, session: SessionDep) -> AdminInstaller:
    return AdminInstaller.from_installer(await admin.get_installer(session, installer_id))


@router.post("/installers/{installer_id}/claim-invite", status_code=status.HTTP_202_ACCEPTED)
async def send_claim_invite(
    installer_id: uuid.UUID, session: SessionDep, emails: EmailQueueDep
) -> Message:
    """Email an unclaimed listing the link to claim it (to the email on file)."""
    installer = await admin.get_installer(session, installer_id)
    emails.send(await claims.invite(session, installer))
    return Message(message=f"Claim invitation sent to {installer.contact_email}.")


@router.patch("/installers/{installer_id}")
async def update_installer(
    installer_id: uuid.UUID,
    data: AdminInstallerUpdate,
    session: SessionDep,
    emails: EmailQueueDep,
    geocoder: GeocoderDep,
    refresh: CacheRefreshDep,
) -> AdminInstaller:
    installer, outbox = await admin.update_installer(session, installer_id, data, geocoder)
    emails.send(outbox)
    refresh(*_INSTALLER_PAGES)
    return AdminInstaller.from_installer(installer)


@router.delete("/installers/{installer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_installer(
    installer_id: uuid.UUID,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
    user: StaffDep,
) -> None:
    """Remove a listing and everything attached to it (reviews, enquiries, conversations).

    Permanent, so only owners and managers may do it (Support can suspend instead).
    """
    if user.staff_role not in (StaffRole.OWNER, StaffRole.MANAGER):
        raise ForbiddenError("Only owners and managers can delete an installer.")
    await admin.delete_installer(session, installer_id, storage)
    refresh(*_INSTALLER_PAGES, "reviews")


@router.post("/installers/{installer_id}/logo")
async def upload_installer_logo(
    installer_id: uuid.UUID,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
    file: Annotated[UploadFile, File()],
) -> AdminInstaller:
    installer = await admin.set_installer_logo(
        session, installer_id, await read_upload(file), storage
    )
    refresh("installers")
    return AdminInstaller.from_installer(installer)


@router.delete("/installers/{installer_id}/logo")
async def delete_installer_logo(
    installer_id: uuid.UUID, session: SessionDep, storage: StorageDep, refresh: CacheRefreshDep
) -> AdminInstaller:
    installer = await admin.remove_installer_logo(session, installer_id, storage)
    refresh("installers")
    return AdminInstaller.from_installer(installer)


@router.post("/installers/{installer_id}/photos", status_code=status.HTTP_201_CREATED)
async def upload_installer_photo(
    installer_id: uuid.UUID,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
    file: Annotated[UploadFile, File()],
    alt: AltForm = None,
) -> AdminInstaller:
    installer = await admin.add_installer_photo(
        session, installer_id, await read_upload(file), (alt or "").strip() or None, storage
    )
    refresh("installers")
    return AdminInstaller.from_installer(installer)


@router.delete("/installers/{installer_id}/photos/{photo_id}")
async def delete_installer_photo(
    installer_id: uuid.UUID,
    photo_id: uuid.UUID,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
) -> AdminInstaller:
    installer = await admin.delete_installer_photo(session, installer_id, photo_id, storage)
    refresh("installers")
    return AdminInstaller.from_installer(installer)


@router.patch("/installers/{installer_id}/accreditations/{scheme}")
async def verify_accreditation(
    installer_id: uuid.UUID,
    scheme: str,
    data: AccreditationVerification,
    session: SessionDep,
    refresh: CacheRefreshDep,
) -> AdminInstaller:
    installer = await admin.set_accreditation_verified(session, installer_id, scheme, data.verified)
    refresh("installers")
    return AdminInstaller.from_installer(installer)


# ---- Reviews ------------------------------------------------------------------------------


@router.get("/reviews")
async def list_reviews(
    session: SessionDep, page: PageDep, status: ReviewStatus | None = None
) -> Paginated[AdminReview]:
    found, total = await admin.list_reviews(
        session, status=status, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(
        [AdminReview.from_review(review) for review in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.post("/reviews", status_code=status.HTTP_201_CREATED)
async def create_review(
    data: AdminReviewCreate, session: SessionDep, refresh: CacheRefreshDep
) -> AdminReview:
    """Add a review by hand (published unless `status` says otherwise)."""
    review = await admin.create_review(session, data)
    refresh("reviews", "installers")
    return AdminReview.from_review(review)


@router.patch("/reviews/{review_id}")
async def moderate_review(
    review_id: uuid.UUID, data: AdminReviewUpdate, session: SessionDep, refresh: CacheRefreshDep
) -> AdminReview:
    """Publish, reject or edit a review."""
    review = await admin.moderate_review(session, review_id, data)
    refresh("reviews", "installers")
    return AdminReview.from_review(review)


@router.delete("/reviews/{review_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_review(
    review_id: uuid.UUID, session: SessionDep, refresh: CacheRefreshDep
) -> None:
    await admin.delete_review(session, review_id)
    refresh("reviews", "installers")


# ---- Leads & quotes -----------------------------------------------------------------------


@router.get("/quotes")
async def list_quotes(
    session: SessionDep,
    page: PageDep,
    platform_settings: PlatformSettingsDep,
    status: QuoteStatus | None = None,
    stage: lead_stats.Stage | None = None,
    waiting: bool = False,
    archived: bool = False,
    q: SearchQuery = None,
) -> Paginated[AdminQuote]:
    found, total = await admin.list_quotes(
        session,
        status=status,
        stage=stage,
        waiting=waiting,
        archived=archived,
        search=q,
        offset=page.offset,
        limit=page.page_size,
    )
    return Paginated.build(
        [
            AdminQuote.model_validate(quote).model_copy(
                update={
                    "installers_matched": matched,
                    "quotes_sent": sent,
                    "installers_responded": responded,
                    "stage": stage,
                    "max_installers": platform_settings.lead_matching.max_installers,
                }
            )
            for quote, matched, sent, responded, stage in found
        ],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.get("/quotes/stages")
async def quote_stages(session: SessionDep) -> StageCounts:
    """How many requests are open, awaiting a decision, closed, or held for the team."""
    return StageCounts(**await admin.stage_counts(session))


@router.get("/quotes/{quote_id}")
async def get_quote(
    quote_id: uuid.UUID, session: SessionDep, platform_settings: PlatformSettingsDep
) -> AdminQuote:
    """One quote request with its progress (opened from search or a notification)."""
    quote = await admin.get_quote(session, quote_id)
    matched, sent, responded, stage = (await insights.quote_progress(session, [quote.id]))[quote.id]
    return AdminQuote.model_validate(quote).model_copy(
        update={
            "installers_matched": matched,
            "quotes_sent": sent,
            "installers_responded": responded,
            "stage": stage,
            "max_installers": platform_settings.lead_matching.max_installers,
        }
    )


@router.post("/quotes/{quote_id}/archive")
async def archive_quote(
    quote_id: uuid.UUID, session: SessionDep, platform_settings: PlatformSettingsDep
) -> AdminQuote:
    """Hide a quote request from the lists and counts but keep it (it can be restored)."""
    await admin.set_quote_archived(session, quote_id, archived=True)
    return await get_quote(quote_id, session, platform_settings)


@router.post("/quotes/{quote_id}/restore")
async def restore_quote(
    quote_id: uuid.UUID, session: SessionDep, platform_settings: PlatformSettingsDep
) -> AdminQuote:
    """Bring an archived quote request back into the lists."""
    await admin.set_quote_archived(session, quote_id, archived=False)
    return await get_quote(quote_id, session, platform_settings)


@router.get("/quotes/{quote_id}/matches")
async def list_quote_matches(quote_id: uuid.UUID, session: SessionDep) -> list[AdminQuoteMatch]:
    """The installers a quote request was sent to, and how far each has got."""
    return [
        AdminQuoteMatch.from_match(match) for match in await admin.quote_matches(session, quote_id)
    ]


@router.get("/quotes/{quote_id}/candidates")
async def list_quote_candidates(
    quote_id: uuid.UUID,
    session: SessionDep,
    search: str | None = Query(default=None, max_length=80),
) -> list[QuoteCandidate]:
    """Installers the request could go to, those covering the address first."""
    return await admin.quote_candidates(session, quote_id, search)


@router.post("/quotes/{quote_id}/assign")
async def assign_quote(
    quote_id: uuid.UUID,
    data: QuoteAssign,
    session: SessionDep,
    emails: EmailQueueDep,
    platform_settings: PlatformSettingsDep,
) -> list[AdminQuoteMatch]:
    """Send the request to the chosen installers; they and the homeowner are emailed."""
    matches, outbox = await admin.assign_quote(
        session,
        quote_id,
        data.installer_ids,
        max_quotes=platform_settings.lead_matching.max_installers,
    )
    emails.send(outbox)
    return [AdminQuoteMatch.from_match(match) for match in matches]


@router.get("/enquiries")
async def list_enquiries(
    session: SessionDep, page: PageDep, archived: bool = False
) -> Paginated[AdminEnquiry]:
    """Direct requests sent to installers from their profile pages (or the archived ones)."""
    found, total = await enquiries.list_all(
        session, offset=page.offset, limit=page.page_size, archived=archived
    )
    return Paginated.build(
        [AdminEnquiry.from_enquiry(enquiry) for enquiry in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.post("/enquiries/{enquiry_id}/archive")
async def archive_enquiry(enquiry_id: uuid.UUID, session: SessionDep) -> AdminEnquiry:
    """Hide an enquiry from the list but keep it (it can be restored)."""
    return AdminEnquiry.from_enquiry(
        await enquiries.set_archived(session, enquiry_id, archived=True)
    )


@router.post("/enquiries/{enquiry_id}/restore")
async def restore_enquiry(enquiry_id: uuid.UUID, session: SessionDep) -> AdminEnquiry:
    """Bring an archived enquiry back into the list."""
    return AdminEnquiry.from_enquiry(
        await enquiries.set_archived(session, enquiry_id, archived=False)
    )


# ---- Messages -----------------------------------------------------------------------------


@router.get("/conversations")
async def list_conversations(
    session: SessionDep,
    page: PageDep,
    installer_id: uuid.UUID | None = None,
    kind: Literal["lead", "enquiry"] | None = None,
    q: SearchQuery = None,
) -> Paginated[ConversationSummary]:
    """Every conversation between installers and homeowners, latest activity first."""
    found, total = await conversations.list_all(
        session,
        installer_id=installer_id,
        kind=kind,
        search=q,
        offset=page.offset,
        limit=page.page_size,
    )
    return Paginated.build(found, total=total, page=page.page, page_size=page.page_size)


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: uuid.UUID, session: SessionDep) -> ConversationDetail:
    """A conversation's full history, quotes included."""
    return await conversations.get_any(session, conversation_id)


@router.post("/conversations/{conversation_id}/messages", status_code=status.HTTP_201_CREATED)
async def send_team_message(
    conversation_id: uuid.UUID,
    data: TeamMessageCreate,
    session: SessionDep,
    user: StaffDep,
    emails: EmailQueueDep,
) -> MessageOut:
    """Write into the conversation as the PickASparky team; both sides are emailed."""
    message, outbox = await conversations.team_message(session, user, conversation_id, data.body)
    emails.send(outbox)
    return message


@router.get("/contact-messages")
async def list_contact_messages(
    session: SessionDep, page: PageDep
) -> Paginated[AdminContactMessage]:
    found, total = await admin.list_contact_messages(
        session, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(
        [AdminContactMessage.model_validate(message) for message in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


# ---- SEO & locations ----------------------------------------------------------------------


@router.get("/locations")
async def list_locations(session: SessionDep) -> list[AdminLocation]:
    return [
        AdminLocation.model_validate(location).model_copy(update={"installer_count": count})
        for location, count in await locations.list_all_with_counts(session)
    ]


@router.post("/locations", status_code=status.HTTP_201_CREATED)
async def create_location(
    data: AdminLocationCreate,
    session: SessionDep,
    geocoder: GeocoderDep,
    refresh: CacheRefreshDep,
) -> AdminLocation:
    """Add a town page (a draft unless `is_published`)."""
    location = await locations.create(session, data, geocoder)
    if location.is_published:
        refresh(*_LOCATION_PAGES)
    return AdminLocation.model_validate(location)


@router.patch("/locations/{slug}")
async def update_location(
    slug: str,
    data: AdminLocationUpdate,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
) -> AdminLocation:
    """Edit the page: heading, text, search snippet, photo, address (drafts) or publish it."""
    location = await locations.update_content(session, slug, data, storage)
    refresh(*_LOCATION_PAGES)
    return AdminLocation.model_validate(location)


@router.delete("/locations/{slug}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_location(
    slug: str, session: SessionDep, storage: StorageDep, refresh: CacheRefreshDep
) -> None:
    """Delete a draft page that has no installers."""
    await locations.delete(session, slug, storage)
    refresh(*_LOCATION_PAGES)


@router.post("/locations/{slug}/image")
async def upload_location_image(
    slug: str,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
    file: Annotated[UploadFile, File()],
    alt: AltForm = None,
    credit: AltForm = None,
) -> AdminLocation:
    """Upload the photo shown under "Powering a greener {town}" (JPEG, PNG or WebP, 5 MB)."""
    location = await locations.set_image(
        session,
        slug,
        await read_upload(file),
        storage,
        alt=(alt or "").strip() or None,
        credit=(credit or "").strip() or None,
    )
    refresh(*_LOCATION_PAGES)
    return AdminLocation.model_validate(location)


@router.delete("/locations/{slug}/image")
async def delete_location_image(
    slug: str, session: SessionDep, storage: StorageDep, refresh: CacheRefreshDep
) -> AdminLocation:
    """Remove the photo; the page shows its generated local map instead."""
    location = await locations.remove_image(session, slug, storage)
    refresh(*_LOCATION_PAGES)
    return AdminLocation.model_validate(location)


# ---- Blog ---------------------------------------------------------------------------------


@router.get("/blog/posts")
async def list_blog_posts(
    session: SessionDep, page: PageDep, status: BlogPostStatus | None = None
) -> Paginated[AdminBlogPost]:
    found, total = await blog.list_all(
        session, status=status, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(
        [AdminBlogPost.model_validate(post) for post in found],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


@router.post("/blog/posts", status_code=status.HTTP_201_CREATED)
async def create_blog_post(
    data: BlogPostCreate, session: SessionDep, refresh: CacheRefreshDep
) -> AdminBlogPost:
    post = await blog.create(session, data)
    refresh("blog")
    return AdminBlogPost.model_validate(post)


@router.get("/blog/posts/{post_id}")
async def get_blog_post(post_id: uuid.UUID, session: SessionDep) -> AdminBlogPost:
    return AdminBlogPost.model_validate(await blog.get(session, post_id))


@router.patch("/blog/posts/{post_id}")
async def update_blog_post(
    post_id: uuid.UUID,
    data: BlogPostUpdate,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
) -> AdminBlogPost:
    post = await blog.update(session, post_id, data, storage)
    refresh("blog")
    return AdminBlogPost.model_validate(post)


@router.delete("/blog/posts/{post_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_blog_post(
    post_id: uuid.UUID, session: SessionDep, storage: StorageDep, refresh: CacheRefreshDep
) -> None:
    await blog.delete(session, post_id, storage)
    refresh("blog")


@router.post("/blog/posts/{post_id}/cover")
async def upload_blog_cover(
    post_id: uuid.UUID,
    session: SessionDep,
    storage: StorageDep,
    refresh: CacheRefreshDep,
    file: Annotated[UploadFile, File()],
    alt: AltForm = None,
) -> AdminBlogPost:
    """Upload the cover image (JPEG, PNG or WebP, 5 MB); it replaces the current one."""
    post = await blog.set_cover(
        session, post_id, await read_upload(file), (alt or "").strip() or None, storage
    )
    refresh("blog")
    return AdminBlogPost.model_validate(post)


@router.delete("/blog/posts/{post_id}/cover")
async def delete_blog_cover(
    post_id: uuid.UUID, session: SessionDep, storage: StorageDep, refresh: CacheRefreshDep
) -> AdminBlogPost:
    post = await blog.remove_cover(session, post_id, storage)
    refresh("blog")
    return AdminBlogPost.model_validate(post)


# ---- Pages --------------------------------------------------------------------------------


@router.get("/pages")
async def list_pages(session: SessionDep) -> list[AdminPage]:
    return await pages.list_all(session)


@router.post("/pages", status_code=status.HTTP_201_CREATED)
async def create_page(data: PageCreate, session: SessionDep, refresh: CacheRefreshDep) -> AdminPage:
    page = await pages.create(session, data)
    refresh("pages")
    return page


@router.get("/pages/{page_id}")
async def get_page(page_id: uuid.UUID, session: SessionDep) -> AdminPage:
    return await pages.get(session, page_id)


@router.patch("/pages/{page_id}")
async def update_page(
    page_id: uuid.UUID, data: PageUpdate, session: SessionDep, refresh: CacheRefreshDep
) -> AdminPage:
    page = await pages.update(session, page_id, data)
    # An accreditation's page also decides whether its card on installer profiles links to
    # it (`href` comes with the schemes), so that list is refreshed with the page.
    refresh("pages", *(("accreditation-schemes",) if page.scheme_key else ()))
    return page


@router.delete("/pages/{page_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_page(page_id: uuid.UUID, session: SessionDep, refresh: CacheRefreshDep) -> None:
    await pages.delete(session, page_id)
    refresh("pages")


@router.post("/pages/{page_id}/preview")
async def preview_page(page_id: uuid.UUID, session: SessionDep) -> PagePreview:
    """A 30-minute link token to see the page (draft or not) on the website."""
    token, expires_in = await pages.preview(session, page_id)
    return PagePreview(token=token, expires_in=expires_in)


# ---- Accreditation schemes ---------------------------------------------------------------

_SCHEME_TAGS = ("accreditation-schemes", "installers", "pages")


@router.get("/accreditation-schemes")
async def list_accreditation_schemes(session: SessionDep) -> list[AdminAccreditationScheme]:
    return await accreditation_schemes.list_admin(session)


@router.post("/accreditation-schemes", status_code=status.HTTP_201_CREATED)
async def create_accreditation_scheme(
    data: AccreditationSchemeCreate, session: SessionDep, refresh: CacheRefreshDep
) -> AdminAccreditationScheme:
    scheme = await accreditation_schemes.create(session, data)
    refresh(*_SCHEME_TAGS)
    return await _admin_scheme(session, scheme.key)


@router.patch("/accreditation-schemes/{key}")
async def update_accreditation_scheme(
    key: str, data: AccreditationSchemeUpdate, session: SessionDep, refresh: CacheRefreshDep
) -> AdminAccreditationScheme:
    await accreditation_schemes.update(session, key, data)
    refresh(*_SCHEME_TAGS)
    return await _admin_scheme(session, key)


@router.delete("/accreditation-schemes/{key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_accreditation_scheme(
    key: str, session: SessionDep, refresh: CacheRefreshDep
) -> None:
    await accreditation_schemes.delete(session, key)
    refresh(*_SCHEME_TAGS)


async def _admin_scheme(session: SessionDep, key: str) -> AdminAccreditationScheme:
    return next(item for item in await accreditation_schemes.list_admin(session) if item.key == key)


# ---- Customers ------------------------------------------------------------------------


@router.get("/customers")
async def list_customers(
    session: SessionDep, page: PageDep, q: SearchQuery = None
) -> Paginated[AdminCustomer]:
    items, total = await customers.admin_list(
        session, search=q, offset=page.offset, limit=page.page_size
    )
    return Paginated.build(items, total=total, page=page.page, page_size=page.page_size)


@router.post("/customers/{customer_id}/magic-link", status_code=status.HTTP_202_ACCEPTED)
async def send_customer_link(
    customer_id: uuid.UUID, session: SessionDep, emails: EmailQueueDep
) -> Message:
    """Email the homeowner a fresh sign-in link (for when they cannot find the first)."""
    emails.send(await customers.admin_send_link(session, customer_id))
    return Message(message="Sign-in link sent.")


@router.delete("/customers/{customer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_customer(customer_id: uuid.UUID, session: SessionDep) -> None:
    """Erase a customer record on request. Their quote requests stay as lead history."""
    await customers.erase(session, await customers.admin_get(session, customer_id))


# ---- Plans & billing ------------------------------------------------------------------------


async def _admin_plan(session: SessionDep, key: str) -> AdminPlan:
    plan = await plan_service.get_plan(session, key)
    counts = await plan_service.usage_counts(session)
    installers, subscriptions = counts.get(key, (0, 0))
    return AdminPlan.from_plan(plan, installers=installers, subscriptions=subscriptions)


@router.get("/plans")
async def list_plans(session: SessionDep) -> list[AdminPlan]:
    """Every plan, archived ones included, with how many installers are on each."""
    counts = await plan_service.usage_counts(session)
    return [
        AdminPlan.from_plan(
            plan,
            installers=counts.get(plan.key, (0, 0))[0],
            subscriptions=counts.get(plan.key, (0, 0))[1],
        )
        for plan in await plan_service.list_plans(session)
    ]


@router.post("/plans", status_code=status.HTTP_201_CREATED)
async def create_plan(
    data: PlanCreate, session: SessionDep, gateway: BillingGatewayDep, refresh: CacheRefreshDep
) -> AdminPlan:
    """Add a plan. A price creates the matching product and price in Stripe."""
    plan = await plan_service.create_plan(session, data, gateway)
    refresh("plans")
    return await _admin_plan(session, plan.key)


@router.post("/plans/sync-stripe")
async def sync_plans_with_stripe(
    session: SessionDep, gateway: BillingGatewayDep, refresh: CacheRefreshDep
) -> StripeSyncResult:
    """Create in Stripe whatever is missing (products and prices of plans saved earlier)."""
    updated = await plan_service.sync_all(session, gateway)
    refresh("plans")
    return StripeSyncResult(plans_updated=updated)


@router.patch("/plans/{key}")
async def update_plan(
    key: str,
    data: PlanUpdate,
    session: SessionDep,
    gateway: BillingGatewayDep,
    refresh: CacheRefreshDep,
) -> AdminPlan:
    """Edit a plan. A new price applies to new subscribers; current ones keep theirs."""
    await plan_service.update_plan(session, key, data, gateway)
    refresh("plans", "installers", "locations")
    return await _admin_plan(session, key)


@router.delete("/plans/{key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_plan(
    key: str, session: SessionDep, gateway: BillingGatewayDep, refresh: CacheRefreshDep
) -> None:
    """Delete a plan nobody is on. Archive it instead to retire one that is in use."""
    await plan_service.delete_plan(session, key, gateway)
    refresh("plans")


@router.get("/payments/overview")
async def payments_overview(session: SessionDep) -> PaymentsOverview:
    return await billing.payments_overview(session)


@router.get("/payments")
async def list_payments(
    session: SessionDep,
    page: PageDep,
    status: Annotated[str | None, Query(max_length=20)] = None,
    installer_id: uuid.UUID | None = None,
    q: SearchQuery = None,
) -> Paginated[AdminInvoice]:
    """Every installer's invoices, newest first."""
    rows, total = await billing.list_all_invoices(
        session,
        status=status,
        search=q,
        installer_id=installer_id,
        offset=page.offset,
        limit=page.page_size,
    )
    return Paginated.build(
        [
            AdminInvoice(
                **InvoiceOut.from_invoice(row.invoice).model_dump(),
                installer_id=str(row.invoice.installer_id),
                business_name=row.business_name,
            )
            for row in rows
        ],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )
