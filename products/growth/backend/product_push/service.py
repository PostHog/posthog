"""State transitions and adoption detection for product push campaigns.

Adoption is ProductIntent-based for v1. Extension path: plug ClickHouse usage
counters (posthog/tasks/usage_report.py `get_teams_with_*_count_in_period`
helpers) as a second source inside `org_adopted_product` — its contract stays
fixed. We deliberately never create intents ourselves; that would corrupt the
intent metric.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import batched

from django.db import IntegrityError, transaction
from django.db.models import Exists, Max, OuterRef, Q, QuerySet

import structlog

from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.exceptions_capture import capture_exception
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.product_intent.product_intent import ACTIVATION_CHECK_PRODUCT_KEYS, ProductIntent
from posthog.ph_client import ph_scoped_capture

from products.growth.backend.models import ProductPushCampaign
from products.growth.backend.product_push.cadence import (
    COOLDOWN_DAYS,
    GRACE_PERIOD_DAYS,
    LOGIN_RECENCY_DAYS,
    campaign_ends_at,
    is_cooldown_over,
    is_grace_period_over,
    is_retry_eligible,
)
from products.growth.backend.product_push.selection import Selection, select_next_product
from products.growth.backend.product_push.surfaces import SURFACE_ADOPTION_CHECKS

logger = structlog.get_logger(__name__)

# Re-check a not-yet-activated intent's criterion at most this often. Matches the
# cadence of `calculate_product_activation`'s debounce.
ACTIVATION_RECHECK_STALENESS = timedelta(days=1)

# A sweep batch can hold tens of thousands of rows. The batch functions below load rows
# and flush campaign events per chunk of this size, so each query stays small and a crash
# loses the events of one chunk at most.
SWEEP_CHUNK_SIZE = 500

# What a custom product push campaign does when the organization is already running one.
ON_ACTIVE_SKIP = "skip"
ON_ACTIVE_QUEUE = "queue"
ON_ACTIVE_OVERRIDE = "override"
ON_ACTIVE_POLICIES = (ON_ACTIVE_SKIP, ON_ACTIVE_QUEUE, ON_ACTIVE_OVERRIDE)


@dataclass(frozen=True)
class AdoptionResult:
    signal: str  # "intent_activated" | "intent_created" | "surface_connected"
    team_id: int | None = None  # None for org-wide surfaces (Desktop, Slack, GitHub, Self-driving)


@dataclass(kw_only=True)
class CloseBatchResult:
    evaluated: int = 0
    adopted: int = 0
    skipped: int = 0


@frozen(frozen=False)  # counters accumulate while the batch is processed
class CustomProductPushBatchResult:
    orgs_processed: int = 0
    created: int = 0
    queued_behind_active: int = 0
    overrode_active: int = 0
    blocked_by_active: int = 0
    window_unreachable: int = 0
    already_pending: int = 0
    already_adopted: int = 0
    in_retry_cooldown: int = 0
    conflicts: int = 0
    would_create: int = 0  # dry-run only


@frozen(frozen=False)  # counters accumulate while the batch is processed
class StartBatchResult:
    orgs_processed: int = 0
    started: int = 0
    no_candidate: int = 0
    not_eligible: int = 0
    expired: int = 0
    conflicts: int = 0
    would_start: int = 0  # dry-run only


def org_adopted_product(organization_id: str, product_key: str, since: datetime) -> AdoptionResult | None:
    """Did any team in the org start using the product after `since`?"""
    surface_check = SURFACE_ADOPTION_CHECKS.get(product_key)
    if surface_check is not None:
        # A campaign only starts for an org that hasn't adopted the surface, so being adopted now
        # means it happened during the campaign — no per-org timestamp to compare against `since`.
        return AdoptionResult(signal="surface_connected") if surface_check(organization_id) else None

    intents = ProductIntent.objects.filter(team__organization_id=organization_id, product_type=product_key)

    if product_key not in ACTIVATION_CHECK_PRODUCT_KEYS:
        # No activation criterion exists — the strongest signal we have is that
        # someone showed intent during the campaign.
        created = intents.filter(created_at__gte=since).order_by("created_at").first()
        if created is not None:
            return AdoptionResult(signal="intent_created", team_id=created.team_id)
        return None

    # Proactively re-check stale intents: the Celery re-check path only fires when
    # someone re-registers intent, so without this a team that quietly meets the
    # criterion mid-campaign would never flip activated_at.
    stale_cutoff = datetime.now(UTC) - ACTIVATION_RECHECK_STALENESS
    stale_intents = intents.filter(activated_at__isnull=True).filter(
        Q(activation_last_checked_at__isnull=True) | Q(activation_last_checked_at__lt=stale_cutoff)
    )
    for intent in stale_intents:
        try:
            intent.check_and_update_activation()
        except Exception as e:
            capture_exception(e, {"team": "team-growth", "organization_id": organization_id})
            logger.exception("product_push_activation_recheck_failed", intent_id=intent.id)

    activated = intents.filter(activated_at__gte=since).order_by("activated_at").first()
    if activated is not None:
        return AdoptionResult(signal="intent_activated", team_id=activated.team_id)
    return None


def get_eligible_organization_queryset(now: datetime) -> QuerySet[Organization]:
    """Organizations that may start a campaign right now.

    A member logged in within LOGIN_RECENCY_DAYS and the org has no active campaign.
    The org is also past the signup grace period and out of the between-campaigns
    cooldown, or it holds a due dated TAM pin, which overrides grace and cooldown.
    """
    grace_cutoff = now - timedelta(days=GRACE_PERIOD_DAYS)
    cooldown_cutoff = now - timedelta(days=COOLDOWN_DAYS)
    login_cutoff = now - timedelta(days=LOGIN_RECENCY_DAYS)

    active = ProductPushCampaign.objects.filter(
        organization_id=OuterRef("id"), status=ProductPushCampaign.Status.ACTIVE
    )
    recently_ended = ProductPushCampaign.objects.filter(organization_id=OuterRef("id"), ended_at__gt=cooldown_cutoff)
    due_pin = ProductPushCampaign.objects.filter(
        organization_id=OuterRef("id"),
        status=ProductPushCampaign.Status.SCHEDULED,
        scheduled_for__isnull=False,
        scheduled_for__lte=now.date(),
    )

    recent_login = OrganizationMembership.objects.filter(
        organization_id=OuterRef("id"), user__last_login__gte=login_cutoff
    )

    return (
        Organization.objects.exclude(for_internal_metrics=True)
        .annotate(
            has_active=Exists(active),
            has_recent_end=Exists(recently_ended),
            has_due_pin=Exists(due_pin),
            has_recent_login=Exists(recent_login),
        )
        .filter(has_active=False, has_recent_login=True)
        .filter(Q(created_at__lte=grace_cutoff, has_recent_end=False) | Q(has_due_pin=True))
    )


def evaluate_and_close_campaign_batch(campaign_ids: list[str], now: datetime) -> CloseBatchResult:
    """Close active campaigns: adopted when the org started using the product,
    skipped when the window expired without adoption.

    Concurrent-safe: the status flip runs under SELECT FOR UPDATE SKIP LOCKED, so a
    parallel run closes each campaign (and emits its event) at most once.
    """
    result = CloseBatchResult()
    for chunk in batched(campaign_ids, SWEEP_CHUNK_SIZE, strict=False):
        _evaluate_and_close_campaign_chunk(list(chunk), now, result)
    return result


def _evaluate_and_close_campaign_chunk(campaign_ids: list[str], now: datetime, result: CloseBatchResult) -> None:
    closed: list[tuple[ProductPushCampaign, str]] = []

    campaigns = ProductPushCampaign.objects.filter(id__in=campaign_ids, status=ProductPushCampaign.Status.ACTIVE)

    for campaign in campaigns:
        if campaign.started_at is None:
            continue
        result.evaluated += 1

        # The adoption check reads (and may re-check/save) intents — keep it outside
        # the row lock below.
        adoption = org_adopted_product(str(campaign.organization_id), campaign.product_key, since=campaign.started_at)

        if adoption is not None:
            new_status = ProductPushCampaign.Status.ADOPTED
        elif campaign.ends_at is not None and now >= campaign.ends_at:
            new_status = ProductPushCampaign.Status.SKIPPED
        else:
            continue

        with transaction.atomic():
            locked = (
                ProductPushCampaign.objects.select_for_update(skip_locked=True)
                .filter(id=campaign.id, status=ProductPushCampaign.Status.ACTIVE)
                .first()
            )
            if locked is None:
                continue
            locked.status = new_status
            locked.ended_at = now
            if adoption is not None:
                locked.metadata = {
                    **(locked.metadata or {}),
                    "adoption_signal": adoption.signal,
                    "adoption_team_id": adoption.team_id,
                }
            locked.save(update_fields=["status", "ended_at", "metadata", "updated_at"])

        campaign.refresh_from_db(fields=["status", "ended_at", "metadata"])
        if new_status == ProductPushCampaign.Status.ADOPTED:
            result.adopted += 1
            closed.append((campaign, "adopted"))
        else:
            result.skipped += 1
            closed.append((campaign, "skipped"))
        logger.info(
            "product_push_campaign_closed",
            campaign_id=str(campaign.id),
            organization_id=str(campaign.organization_id),
            product_key=campaign.product_key,
            status=new_status,
        )

    _capture_campaign_events(closed)


def start_campaigns_for_org_batch(
    organization_ids: list[str], now: datetime, dry_run: bool = False
) -> StartBatchResult:
    """Start the next campaign for each eligible org in the batch.

    Eligibility is re-checked per org (the caller's eligible-set may be stale), and
    the one-active-per-org partial unique constraint makes concurrent starts
    idempotent. A due dated TAM pin bypasses grace and cooldown.
    """
    result = StartBatchResult()
    for chunk in batched(organization_ids, SWEEP_CHUNK_SIZE, strict=False):
        _start_campaigns_for_org_chunk(list(chunk), now, dry_run, result)
    return result


def _start_campaigns_for_org_chunk(
    organization_ids: list[str], now: datetime, dry_run: bool, result: StartBatchResult
) -> None:
    started: list[tuple[ProductPushCampaign, str]] = []

    organizations = Organization.objects.filter(id__in=organization_ids).only("id", "created_at", "customer_id")

    for organization in organizations:
        result.orgs_processed += 1

        selection = select_next_product(organization, now)
        if selection is None:
            result.no_candidate += 1
            continue

        if not _is_eligible_for_selection(organization, selection, now):
            result.not_eligible += 1
            continue

        # Last resort for a campaign whose window ran out before it could start.
        # Creation refuses the cases it can predict, but not what happens afterwards:
        # the org can pick up an automatic campaign, another pin can jump the queue,
        # or this sweep can be paused for a stretch. Retire the campaign rather than
        # show a push whose window has passed.
        scheduled = selection.scheduled_campaign
        if scheduled is not None and scheduled.ends_at is not None and now >= scheduled.ends_at:
            if not dry_run:
                cancel_campaigns([str(scheduled.id)], now)
            result.expired += 1
            continue

        if dry_run:
            result.would_start += 1
            logger.info(
                "product_push_campaign_would_start",
                organization_id=str(organization.id),
                product_key=selection.product_key,
                promotes_scheduled_row=selection.scheduled_campaign is not None,
            )
            continue

        campaign = _start_campaign(organization, selection, now)
        if campaign is None:
            result.conflicts += 1
            continue

        result.started += 1
        started.append((campaign, "started"))
        logger.info(
            "product_push_campaign_started",
            campaign_id=str(campaign.id),
            organization_id=str(organization.id),
            product_key=campaign.product_key,
            source=campaign.source,
        )

    _capture_campaign_events(started)


def create_custom_product_push_campaigns_for_org_batch(
    organization_ids: list[str],
    product_key: str,
    now: datetime,
    *,
    starts_on: date,
    ends_at: datetime,
    on_active_campaign: str,
    reason_text: str | None = None,
    skip_recently_pushed: bool = True,
    dry_run: bool = False,
) -> CustomProductPushBatchResult:
    """Create a custom product push campaign pushing one product to each org in the batch.

    The campaign lands as SCHEDULED with its own window: the daily sweep starts it
    on or after `starts_on` and closes it at `ends_at`, instead of applying the
    default campaign duration. Because the campaign is dated it also overrides the
    signup grace period and the between-campaigns cooldown.

    `on_active_campaign` decides what happens to an org that is already running a
    campaign — the caller must pick one, since none of the three is a safe default:
    `skip` writes nothing, `queue` starts the custom product push campaign once the running one
    closes, and `override` cancels the running one so the custom product push campaign starts on
    the next sweep.

    Re-running with the same org list is a no-op: an org that already holds a
    scheduled or active campaign for the product is counted and left alone.
    """
    if on_active_campaign not in ON_ACTIVE_POLICIES:
        raise ValueError(f"on_active_campaign must be one of {ON_ACTIVE_POLICIES}, got {on_active_campaign!r}")

    result = CustomProductPushBatchResult()
    created_rows: list[tuple[ProductPushCampaign, str]] = []

    organizations = Organization.objects.filter(id__in=organization_ids).only("id", "created_at")

    for organization in organizations:
        result.orgs_processed += 1

        history = list(
            ProductPushCampaign.objects.filter(organization=organization, product_key=product_key).values_list(
                "status", "ended_at"
            )
        )
        if any(
            status in (ProductPushCampaign.Status.SCHEDULED, ProductPushCampaign.Status.ACTIVE) for status, _ in history
        ):
            result.already_pending += 1
            continue
        if any(status == ProductPushCampaign.Status.ADOPTED for status, _ in history):
            result.already_adopted += 1
            continue
        if skip_recently_pushed and any(
            ended_at is not None and not is_retry_eligible(ended_at, now) for _, ended_at in history
        ):
            result.in_retry_cooldown += 1
            continue

        active = (
            ProductPushCampaign.objects.filter(organization=organization, status=ProductPushCampaign.Status.ACTIVE)
            .only("id", "ends_at")
            .first()
        )
        if active is not None and on_active_campaign == ON_ACTIVE_SKIP:
            result.blocked_by_active += 1
            logger.info(
                "custom_product_push_blocked_by_active",
                organization_id=str(organization.id),
                product_key=product_key,
                active_campaign_id=str(active.id),
            )
            continue

        # A queued campaign only starts once the running one closes, so a running
        # campaign planned to outlast the requested window leaves it no time to run.
        # Refuse the org instead of writing a campaign that expires unseen — the
        # operator can widen the window or override the running campaign.
        if (
            active is not None
            and on_active_campaign == ON_ACTIVE_QUEUE
            and (active.ends_at is None or active.ends_at >= ends_at)
        ):
            result.window_unreachable += 1
            logger.info(
                "custom_product_push_window_unreachable",
                organization_id=str(organization.id),
                product_key=product_key,
                active_campaign_id=str(active.id),
                active_ends_at=str(active.ends_at),
                ends_at=str(ends_at),
            )
            continue

        if dry_run:
            result.would_create += 1
            logger.info(
                "custom_product_push_would_create",
                organization_id=str(organization.id),
                product_key=product_key,
                starts_on=str(starts_on),
                ends_at=str(ends_at),
                on_active_campaign=on_active_campaign if active is not None else None,
            )
            continue

        campaign = _create_custom_product_push_campaign(
            organization,
            product_key,
            starts_on=starts_on,
            ends_at=ends_at,
            reason_text=reason_text,
        )
        if campaign is None:
            result.conflicts += 1
            continue

        if active is not None:
            # Cancelling skips a locked row, so an override can come back empty. The
            # custom push is then simply queued behind the running campaign, and the
            # run has to say so rather than report an override that did not happen.
            overrode = on_active_campaign == ON_ACTIVE_OVERRIDE and cancel_campaigns([str(active.id)], now) == 1
            if overrode:
                result.overrode_active += 1
            else:
                result.queued_behind_active += 1
                if on_active_campaign == ON_ACTIVE_OVERRIDE:
                    logger.warning(
                        "custom_product_push_override_skipped",
                        organization_id=str(organization.id),
                        product_key=product_key,
                        active_campaign_id=str(active.id),
                    )

        result.created += 1
        created_rows.append((campaign, "scheduled"))
        logger.info(
            "custom_product_push_created",
            campaign_id=str(campaign.id),
            organization_id=str(organization.id),
            product_key=product_key,
            starts_on=str(starts_on),
            ends_at=str(ends_at),
            on_active_campaign=on_active_campaign if active is not None else None,
        )

    _capture_campaign_events(created_rows)
    return result


def cancel_campaigns(campaign_ids: list[str], now: datetime) -> int:
    """Cancel SCHEDULED or ACTIVE campaigns (admin action). Returns the count cancelled."""
    cancelled: list[tuple[ProductPushCampaign, str]] = []
    with transaction.atomic():
        campaigns = list(
            ProductPushCampaign.objects.select_for_update(skip_locked=True).filter(
                id__in=campaign_ids,
                status__in=[ProductPushCampaign.Status.SCHEDULED, ProductPushCampaign.Status.ACTIVE],
            )
        )
        for campaign in campaigns:
            campaign.status = ProductPushCampaign.Status.CANCELLED
            campaign.ended_at = now
            campaign.save(update_fields=["status", "ended_at", "updated_at"])
            cancelled.append((campaign, "cancelled"))

    _capture_campaign_events(cancelled)
    return len(cancelled)


def _is_eligible_for_selection(organization: Organization, selection: Selection, now: datetime) -> bool:
    # One active campaign per org — nothing overrides this, not even a dated pin.
    if ProductPushCampaign.objects.filter(organization=organization, status=ProductPushCampaign.Status.ACTIVE).exists():
        return False

    # A due dated pin is an explicit TAM decision — it bypasses grace and cooldown.
    is_dated_pin = selection.scheduled_campaign is not None and selection.scheduled_campaign.scheduled_for is not None
    if is_dated_pin:
        return True

    if not is_grace_period_over(organization.created_at, now):
        return False

    last_ended_at = (
        ProductPushCampaign.objects.filter(organization=organization, ended_at__isnull=False)
        .order_by("-ended_at")
        .values_list("ended_at", flat=True)
        .first()
    )
    return is_cooldown_over(last_ended_at, now)


def _start_campaign(organization: Organization, selection: Selection, now: datetime) -> ProductPushCampaign | None:
    ends_at = campaign_ends_at(now)
    try:
        with transaction.atomic():
            if selection.scheduled_campaign is not None:
                campaign = (
                    ProductPushCampaign.objects.select_for_update(skip_locked=True)
                    .filter(id=selection.scheduled_campaign.id, status=ProductPushCampaign.Status.SCHEDULED)
                    .first()
                )
                if campaign is None:
                    return None
                campaign.status = ProductPushCampaign.Status.ACTIVE
                campaign.started_at = now
                # A custom product push campaign carries the window its operator asked for; only
                # fall back to the default duration when it has none.
                if campaign.ends_at is None:
                    campaign.ends_at = ends_at
                campaign.save(update_fields=["status", "started_at", "ends_at", "updated_at"])
                return campaign
            return ProductPushCampaign.objects.create(
                organization=organization,
                product_key=selection.product_key,
                status=ProductPushCampaign.Status.ACTIVE,
                started_at=now,
                ends_at=ends_at,
                source=ProductPushCampaign.Source.AUTO,
            )
    except IntegrityError:
        # Another worker started a campaign for this org concurrently — the partial
        # unique constraint makes this a no-op rather than a duplicate push.
        return None


def _create_custom_product_push_campaign(
    organization: Organization,
    product_key: str,
    *,
    starts_on: date,
    ends_at: datetime,
    reason_text: str | None,
) -> ProductPushCampaign | None:
    """Queue a custom product push campaign behind whatever the org already has scheduled."""
    try:
        with transaction.atomic():
            last_position = (
                ProductPushCampaign.objects.filter(
                    organization=organization, status=ProductPushCampaign.Status.SCHEDULED
                ).aggregate(last=Max("position"))["last"]
                or 0
            )
            return ProductPushCampaign.objects.create(
                organization=organization,
                product_key=product_key,
                status=ProductPushCampaign.Status.SCHEDULED,
                source=ProductPushCampaign.Source.TAM,
                position=last_position + 1,
                scheduled_for=starts_on,
                ends_at=ends_at,
                reason_text=reason_text,
            )
    except IntegrityError:
        # A concurrent run queued the same product for this org — the partial unique
        # constraint keeps the org on one pending push instead of two.
        return None


def _capture_campaign_events(campaign_events: list[tuple[ProductPushCampaign, str]]) -> None:
    """Emit one analytics event per transition, after the transactions committed.

    At-most-once: rows are already transitioned, so a crash before flush loses those
    events; the table is the source of truth. Per-row guard keeps one bad org from
    forfeiting the rest of the batch.
    """
    if not campaign_events:
        return

    # groups() reads only the org's pk and customer_id, so fetch those two columns for the orgs not
    # already attached, rather than joining full organization rows into every batch query.
    missing_org_ids = {
        campaign.organization_id
        for campaign, _ in campaign_events
        if not ProductPushCampaign.organization.is_cached(campaign)
    }
    if missing_org_ids:
        # The transitions already committed, so a failed lookup must not fail the caller; a campaign
        # left without its org falls back to the per-row guard below.
        try:
            organizations_by_id = {
                organization.id: organization
                for organization in Organization.objects.filter(id__in=missing_org_ids).only("id", "customer_id")
            }
        except Exception as e:
            capture_exception(e, {"team": "team-growth"})
            logger.exception("product_push_campaign_org_lookup_failed", organization_count=len(missing_org_ids))
            organizations_by_id = {}
        for campaign, _ in campaign_events:
            if campaign.organization_id in organizations_by_id:
                campaign.organization = organizations_by_id[campaign.organization_id]

    with ph_scoped_capture() as capture:
        for campaign, transition in campaign_events:
            try:
                properties = {
                    "campaign_id": str(campaign.id),
                    "product_key": campaign.product_key,
                    "source": campaign.source,
                    "adoption_signal": (campaign.metadata or {}).get("adoption_signal"),
                    "days_active": (
                        (campaign.ended_at - campaign.started_at).days
                        if campaign.ended_at and campaign.started_at
                        else None
                    ),
                }
                capture(
                    distinct_id=str(campaign.organization_id),
                    event=f"product push campaign {transition}",
                    properties={key: value for key, value in properties.items() if value is not None},
                    groups=groups(organization=campaign.organization),
                )
            except Exception as e:
                capture_exception(e, {"team": "team-growth", "campaign_id": str(campaign.id)})
                logger.exception("product_push_campaign_capture_failed", campaign_id=str(campaign.id))
