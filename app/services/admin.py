"""
Back-office use cases: installers (moderation, adding, editing), reviews, quote requests
(progress, choosing installers for held requests) and the platform's configuration status.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import ColumnElement, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.core import security
from app.core.config import Settings
from app.core.enums import (
    InstallerSource,
    InstallerStatus,
    LeadSource,
    QuoteStatus,
    ReviewStatus,
    Role,
    SubscriptionStatus,
)
from app.core.exceptions import ConflictError, FieldValidationError, NotFoundError
from app.core.plans import capabilities_for, registry, sort_rank_expression
from app.models import (
    ContactMessage,
    Customer,
    Installer,
    InstallerAccreditation,
    InstallerPhoto,
    QuoteMatch,
    QuoteRequest,
    Review,
    User,
)
from app.models.base import utcnow
from app.schemas.admin import (
    AdminInstallerCreate,
    AdminInstallerUpdate,
    AdminReviewCreate,
    AdminReviewUpdate,
    PlatformStatus,
    QuoteCandidate,
)
from app.services import (
    accreditation_schemes,
    customers,
    lead_stats,
    locations,
    matching,
    profiles,
    reviews,
)
from app.services import email as emails
from app.services import installers as installer_service
from app.services import plans as plan_service
from app.services.email import Email
from app.services.geo import installer_covers_point, installer_distance_to
from app.services.geocoding import Geocoder
from app.services.storage import ImageStorage, discard_quietly, validate_image

_INSTALLER_DETAILS = (
    joinedload(Installer.user),
    joinedload(Installer.location),
    selectinload(Installer.accreditations),
    selectinload(Installer.photos),
)


async def list_installers(
    session: AsyncSession,
    *,
    status: InstallerStatus | None,
    offset: int,
    limit: int,
    search: str | None = None,
    source: InstallerSource | None = None,
    claimed: bool | None = None,
    plan: str | None = None,
) -> tuple[list[Installer], int]:
    filters: list[ColumnElement[bool]] = []
    if status:
        filters.append(Installer.status == status)
    if source:
        filters.append(Installer.source == source)
    if plan:
        filters.append(Installer.plan == plan)
    if claimed is not None:
        filters.append(Installer.user_id.is_not(None) if claimed else Installer.user_id.is_(None))
    if search and search.strip():
        pattern = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                Installer.business_name.ilike(pattern, escape="\\"),
                Installer.town.ilike(pattern, escape="\\"),
                Installer.base_postcode.ilike(pattern, escape="\\"),
                Installer.contact_email.ilike(pattern, escape="\\"),
                Installer.slug.ilike(pattern, escape="\\"),
            )
        )
    total = await session.scalar(select(func.count()).select_from(Installer).where(*filters))
    installers = await session.scalars(
        select(Installer)
        .where(*filters)
        .options(*_INSTALLER_DETAILS)
        # Premium first, then Pro, then Free; newest first within each plan.
        .order_by(
            sort_rank_expression(Installer.plan).desc(),
            Installer.created_at.desc(),
            Installer.id.desc(),
        )
        .offset(offset)
        .limit(limit)
    )
    return list(installers), total or 0


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def get_installer(session: AsyncSession, installer_id: uuid.UUID) -> Installer:
    installer = await session.scalar(
        select(Installer).where(Installer.id == installer_id).options(*_INSTALLER_DETAILS)
    )
    if installer is None:
        raise NotFoundError("Installer not found.")
    return installer


async def _get_installer(session: AsyncSession, installer_id: uuid.UUID) -> Installer:
    installer = await session.scalar(
        select(Installer)
        .where(Installer.id == installer_id)
        .options(*_INSTALLER_DETAILS)
        .with_for_update(of=Installer)
    )
    if installer is None:
        raise NotFoundError("Installer not found.")
    return installer


async def update_installer(
    session: AsyncSession,
    installer_id: uuid.UUID,
    data: AdminInstallerUpdate,
    geocoder: Geocoder,
) -> tuple[Installer, list[Email]]:
    """Change the fields sent; approving or rejecting emails the installer.

    A new postcode moves the listing's base (and its town page) like the installer's own
    profile edit does.
    """
    installer = await _get_installer(session, installer_id)
    outbox: list[Email] = []

    if data.status is not None and data.status is not installer.status:
        installer.status = data.status
        # Listings without an account have no one to tell.
        if data.status is InstallerStatus.APPROVED:
            installer.approved_at = utcnow()
            if installer.user is not None:
                outbox.append(emails.installer_approved(installer, installer.user.email))
        elif data.status is InstallerStatus.REJECTED and installer.user is not None:
            outbox.append(emails.installer_rejected(installer, installer.user.email))
    if data.plan is not None:
        await plan_service.require_assignable_plan(session, data.plan)
        installer.plan = data.plan
    if data.is_featured is not None:
        installer.is_featured = data.is_featured
    for field in (
        "contact_email",
        "contact_name",
        "description",
        "tagline",
        "website_url",
        "company_number",
    ):
        if field in data.model_fields_set:
            setattr(
                installer, field, getattr(data, field) or ("" if field == "contact_name" else None)
            )
    if "years_experience" in data.model_fields_set:
        installer.years_experience = data.years_experience
    if data.services is not None:
        installer.services = [service.value for service in data.services]
    if data.areas_covered is not None:
        installer.areas_covered = list(data.areas_covered)
    if data.accreditations is not None:
        await installer_service.require_offered_schemes(session, installer, data.accreditations)
        installer_service.replace_accreditations(installer, data.accreditations)
    if data.business_name is not None:
        installer.business_name = data.business_name
    if data.phone is not None:
        installer.phone = data.phone
    if data.coverage_radius_miles is not None:
        installer.coverage_radius_miles = data.coverage_radius_miles
    if data.base_postcode is not None and data.base_postcode != installer.base_postcode:
        await _place(session, installer, data.base_postcode, geocoder)

    await session.commit()
    return await get_installer(session, installer.id), outbox


async def create_installer(
    session: AsyncSession, data: AdminInstallerCreate, geocoder: Geocoder
) -> Installer:
    """A listing added by the team. It has no account: the business can claim it later."""
    if await find_duplicate(session, data.business_name, data.contact_email):
        raise FieldValidationError(
            {"business_name": "A listing with this name or email already exists."}
        )
    installer = await build_listing(session, data, geocoder)
    await session.commit()
    return await get_installer(session, installer.id)


async def find_duplicate(session: AsyncSession, business_name: str, email: str) -> bool:
    """A listing with this business name or email is already on the platform."""
    found = await session.scalar(
        select(Installer.id)
        .where(
            or_(
                func.lower(Installer.business_name) == business_name.lower(),
                func.lower(Installer.contact_email) == email.lower(),
            )
        )
        .limit(1)
    )
    return found is not None


async def build_listing(
    session: AsyncSession, data: AdminInstallerCreate, geocoder: Geocoder
) -> Installer:
    """Add (without committing) an unclaimed listing placed at its postcode."""
    await plan_service.require_assignable_plan(session, data.plan)
    await accreditation_schemes.require_offered(session, data.accreditations)
    installer = Installer(
        slug=await installer_service.unique_slug(session, data.business_name),
        business_name=data.business_name,
        contact_name=data.contact_name or "",
        contact_email=data.contact_email,
        phone=data.phone,
        description=data.description,
        coverage_radius_miles=data.coverage_radius_miles,
        services=[service.value for service in data.services],
        status=data.status,
        plan=data.plan,
        approved_at=utcnow() if data.status is InstallerStatus.APPROVED else None,
        source=InstallerSource.IMPORTED,
        accreditations=[
            InstallerAccreditation(scheme=scheme, verified=False)
            for scheme in dict.fromkeys(data.accreditations)
        ],
    )
    await _place(session, installer, data.base_postcode, geocoder)
    installer.areas_covered = []
    await profiles.fill_listing(session, installer)
    session.add(installer)
    await session.flush()
    return installer


async def _place(
    session: AsyncSession, installer: Installer, postcode: str, geocoder: Geocoder
) -> None:
    """Base the listing at a postcode: its coordinates, town and nearest town page."""
    place = await installer_service.geocode_or_field_error(geocoder, postcode, "base_postcode")
    location = await locations.nearest(session, place.latitude, place.longitude)
    installer.base_postcode = place.postcode
    installer.latitude = place.latitude
    installer.longitude = place.longitude
    installer.town = place.district or location.name
    installer.location = location


async def set_accreditation_verified(
    session: AsyncSession, installer_id: uuid.UUID, scheme: str, verified: bool
) -> Installer:
    installer = await _get_installer(session, installer_id)
    accreditation = next((item for item in installer.accreditations if item.scheme == scheme), None)
    if accreditation is None:
        raise NotFoundError("The installer does not list this accreditation.")
    accreditation.verified = verified
    await session.commit()
    return installer


async def list_reviews(
    session: AsyncSession, *, status: ReviewStatus | None, offset: int, limit: int
) -> tuple[list[Review], int]:
    filters = [Review.status == status] if status else []
    total = await session.scalar(select(func.count()).select_from(Review).where(*filters))
    found = await session.scalars(
        select(Review)
        .where(*filters)
        .options(joinedload(Review.installer))
        .order_by(Review.created_at.desc(), Review.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(found), total or 0


async def _get_review(session: AsyncSession, review_id: uuid.UUID) -> Review:
    review = await session.scalar(
        select(Review)
        .where(Review.id == review_id)
        .options(joinedload(Review.installer))
        .with_for_update(of=Review)
        .execution_options(populate_existing=True)
    )
    if review is None:
        raise NotFoundError("Review not found.")
    return review


async def _installer_exists(session: AsyncSession, installer_id: uuid.UUID) -> None:
    if await session.scalar(select(Installer.id).where(Installer.id == installer_id)) is None:
        raise FieldValidationError({"installer_id": "Choose an installer from the list."})


async def moderate_review(
    session: AsyncSession, review_id: uuid.UUID, data: AdminReviewUpdate
) -> Review:
    """Publish, reject or edit a review and bring the installers' rating summaries up to date.

    Moving a review to another installer updates both installers' ratings.
    """
    review = await _get_review(session, review_id)
    affected = {review.installer_id}
    if data.installer_id is not None and data.installer_id != review.installer_id:
        await _installer_exists(session, data.installer_id)
        review.installer_id = data.installer_id
        affected.add(data.installer_id)
    for name in ("rating", "title", "body", "author_name"):
        value = getattr(data, name)
        if value is not None:
            setattr(review, name, value)
    if "author_location" in data.model_fields_set:
        review.author_location = data.author_location
    if data.status is not None and data.status is not review.status:
        review.status = data.status
        if data.status is ReviewStatus.PUBLISHED and review.published_at is None:
            review.published_at = utcnow()
    await session.flush()
    for installer_id in affected:
        await reviews.recompute_rating(session, installer_id)
    await session.commit()
    return await _get_review(session, review_id)


async def create_review(session: AsyncSession, data: AdminReviewCreate) -> Review:
    """Add a review by hand. It is not marked "verified": no completed job backs it."""
    await _installer_exists(session, data.installer_id)
    review = Review(
        installer_id=data.installer_id,
        rating=data.rating,
        title=data.title,
        body=data.body,
        author_name=data.author_name,
        author_location=data.author_location,
        status=data.status,
        published_at=utcnow() if data.status is ReviewStatus.PUBLISHED else None,
    )
    session.add(review)
    await session.flush()
    await reviews.recompute_rating(session, data.installer_id)
    await session.commit()
    return await _get_review(session, review.id)


async def delete_review(session: AsyncSession, review_id: uuid.UUID) -> uuid.UUID:
    """Remove a review for good; returns its installer so the caller can refresh pages."""
    review = await _get_review(session, review_id)
    installer_id = review.installer_id
    await session.delete(review)
    await session.flush()
    await reviews.recompute_rating(session, installer_id)
    await session.commit()
    return installer_id


async def list_quotes(
    session: AsyncSession,
    *,
    offset: int,
    limit: int,
    status: QuoteStatus | None = None,
    stage: lead_stats.Stage | None = None,
    waiting: bool = False,
    archived: bool = False,
    search: str | None = None,
) -> tuple[list[tuple[QuoteRequest, int, int, int, str]], int]:
    """Quote requests, newest first, each with (installers matched, quotes sent, installers
    who responded, stage).

    The list shows the active requests; `archived` shows the archived ones instead.
    """
    filters: list[ColumnElement[bool]] = [_archived_filter(archived)]
    if status:
        filters.append(QuoteRequest.status == status)
    if stage:
        filters.append(lead_stats.stage_filter(stage))
    if waiting:
        filters.append(lead_stats.waiting_for_team())
    if search and search.strip():
        pattern = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                QuoteRequest.reference.ilike(pattern, escape="\\"),
                QuoteRequest.postcode.ilike(pattern, escape="\\"),
                QuoteRequest.email.ilike(pattern, escape="\\"),
                QuoteRequest.first_name.ilike(pattern, escape="\\"),
                QuoteRequest.district.ilike(pattern, escape="\\"),
            )
        )
    total = await session.scalar(select(func.count()).select_from(QuoteRequest).where(*filters))
    rows = await session.execute(
        select(
            QuoteRequest,
            lead_stats.installers_matched(),
            lead_stats.quotes_sent(),
            lead_stats.installers_responded(),
            lead_stats.stage(),
        )
        .where(*filters)
        .order_by(QuoteRequest.created_at.desc(), QuoteRequest.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [
        (quote, matched or 0, sent or 0, responded or 0, stage)
        for quote, matched, sent, responded, stage in rows
    ], (total or 0)


def _archived_filter(archived: bool) -> ColumnElement[bool]:
    column = QuoteRequest.archived_at
    return column.is_not(None) if archived else column.is_(None)


async def stage_counts(session: AsyncSession) -> dict[str, int]:
    """How many requests are at each stage (the Leads & Quotes filter chips).

    Archived requests are left out of every stage and counted on their own.
    """
    stages = (
        select(lead_stats.stage().label("stage"))
        .select_from(QuoteRequest)
        .where(_archived_filter(False))
        .subquery()
    )
    rows = await session.execute(select(stages.c.stage, func.count()).group_by(stages.c.stage))
    counts = {"open": 0, "awaiting": 0, "closed": 0}
    for stage, count in rows:
        counts[stage] = count
    counts["all"] = sum(counts.values())
    counts["held"] = (
        await session.scalar(
            select(func.count()).select_from(QuoteRequest).where(lead_stats.waiting_for_team())
        )
        or 0
    )
    counts["archived"] = (
        await session.scalar(
            select(func.count()).select_from(QuoteRequest).where(_archived_filter(True))
        )
        or 0
    )
    return counts


async def set_quote_archived(
    session: AsyncSession, quote_id: uuid.UUID, *, archived: bool
) -> QuoteRequest:
    """Archive a quote request (hide it from the lists, keep it) or restore it.

    Only the back-office view changes: installers' leads, the homeowner's account and the
    emails that go out are untouched. Doing it twice is harmless.
    """
    quote = await _get_quote(session, quote_id, lock=True)
    if archived and quote.archived_at is None:
        quote.archived_at = utcnow()
    elif not archived:
        quote.archived_at = None
    await session.commit()
    await session.refresh(quote)
    return quote


async def list_contact_messages(
    session: AsyncSession, *, offset: int, limit: int
) -> tuple[list[ContactMessage], int]:
    total = await session.scalar(select(func.count()).select_from(ContactMessage))
    messages = await session.scalars(
        select(ContactMessage)
        .order_by(ContactMessage.created_at.desc(), ContactMessage.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(messages), total or 0


async def quote_matches(session: AsyncSession, quote_id: uuid.UUID) -> list[QuoteMatch]:
    """The installers a quote request was sent to, with their progress."""
    if await session.get(QuoteRequest, quote_id) is None:
        raise NotFoundError("Quote request not found.")
    return list(
        await session.scalars(
            select(QuoteMatch)
            .where(QuoteMatch.quote_request_id == quote_id)
            .options(joinedload(QuoteMatch.installer))
            .order_by(QuoteMatch.created_at)
        )
    )


async def quote_candidates(
    session: AsyncSession, quote_id: uuid.UUID, search: str | None = None
) -> list[QuoteCandidate]:
    """Installers the team can send a request to: nearest first.

    First the approved installers with an account (the ones automatic matching uses); those
    whose coverage includes the address come first and the rest are listed by distance, so
    the team can widen the search for an area nobody covers. Then the approved listings
    nobody has claimed yet, with an email on file: the team can forward them a genuine
    enquiry, which they open free of charge once they claim the listing. `search` narrows
    both groups by business name, town, postcode or email.
    """
    quote = await _get_quote(session, quote_id)
    # Installers who already have it, and whether it opens free of charge for them.
    already: dict[uuid.UUID, bool] = dict(
        (
            await session.execute(
                select(QuoteMatch.installer_id, QuoteMatch.free_access).where(
                    QuoteMatch.quote_request_id == quote.id
                )
            )
        ).all()
    )
    filters: list[ColumnElement[bool]] = []
    if search and search.strip():
        pattern = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                Installer.business_name.ilike(pattern, escape="\\"),
                Installer.town.ilike(pattern, escape="\\"),
                Installer.base_postcode.ilike(pattern, escape="\\"),
                Installer.contact_email.ilike(pattern, escape="\\"),
            )
        )
    groups = (
        (list(matching.notifiable()), True),
        ([*matching.assignable(), Installer.user_id.is_(None)], False),
    )
    out: list[QuoteCandidate] = []
    for conditions, claimed in groups:
        if quote.latitude is not None and quote.longitude is not None:
            distance = installer_distance_to(quote.latitude, quote.longitude)
            covers = installer_covers_point(quote.latitude, quote.longitude)
            rows = await session.execute(
                select(Installer, distance, covers)
                .where(*conditions, *filters)
                .order_by(covers.desc(), distance, Installer.id)
                .limit(_CANDIDATES)
            )
            out += [
                _candidate(
                    installer, float(miles), bool(inside), already.get(installer.id), claimed
                )
                for installer, miles, inside in rows
            ]
        else:
            found = await session.scalars(
                select(Installer)
                .where(*conditions, *filters)
                .order_by(Installer.business_name)
                .limit(_CANDIDATES)
            )
            out += [
                _candidate(installer, None, False, already.get(installer.id), claimed)
                for installer in found
            ]
    return out


_CANDIDATES = 25


def _candidate(
    installer: Installer,
    miles: float | None,
    covers: bool,
    has_it: bool | None,
    claimed: bool,
) -> QuoteCandidate:
    """`has_it` is None when the request has not been sent to this installer, otherwise
    whether that lead opens free of charge for them."""
    includes_leads = capabilities_for(installer.plan).receives_leads
    return QuoteCandidate(
        claimed=claimed,
        # Sent already: say what really happened to it. Not sent yet: what sending would do.
        free_access=(not includes_leads) if has_it is None else has_it,
        locked=has_it is False and not includes_leads,
        id=installer.id,
        slug=installer.slug,
        business_name=installer.business_name,
        town=installer.town,
        plan=installer.plan,
        plan_name=registry.entry(installer.plan).name,
        rating_avg=None if installer.rating_avg is None else float(installer.rating_avg),
        review_count=installer.review_count,
        distance_miles=None if miles is None else round(miles, 1),
        covers_address=covers,
        already_matched=has_it is not None,
    )


async def assign_quote(
    session: AsyncSession,
    quote_id: uuid.UUID,
    installer_ids: Sequence[uuid.UUID],
    *,
    max_quotes: int,
) -> tuple[list[QuoteMatch], list[Email]]:
    """Send a request to installers the team picked (held or unmatched requests, or to add
    more). Each installer gets a new-lead email; the homeowner is told who.

    The team may pick any approved installer with an account, and any approved listing that
    nobody has claimed yet but that has an email on file. Where the plan does not include
    leads (a Free plan, or an unclaimed listing) the request is sent free of charge: that
    lead opens and can be answered without upgrading (`free_access`), and an unclaimed
    listing gets a link to claim its profile and accept the terms first. Automatic matching
    is not involved and never reaches these installers.

    Any number can be told: `max_quotes` only goes into the email, because the limit is on
    how many installers may respond, not on how many are notified."""
    quote = await _get_quote(session, quote_id, lock=True)
    already = set(
        await session.scalars(
            select(QuoteMatch.installer_id).where(QuoteMatch.quote_request_id == quote.id)
        )
    )
    wanted = [
        installer_id for installer_id in dict.fromkeys(installer_ids) if installer_id not in already
    ]
    if not wanted:
        raise ConflictError("These installers already have this request.", code="already_matched")
    found = list(
        await session.scalars(
            select(Installer)
            .where(Installer.id.in_(wanted), *matching.assignable())
            .options(joinedload(Installer.user))
        )
    )
    if len(found) != len(wanted):
        raise FieldValidationError(
            {
                "installer_ids": "Choose approved installers who have an account, or approved "
                "listings with an email address on file."
            }
        )
    added = [
        QuoteMatch(
            id=uuid.uuid7(),
            quote_request=quote,
            installer=installer,
            source=LeadSource.TEAM.value,
            free_access=not capabilities_for(installer.plan).receives_leads,
        )
        for installer in found
    ]
    session.add_all(added)
    quote.status = QuoteStatus.MATCHED
    link = None
    customer = await session.get(Customer, quote.customer_id) if quote.customer_id else None
    if customer is not None:
        link = customers.link_url(await customers.issue_link(session, customer))
    await session.commit()
    outbox: list[Email] = []
    for lead in added:
        installer = lead.installer
        if lead.free_access:
            outbox.append(_free_access_email(quote, installer, lead.id, max_quotes))
        elif installer.user is not None:
            outbox.append(
                emails.new_lead(quote, installer, installer.user.email, lead.id, max_quotes)
            )
    outbox.append(
        emails.quote_shared(quote, [installer.business_name for installer in found], link=link)
    )
    return await quote_matches(session, quote.id), outbox


def _free_access_email(
    quote: QuoteRequest, installer: Installer, lead_id: uuid.UUID, max_quotes: int
) -> Email:
    """The email for an enquiry the team sent free of charge: an installer with an account
    opens it in the Dashboard, an unclaimed listing gets a link to claim its profile first."""
    if installer.user is not None:
        return emails.new_lead_free_access(
            quote, installer, installer.user.email, lead_id, max_quotes
        )
    contact = installer.contact_email or ""
    return emails.new_lead_free_access(
        quote,
        installer,
        contact,
        lead_id,
        max_quotes,
        claim_token=security.create_listing_claim_token(installer.id, contact),
    )


async def get_quote(session: AsyncSession, quote_id: uuid.UUID) -> QuoteRequest:
    return await _get_quote(session, quote_id)


async def _get_quote(
    session: AsyncSession, quote_id: uuid.UUID, *, lock: bool = False
) -> QuoteRequest:
    statement = select(QuoteRequest).where(QuoteRequest.id == quote_id)
    if lock:
        statement = statement.with_for_update()
    quote = await session.scalar(statement)
    if quote is None:
        raise NotFoundError("Quote request not found.")
    return quote


def platform_status(settings: Settings) -> PlatformStatus:
    """What is configured on the server (never the secrets themselves)."""
    return PlatformStatus(
        environment=settings.environment,
        frontend_url=settings.frontend_url,
        dashboard_url=settings.dashboard_url,
        email_configured=settings.smtp_configured,
        image_uploads_configured=settings.cloudinary_configured,
        payments_configured=settings.stripe_configured,
        sms_configured=False,
        showcase_enabled=not settings.is_production,
    )


async def set_installer_logo(
    session: AsyncSession, installer_id: uuid.UUID, data: bytes, storage: ImageStorage
) -> Installer:
    installer = await _get_installer(session, installer_id)
    await installer_service.set_logo(session, installer, data, storage)
    return await get_installer(session, installer_id)


async def remove_installer_logo(
    session: AsyncSession, installer_id: uuid.UUID, storage: ImageStorage
) -> Installer:
    installer = await _get_installer(session, installer_id)
    previous = installer.logo_public_id
    installer.logo_url = None
    installer.logo_public_id = None
    await session.commit()
    if previous:
        await discard_quietly(storage, previous)
    return await get_installer(session, installer_id)


async def add_installer_photo(
    session: AsyncSession,
    installer_id: uuid.UUID,
    data: bytes,
    alt: str | None,
    storage: ImageStorage,
) -> Installer:
    """Add a gallery photo. The team is not held to the installer's plan limit."""
    installer = await _get_installer(session, installer_id)
    validate_image(data)
    stored = await storage.upload(data, folder="gallery")
    installer.photos.append(
        InstallerPhoto(
            url=stored.url,
            public_id=stored.public_id,
            alt=alt,
            position=max((photo.position for photo in installer.photos), default=-1) + 1,
        )
    )
    await session.commit()
    return await get_installer(session, installer_id)


async def delete_installer_photo(
    session: AsyncSession, installer_id: uuid.UUID, photo_id: uuid.UUID, storage: ImageStorage
) -> Installer:
    installer = await _get_installer(session, installer_id)
    await installer_service.delete_photo(session, installer, photo_id, storage)
    return await get_installer(session, installer_id)


async def delete_installer(
    session: AsyncSession, installer_id: uuid.UUID, storage: ImageStorage
) -> None:
    """Remove a listing for good, with its reviews, enquiries, quotes and messages.

    The installer's login goes with it. A business that is still paying is refused: cancel
    its subscription first so it is not billed for a listing that no longer exists.
    """
    installer = await _get_installer(session, installer_id)
    if installer.subscription_status in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE):
        raise ConflictError(
            "This installer has a live subscription. Cancel it in Stripe first, "
            "or set the listing to Suspended instead."
        )
    public_ids = [photo.public_id for photo in installer.photos if photo.public_id]
    if installer.logo_public_id:
        public_ids.append(installer.logo_public_id)
    user_id = installer.user_id
    await session.execute(delete(Installer).where(Installer.id == installer_id))
    if user_id is not None:
        await session.execute(delete(User).where(User.id == user_id, User.role == Role.INSTALLER))
    await session.commit()
    for public_id in public_ids:
        await discard_quietly(storage, public_id)
