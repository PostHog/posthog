import time
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta
from itertools import batched

from django.conf import settings
from django.db import close_old_connections
from django.db.models import Count, Exists, OuterRef, QuerySet
from django.utils import timezone

import structlog
import posthoganalytics
from prometheus_client import Gauge
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.clickhouse.client.execute import KillSwitchLevel, get_kill_switch_level
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.dataclasses import frozen
from posthog.email import EmailMessage, is_email_available
from posthog.exceptions_capture import capture_exception
from posthog.metrics import pushed_metrics_registry
from posthog.models import Team
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_notification_lock import GovernedSetting, notification_locks_for_users
from posthog.models.user import User
from posthog.sync import database_sync_to_async
from posthog.tasks.email import NotificationSetting, NotificationSettingType, should_send_notification
from posthog.temporal.common.digest import OrgBatchPageResult, paginate_index, paginate_keyset
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.user_permissions import UserPermissions

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.web_analytics.backend import weekly_digest
from products.web_analytics.backend.models import WebAnalyticsVisit
from products.web_analytics.backend.recap import recap_url_for_team
from products.web_analytics.backend.temporal.weekly_digest.types import (
    WA_DIGEST_EMAIL_UNAVAILABLE_TYPE,
    DigestBatchInput,
    DigestBatchResult,
    OrgBatchPageInput,
    OrgDigestCounts,
    SendTestDigestInput,
    WAWeeklyDigestInput,
)

logger = structlog.get_logger(__name__)

_DIGEST_SETTING: NotificationSettingType = NotificationSetting.WEB_ANALYTICS_WEEKLY_DIGEST.value
CAPACITY_RETRY_BUDGET_SECONDS = 600
AUDIENCE_VISIT_LOOKBACK_DAYS = 90
AUDIENCE_VISIT_USER_BATCH_SIZE = 500


def _get_org_queryset_for_digest(input: WAWeeklyDigestInput) -> tuple[QuerySet[Organization], datetime | None]:
    qs = Organization.objects.all()
    cutoff = None
    if input.active_since_days is not None and input.active_since_days > 0:
        cutoff = timezone.now() - timedelta(days=input.active_since_days)
        qs = qs.filter(
            Exists(
                OrganizationMembership.objects.filter(
                    organization_id=OuterRef("id"),
                    user__last_login__gte=cutoff,
                )
            )
        )
    return qs, cutoff


def _get_org_batch_page(input: OrgBatchPageInput) -> OrgBatchPageResult:
    """Raises non-retryable `ApplicationError` when email is globally unavailable
    — per-org skips would silently absorb the outage.
    """
    close_old_connections()

    kill_switch_level = get_kill_switch_level()
    if kill_switch_level != KillSwitchLevel.OFF:
        logger.info(
            "skipping wa weekly digest due to clickhouse kill switch",
            kill_switch_level=kill_switch_level.value,
        )
        return OrgBatchPageResult(batches=[], cursor=None)

    if not is_email_available(with_absolute_urls=True):
        raise ApplicationError(
            "WA weekly digest: email service is unavailable",
            type=WA_DIGEST_EMAIL_UNAVAILABLE_TYPE,
            non_retryable=True,
        )

    workflow_input = input.workflow_input
    cutoff: datetime | None = None

    if workflow_input.org_ids:
        page_org_ids, next_cursor = paginate_index(list(workflow_input.org_ids), input.cursor, input.page_size)
        source = "configured"
    else:
        qs, cutoff = _get_org_queryset_for_digest(workflow_input)
        page_org_ids, next_cursor = paginate_keyset(qs, input.cursor, input.page_size)
        source = "keyset"

    batches = [list(b) for b in batched(page_org_ids, workflow_input.batch_size, strict=False)]
    logger.info(
        "wa digest org batch page",
        source=source,
        count=len(page_org_ids),
        batch_count=len(batches),
        batch_size=workflow_input.batch_size,
        cursor=input.cursor,
        next_cursor=next_cursor,
        active_since_days=workflow_input.active_since_days,
        cutoff=cutoff.isoformat() if cutoff else None,
    )
    return OrgBatchPageResult(batches=batches, cursor=next_cursor)


@activity.defn(name="wa-digest-get-org-batch-page")
async def get_org_batch_page(input: OrgBatchPageInput) -> OrgBatchPageResult:
    return await database_sync_to_async(_get_org_batch_page, thread_sensitive=False)(input)


@frozen
class _DigestRecipient:
    user: User
    enabled_team_ids: list[int]
    disabled_team_names: list[str]
    auto_selected_team_id: int | None = None


def _accessible_teams(
    user: User, org: Organization, membership: OrganizationMembership, teams: Iterable[Team]
) -> list[Team]:
    user_perms = UserPermissions(user)
    member_teams = [
        team
        for team in teams
        if user_perms.team(team).effective_membership_level_for_parent_membership(org, membership) is not None
    ]
    subject = Subject(user_id=user.pk)
    allowed = authorization.check(
        [
            CheckRequest(
                resource=Resource(type=ResourceType.WEB_ANALYTICS, project_id=team.pk),
                action=Action.VIEW,
                subject=subject,
            )
            for team in member_teams
        ]
    )
    return [team for team, team_allowed in zip(member_teams, allowed) if team_allowed]


def _split_by_setting(
    user: User, accessible_team_ids: list[int], teams_by_id: dict[int, Team], locks: dict[GovernedSetting, bool]
) -> tuple[list[int], list[str]]:
    enabled_team_ids: list[int] = []
    disabled_team_names: list[str] = []
    for team_id in accessible_team_ids:
        if should_send_notification(user, _DIGEST_SETTING, team_id, locks=locks):
            enabled_team_ids.append(team_id)
        else:
            disabled_team_names.append(teams_by_id[team_id].name)
    return enabled_team_ids, disabled_team_names


def _resolve_recipient(
    *,
    user: User,
    accessible_team_ids: list[int],
    teams_by_id: dict[int, Team],
    visitor_counts: dict[int, int] | None,
    visit_days: dict[int, int],
    locks: dict[GovernedSetting, bool],
) -> _DigestRecipient | None:
    if not accessible_team_ids:
        return None

    auto_selected_team_id = None
    if weekly_digest.needs_project_selection(user, org_team_ids=teams_by_id.keys()):
        if visitor_counts is None:
            return None
        auto_selected_team_id = weekly_digest.choose_project_for_user(
            user,
            {
                team_id: visitor_counts.get(team_id, 0)
                for team_id in accessible_team_ids
                if locks.get(GovernedSetting(setting=weekly_digest.DIGEST_PROJECT_SETTING_KEY, scope_id=str(team_id)))
                is not False
            },
            visit_days=visit_days,
            org_team_ids=teams_by_id.keys(),
        )

    enabled_team_ids, disabled_team_names = _split_by_setting(user, accessible_team_ids, teams_by_id, locks)
    if not enabled_team_ids:
        return None
    return _DigestRecipient(
        user=user,
        enabled_team_ids=enabled_team_ids,
        disabled_team_names=disabled_team_names,
        auto_selected_team_id=auto_selected_team_id,
    )


def _current_recipient(user_id: int, org: Organization, teams_by_id: dict[int, Team]) -> _DigestRecipient | None:
    membership = (
        OrganizationMembership.objects.select_related("user").filter(organization_id=org.id, user_id=user_id).first()
    )
    if membership is None or not membership.user.is_active:
        return None
    user = membership.user
    if weekly_digest.needs_project_selection(user, org_team_ids=teams_by_id.keys()):
        return None
    locks = notification_locks_for_users([user.id], organization_id=org.id).get(user.id, {})
    if not should_send_notification(user, _DIGEST_SETTING, locks=locks):
        return None
    accessible_team_ids = [team.id for team in _accessible_teams(user, org, membership, teams_by_id.values())]
    enabled_team_ids, disabled_team_names = _split_by_setting(user, accessible_team_ids, teams_by_id, locks)
    if not enabled_team_ids:
        return None
    return _DigestRecipient(user=user, enabled_team_ids=enabled_team_ids, disabled_team_names=disabled_team_names)


def _send_digest_email(
    *,
    user: User,
    org: Organization,
    sections: list[dict],
    disabled_team_names: list[str],
    unavailable_team_names: list[str],
    date_suffix: str,
    test: bool = False,
) -> bool:
    """`test=True` forces a unique campaign_key so dedupe never blocks delivery, and raises send errors."""
    sections = sorted(sections, key=lambda d: d.get("visitors", {}).get("current", 0), reverse=True)
    recap_enabled = _is_user_recap_enabled(user, str(org.id))
    if recap_enabled:
        for section in sections:
            section["recap_url"] = recap_url_for_team(
                section["team"], utm_source="web_analytics_weekly_digest", utm_medium="email"
            )

    campaign_key = f"web_analytics_weekly_digest_{org.id}_{user.uuid}_{date_suffix}"
    if test:
        campaign_key = f"{campaign_key}_test_{int(timezone.now().timestamp())}"

    try:
        message = EmailMessage(
            campaign_key=campaign_key,
            subject=f"Web analytics weekly digest for {org.name}",
            template_name="web_analytics_weekly_digest",
            template_context={
                "organization": org,
                "project_sections": sections,
                "disabled_project_names": disabled_team_names,
                "unavailable_project_names": unavailable_team_names,
                "recap_enabled": recap_enabled,
                "settings_url": f"{settings.SITE_URL}/settings/user-notifications?highlight=wa-weekly-digest",
            },
        )
        message.add_user_recipient(user)
        message.send()
    except Exception as e:
        if test:
            raise
        logger.warning(
            "failed to send wa digest email",
            org_id=str(org.id),
            user_id=str(user.uuid),
            error=str(e),
        )
        capture_exception(e, {"org_id": str(org.id), "user_id": str(user.uuid)})
        return False

    return True


def _audience_visit_days(
    memberships: Iterable[OrganizationMembership], team_ids: Collection[int]
) -> dict[int, dict[int, int]]:
    org_team_keys = {str(team_id) for team_id in team_ids}
    active_users = [m.user for m in memberships if m.user.is_active]
    audience: dict[int, dict[int, int]] = {
        user.id: {}
        for user in active_users
        if org_team_keys
        & ((user.partial_notification_settings or {}).get(weekly_digest.DIGEST_PROJECT_SETTING_KEY) or {}).keys()
    }
    visit_cutoff = timezone.now().date() - timedelta(days=AUDIENCE_VISIT_LOOKBACK_DAYS)
    unselected_user_ids = [user.id for user in active_users if user.id not in audience]
    for user_ids in batched(unselected_user_ids, AUDIENCE_VISIT_USER_BATCH_SIZE, strict=False):
        visit_rows = (
            WebAnalyticsVisit.objects.unscoped()
            .filter(team_id__in=team_ids, user_id__in=user_ids, visit_date__gte=visit_cutoff)
            .values("user_id", "team_id")
            .annotate(visit_days=Count("id"))
            .values_list("user_id", "team_id", "visit_days")
        )
        for user_id, team_id, visit_days in visit_rows:
            audience.setdefault(user_id, {})[team_id] = visit_days
    return audience


def _is_user_recap_enabled(user: User, org_id: str) -> bool:
    try:
        return bool(
            posthoganalytics.feature_enabled(
                "web-analytics-recap",
                distinct_id=str(user.distinct_id),
                groups={"organization": org_id},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception as e:
        logger.warning(
            "wa digest: flag eval failed, treating user as not enabled",
            flag_key="web-analytics-recap",
            user_id=str(user.uuid),
            org_id=org_id,
            error=str(e),
        )
        capture_exception(e, {"user_id": str(user.uuid), "org_id": org_id})
        return False


def _build_and_send_for_org(
    org_id: str, dry_run: bool = False, retry_budget: weekly_digest.CapacityRetryBudget | None = None
) -> OrgDigestCounts:
    close_old_connections()

    counts = OrgDigestCounts()

    try:
        org = Organization.objects.get(id=org_id)
    except Organization.DoesNotExist:
        logger.warning("Organization not found for WA weekly digest", org_id=org_id)
        counts.skipped_reason = "org_not_found"
        return counts

    teams_by_id = {team.id: team for team in Team.objects.filter(organization_id=org.id)}
    if not teams_by_id:
        counts.skipped_reason = "no_teams"
        return counts

    memberships = list(OrganizationMembership.objects.prefetch_related("user").filter(organization_id=org.id))
    visit_days_by_user = _audience_visit_days(memberships, teams_by_id.keys())
    targeted_memberships = [m for m in memberships if m.user_id in visit_days_by_user]
    if not targeted_memberships:
        counts.skipped_reason = "no_targeted_memberships"
        return counts

    locks_by_user = notification_locks_for_users([m.user_id for m in targeted_memberships], organization_id=org.id)
    subscribed_memberships = [
        m
        for m in targeted_memberships
        if should_send_notification(m.user, _DIGEST_SETTING, locks=locks_by_user.get(m.user_id, {}))
    ]
    counts.skipped_optout = len(targeted_memberships) - len(subscribed_memberships)
    if not subscribed_memberships:
        return counts

    build_start = time.monotonic()
    accessible_team_ids_by_user = {
        m.user_id: [team.id for team in _accessible_teams(m.user, org, m, teams_by_id.values())]
        for m in subscribed_memberships
    }
    accessible_team_ids = {team_id for team_ids in accessible_team_ids_by_user.values() for team_id in team_ids}
    visitor_counts: dict[int, int] | None
    try:
        visitor_counts = weekly_digest.with_capacity_retry(
            lambda: weekly_digest.get_visitor_counts(accessible_team_ids), retry_budget
        )
    except Exception as e:
        logger.warning("wa digest visitor counts failed, building every needed project", org_id=org_id, error=str(e))
        capture_exception(e, {"org_id": org_id})
        visitor_counts = None
    ranking_counts = None
    if visitor_counts is not None:
        ranked_team_ids = {
            team_id
            for m in subscribed_memberships
            if weekly_digest.needs_project_selection(m.user, org_team_ids=teams_by_id.keys())
            for team_id in accessible_team_ids_by_user[m.user_id]
        }
        ranking_counts = weekly_digest.ranking_visitor_counts(
            [teams_by_id[team_id] for team_id in ranked_team_ids], visitor_counts, retry_budget
        )
    recipients: list[_DigestRecipient] = []
    for membership in subscribed_memberships:
        recipient = _resolve_recipient(
            user=membership.user,
            accessible_team_ids=accessible_team_ids_by_user[membership.user_id],
            teams_by_id=teams_by_id,
            visitor_counts=ranking_counts,
            visit_days=visit_days_by_user[membership.user_id],
            locks=locks_by_user.get(membership.user_id, {}),
        )
        if recipient is None:
            counts.skipped_no_data += 1
        else:
            recipients.append(recipient)

    needed_team_ids = {team_id for recipient in recipients for team_id in recipient.enabled_team_ids}
    zero_traffic_team_ids = needed_team_ids - visitor_counts.keys() if visitor_counts is not None else set()
    build = weekly_digest.build_team_digests(
        [teams_by_id[team_id] for team_id in needed_team_ids],
        zero_traffic_team_ids=zero_traffic_team_ids,
        probe_sessions=False,
        retry_budget=retry_budget,
    )
    counts.build_duration = time.monotonic() - build_start
    counts.team_count = len(build.digests)
    counts.teams_failed = len(build.failed_teams)

    date_suffix = timezone.now().strftime("%Y-%W")

    send_start = time.monotonic()
    for planned in recipients:
        recipient = planned
        if not dry_run:
            auto_selected_team_id = planned.auto_selected_team_id
            if auto_selected_team_id is not None and auto_selected_team_id in build.digests:
                weekly_digest.save_project_selection(
                    planned.user, auto_selected_team_id, org_team_ids=teams_by_id.keys()
                )
            recipient = _current_recipient(planned.user.pk, org, teams_by_id)
        sections = (
            [build.digests[team_id] for team_id in recipient.enabled_team_ids if team_id in build.digests]
            if recipient is not None
            else []
        )
        if recipient is None or not sections:
            counts.skipped_no_data += 1
            continue
        if dry_run:
            counts.sent += 1
            continue
        sent = _send_digest_email(
            user=recipient.user,
            org=org,
            sections=sections,
            disabled_team_names=recipient.disabled_team_names,
            unavailable_team_names=[
                teams_by_id[team_id].name for team_id in recipient.enabled_team_ids if team_id not in build.digests
            ],
            date_suffix=date_suffix,
        )
        if sent:
            counts.sent += 1
        else:
            counts.failed += 1
    counts.send_duration = time.monotonic() - send_start

    logger.info(
        "Sent WA weekly digest for org",
        org_id=org_id,
        sent_count=counts.sent,
        skipped_optout=counts.skipped_optout,
        skipped_no_data=counts.skipped_no_data,
        failed=counts.failed,
        team_count=counts.team_count,
        teams_failed=counts.teams_failed,
        teams_in_org=len(teams_by_id),
        teams_needed=len(needed_team_ids),
        teams_zero_traffic=len(zero_traffic_team_ids),
    )
    return counts


def _run_wa_digest_batch(input: DigestBatchInput) -> DigestBatchResult:
    close_old_connections()

    tag_queries(
        product=Product.WEB_ANALYTICS,
        feature=Feature.DIGEST,
        name="wa_weekly_digest",
    )

    totals = DigestBatchResult(batch_size=len(input.org_ids))
    retry_budget = weekly_digest.CapacityRetryBudget(seconds_left=CAPACITY_RETRY_BUDGET_SECONDS)

    for org_id in input.org_ids:
        try:
            org_counts = _build_and_send_for_org(org_id, dry_run=input.dry_run, retry_budget=retry_budget)
        except Exception as e:
            logger.exception("WA digest failed for org", org_id=org_id, error=str(e))
            capture_exception(e, {"org_id": org_id})
            totals.orgs_failed += 1
            continue

        if org_counts.skipped_reason is not None:
            totals.orgs_skipped += 1
            continue

        totals.orgs_processed += 1
        totals.emails_sent += org_counts.sent
        totals.emails_skipped_optout += org_counts.skipped_optout
        totals.emails_skipped_no_data += org_counts.skipped_no_data
        totals.emails_failed += org_counts.failed
        totals.teams_failed += org_counts.teams_failed
        totals.build_duration += org_counts.build_duration
        totals.send_duration += org_counts.send_duration

    return totals


@activity.defn(name="wa-digest-run-batch")
async def run_wa_digest_batch(input: DigestBatchInput) -> DigestBatchResult:
    """Per-org failures are isolated (logged and counted) so one bad org never poisons the batch."""
    async with Heartbeater():
        return await database_sync_to_async(_run_wa_digest_batch, thread_sensitive=False)(input)


def _push_wa_digest_metrics(totals: DigestBatchResult, success: bool) -> None:
    if not settings.PROM_PUSHGATEWAY_ADDRESS:
        return

    try:
        with pushed_metrics_registry("wa_weekly_digest") as registry:
            duration_gauge = Gauge(
                "posthog_wa_digest_duration_seconds",
                "Time spent in each phase of the WA weekly digest run (work time, summed across concurrent batches — not wall-clock)",
                labelnames=["phase"],
                registry=registry,
            )
            for phase, value in [
                ("build", totals.build_duration),
                ("send", totals.send_duration),
                ("cumulative", totals.total_duration),
            ]:
                duration_gauge.labels(phase=phase).set(value)

            orgs_gauge = Gauge(
                "posthog_wa_digest_orgs",
                "Org outcomes for a WA weekly digest run",
                labelnames=["outcome"],
                registry=registry,
            )
            for outcome, value in [
                ("total", totals.batch_size),
                ("processed", totals.orgs_processed),
                ("skipped", totals.orgs_skipped),
                ("failed", totals.orgs_failed),
            ]:
                orgs_gauge.labels(outcome=outcome).set(value)

            emails_gauge = Gauge(
                "posthog_wa_digest_emails",
                "Email outcomes for a WA weekly digest run",
                labelnames=["outcome"],
                registry=registry,
            )
            for outcome, value in [
                ("sent", totals.emails_sent),
                ("skipped_optout", totals.emails_skipped_optout),
                ("skipped_no_data", totals.emails_skipped_no_data),
                ("failed", totals.emails_failed),
            ]:
                emails_gauge.labels(outcome=outcome).set(value)

            success_gauge = Gauge(
                "posthog_wa_digest_success",
                "1 if the WA weekly digest run completed within failure threshold, else 0",
                registry=registry,
            )
            success_gauge.set(1 if success else 0)

            failure_rate_gauge = Gauge(
                "posthog_wa_digest_failure_rate",
                "Fraction of orgs whose processing raised an exception in the WA weekly digest",
                registry=registry,
            )
            failure_rate_gauge.set(totals.failure_rate)

            last_run_gauge = Gauge(
                "posthog_wa_digest_last_run_timestamp",
                "Unix timestamp of the most recent WA weekly digest run",
                registry=registry,
            )
            last_run_gauge.set(time.time())
    except Exception as e:
        logger.warning("Failed to push WA digest metrics to Pushgateway", error=str(e))
        capture_exception(e)


@activity.defn(name="wa-digest-push-metrics")
async def push_wa_digest_metrics_activity(totals_dict: dict, success: bool) -> None:
    totals = DigestBatchResult(**totals_dict)
    await database_sync_to_async(_push_wa_digest_metrics, thread_sensitive=False)(totals, success)


def _send_test_digest(email: str, team_id: int | None = None) -> None:
    """The recipient is the matched user's stored email, never the input string,
    so this cannot be used to redirect a team's data to an arbitrary inbox.
    """
    close_old_connections()

    if not is_email_available(with_absolute_urls=True):
        raise RuntimeError("Email is not available — check the EMAIL_HOST environment variable")

    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if not user:
        raise ValueError(f"No active user found with email {email}")

    date_suffix = timezone.now().strftime("%Y-%W")

    if team_id is not None:
        team = Team.objects.select_related("organization").filter(id=team_id).first()
        if not team:
            raise ValueError(f"Team {team_id} not found")

        membership = OrganizationMembership.objects.filter(
            organization_id=team.organization_id,
            user_id=user.id,
        ).first()
        if not membership:
            raise PermissionError(f"User {email} is not a member of the organization that owns team {team_id}")

        if not _send_test_digest_for_org(
            user=user, org=team.organization, membership=membership, teams=[team], date_suffix=date_suffix
        ):
            raise PermissionError(f"User {email} does not have access to team {team_id}")

        logger.info(
            "Sent test WA digest",
            mode="single_team",
            team_id=team_id,
            team_name=team.name,
            email=email,
        )
        return

    memberships = list(OrganizationMembership.objects.select_related("organization").filter(user_id=user.id))
    if not memberships:
        raise ValueError(f"User {email} has no organization memberships")

    sent_count = 0
    for membership in memberships:
        org = membership.organization
        if _send_test_digest_for_org(
            user=user,
            org=org,
            membership=membership,
            teams=Team.objects.filter(organization_id=org.id),
            date_suffix=date_suffix,
        ):
            sent_count += 1

    if sent_count == 0:
        raise PermissionError(f"User {email} has no accessible teams in any of their organizations")

    logger.info(
        "Sent test WA digest",
        mode="full_user_digest",
        email=email,
        emails_sent=sent_count,
    )


def _send_test_digest_for_org(
    *,
    user: User,
    org: Organization,
    membership: OrganizationMembership,
    teams: Iterable[Team],
    date_suffix: str,
) -> bool:
    accessible_teams = _accessible_teams(user, org, membership, teams)
    if not accessible_teams:
        return False
    # No user runs these queries. Only the teams that the recipient can access are built.
    sections = [
        weekly_digest.build_team_digest(team, bypass_warehouse_access_control=True) for team in accessible_teams
    ]
    _send_digest_email(
        user=user,
        org=org,
        sections=sections,
        disabled_team_names=[],
        unavailable_team_names=[],
        date_suffix=date_suffix,
        test=True,
    )
    return True


@activity.defn(name="wa-digest-send-test")
async def send_test_wa_digest(input: SendTestDigestInput) -> None:
    await database_sync_to_async(_send_test_digest, thread_sensitive=False)(input.email, input.team_id)
